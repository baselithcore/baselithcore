"""Integration tests: jobs go through the installed rq on a real Redis.

Runs only against a reachable Redis, and only with the real-service opt-in::

    docker compose up -d redis
    BASELITH_TEST_REAL_REDIS=1 python -m pytest tests/integration/test_worker_redis.py

The unit tests replace ``rq.Worker.perform_job`` with a mock, which accepts any
call. rq 3 added an argument to that method: every job failed before it
started, and the unit tests stayed green. A mock cannot be killed either, and
that is how a job is lost without a trace.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from redis import Redis
from rq import Queue
from rq.job import Job, JobStatus
from rq.registry import StartedJobRegistry

from baselith.core.context import get_current_tenant_id
from baselith.core.task_queue.dead_letter import DeadLetterQueue, DeadLetterRecord

pytestmark = [pytest.mark.integration]

REDIS_URL = os.environ.get("BASELITH_TEST_REDIS_URL", "redis://localhost:6379/0")
REPO_ROOT = Path(__file__).resolve().parents[2]

# In its own process, as in production: the worker forks for every job, and
# forking a process that already runs threads is not safe on macOS, and neither
# is naming the forked process: setproctitle, which rq uses if present, crashes it.
_WORKER = """
import sys
sys.modules["setproctitle"] = None
from redis import Redis
from baselith.core.task_queue.worker import build_worker
url, queue = sys.argv[1:]
build_worker([queue], Redis.from_url(url)).work(burst=True, with_scheduler=True)
"""


@pytest.fixture
def queue() -> Iterator[Queue]:
    if os.environ.get("BASELITH_TEST_REAL_REDIS") != "1":
        pytest.skip("set BASELITH_TEST_REAL_REDIS=1 (and run a Redis) to enable")
    connection = Redis.from_url(REDIS_URL)
    try:
        connection.ping()
    except Exception as exc:
        connection.close()
        pytest.skip(f"Redis not reachable at {REDIS_URL}: {exc}")
    queue = Queue(f"itest-{uuid.uuid4().hex[:8]}", connection=connection)
    try:
        yield queue
    finally:
        queue.delete(delete_jobs=True)
        connection.close()


def _run_worker(queue: Queue) -> str:
    """Drain ``queue`` in a worker process and return what it logged."""
    worker = subprocess.run(
        [sys.executable, "-c", _WORKER, REDIS_URL, queue.name],
        cwd=REPO_ROOT,
        env={
            **os.environ,
            "OBJC_DISABLE_INITIALIZE_FORK_SAFETY": "YES",
            "TASK_QUEUE_REDIS_URL": REDIS_URL,
        },
        capture_output=True,
        text=True,
        timeout=90,
        check=False,
    )
    return worker.stderr[-2000:]


def _take_dead_letter(queue: Queue, job: Job) -> DeadLetterRecord | None:
    """The job's dead-letter record, removed so the test leaves nothing behind."""
    dlq = DeadLetterQueue(queue.connection)
    record = dlq.get(job.id)
    dlq.purge(job.id)
    return record


def kill_job_process() -> None:
    """What the kernel does to a job that runs out of memory."""
    os.kill(os.getpid(), signal.SIGKILL)


def kill_worker_and_job() -> None:
    """What the kernel does when the whole container is killed."""
    os.kill(os.getppid(), signal.SIGKILL)
    os.kill(os.getpid(), signal.SIGKILL)


def test_a_job_runs_under_the_tenant_it_was_enqueued_with(queue: Queue) -> None:
    job: Job = queue.enqueue(get_current_tenant_id, meta={"tenant_id": "acme"})

    log = _run_worker(queue)

    assert job.get_status() == JobStatus.FINISHED, log
    assert job.return_value() == "acme"
    job.delete()


def test_a_job_whose_process_is_killed_is_dead_lettered(queue: Queue) -> None:
    job: Job = queue.enqueue(kill_job_process, meta={"tenant_id": "acme"})

    log = _run_worker(queue)

    record = _take_dead_letter(queue, job)
    assert job.get_status() == JobStatus.FAILED, log
    assert record is not None, log
    assert "SIGKILL" in record.error
    assert (record.tenant_id, record.origin_queue) == ("acme", queue.name)


def test_a_job_whose_worker_is_killed_is_dead_lettered(queue: Queue) -> None:
    job: Job = queue.enqueue(kill_worker_and_job, meta={"tenant_id": "acme"})
    log = _run_worker(queue)
    assert job.get_status() == JobStatus.STARTED, log

    # The next worker finds the job once its heartbeat is out of date.
    started = StartedJobRegistry(queue=queue)
    entries = queue.connection.zrange(started.key, 0, -1)
    queue.connection.zadd(started.key, dict.fromkeys(entries, 1))
    log = _run_worker(queue)

    record = _take_dead_letter(queue, job)
    assert job.get_status() == JobStatus.FAILED, log
    assert record is not None, log
    assert record.error == "AbandonedJobError"
