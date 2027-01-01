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
import time
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from redis import Redis
from rq import Queue, Retry
from rq.job import Job, JobStatus
from rq.registry import StartedJobRegistry

from baselith.core import task_queue
from baselith.core.context import get_current_tenant_id
from baselith.core.orchestration.checkpoint_sqlite import SQLiteCheckpointStore
from baselith.core.orchestration.recovery import sweep_stale_runs
from baselith.core.task_queue import dead_letter, scheduler, status
from baselith.core.task_queue.dead_letter import DeadLetterQueue, DeadLetterRecord
from baselith.core.task_queue.status import TaskStatus, TaskTracker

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


def _run_worker(
    queue: Queue, setup: str = "", *, tail: int | None = 2000, **env: str
) -> str:
    """Drain ``queue`` in a worker process and return what it logged."""
    worker = subprocess.run(
        [sys.executable, "-c", setup + _WORKER, REDIS_URL, queue.name],
        cwd=REPO_ROOT,
        env={
            **os.environ,
            "OBJC_DISABLE_INITIALIZE_FORK_SAFETY": "YES",
            "TASK_QUEUE_REDIS_URL": REDIS_URL,
            **env,
        },
        capture_output=True,
        text=True,
        timeout=90,
        check=False,
    )
    return worker.stderr[-tail:] if tail else worker.stdout + worker.stderr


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


PRIVATE = "parcel for Mario Rossi"


def answer(question: str, note: str = "") -> str:
    return "answered"


def fail(question: str, note: str = "") -> str:
    raise RuntimeError("the provider is down")


# A sink that writes the extra fields of a record, as the OpenTelemetry one does.
_LOG_EVERYTHING = """
import logging, sys
class Everything(logging.Handler):
    def emit(self, record):
        print(record.getMessage(), vars(record), file=sys.stderr)
logging.getLogger().addHandler(Everything())
"""


@pytest.mark.parametrize("enqueued_by", ["scheduler", "rq"])
@pytest.mark.parametrize("task", [answer, fail])
def test_the_arguments_of_a_job_are_not_in_the_workers_log(
    queue: Queue,
    tracker: TaskTracker,
    monkeypatch: pytest.MonkeyPatch,
    task: Callable[..., str],
    enqueued_by: str,
) -> None:
    """Success, failure, retry and replay; jobs queued before an upgrade included."""
    monkeypatch.setattr(scheduler, "get_queue", lambda _name: queue)
    monkeypatch.setattr(dead_letter, "get_queue", lambda _name: queue)
    monkeypatch.setattr(
        dead_letter, "_replay_allowed_modules", lambda: (fail.__module__,)
    )
    if enqueued_by == "rq":  # as a job already in Redis: RQ's own description
        job = queue.enqueue(task, PRIVATE, note=PRIVATE, retry=Retry(max=1))
    else:
        job_id = scheduler.TaskScheduler().enqueue(
            task, PRIVATE, note=PRIVATE, retry_count=1, retry_delay=0
        )
        job = Job.fetch(job_id, connection=queue.connection)
        assert PRIVATE not in str(job.description)

    log = _run_worker(queue, _LOG_EVERYTHING, tail=None)
    assert job.id in log
    if task is fail:
        assert log.count("the provider is down") >= 2  # the attempt and its retry
        dlq = DeadLetterQueue(queue.connection)
        job.delete()  # gone from RQ: the replay rebuilds the call from the record
        replayed = dlq.replay(job.id)
        log += _run_worker(queue, _LOG_EVERYTHING, tail=None)
        assert replayed in log
        dlq.purge(replayed)
    queue.connection.delete(f"{tracker.PREFIX}{job.id}")

    assert "Mario" not in log


# An agent run that saves its checkpoint, as the orchestrator does, then is killed.
_KILLED_RUN = """
import os, signal
from baselith.core.orchestration.checkpoint import Checkpoint
from baselith.core.orchestration.checkpoint_factory import (
    initialize_default_checkpoint_store,
)
from baselith.core.task_queue.jobs import agent_run

async def _handle_chat(req, run_id=None, extra_context=None):
    store = await initialize_default_checkpoint_store()
    await store.save(
        Checkpoint(run_id=run_id, tenant_id="acme", inputs=extra_context or {})
    )
    os.kill(os.getpid(), signal.SIGKILL)

agent_run._handle_chat = _handle_chat
"""


@pytest.fixture
def tracker(queue: Queue, monkeypatch: pytest.MonkeyPatch) -> TaskTracker:
    """The task records, also where the code under test looks for them."""
    tracker = TaskTracker(queue.connection)
    monkeypatch.setattr(status, "_task_tracker", tracker)
    monkeypatch.setattr(task_queue, "_redis_conn", queue.connection)
    return tracker


def _enqueue_agent_run(queue: Queue, tracker: TaskTracker) -> Job:
    job: Job = queue.enqueue(
        "baselith.core.task_queue.jobs.agent_run.run_agent_task",
        "hello",
        meta={"tenant_id": "acme"},
    )
    tracker.set_status(job.id, TaskStatus.QUEUED, tenant_id="acme")
    return job


def test_a_killed_agent_run_nobody_can_recover_is_failed(
    queue: Queue, tracker: TaskTracker
) -> None:
    job = _enqueue_agent_run(queue, tracker)

    log = _run_worker(queue, _KILLED_RUN, ORCHESTRATOR_CHECKPOINT_BACKEND="memory")

    record = tracker.get_status_for_tenant(job.id, "acme") or {}
    _take_dead_letter(queue, job)
    queue.connection.delete(f"{tracker.PREFIX}{job.id}")
    assert record["status"] == "failed", log
    assert "SIGKILL" in record["error"]


async def test_a_killed_agent_run_is_failed_only_when_recovery_gives_up(
    queue: Queue, tracker: TaskTracker, tmp_path: Path
) -> None:
    path = tmp_path / "runs.db"
    job = _enqueue_agent_run(queue, tracker)

    log = _run_worker(
        queue,
        _KILLED_RUN,
        ORCHESTRATOR_CHECKPOINT_BACKEND="sqlite",
        ORCHESTRATOR_CHECKPOINT_SQLITE_PATH=str(path),
    )
    before = tracker.get_status(job.id) or {}

    store = SQLiteCheckpointStore(str(path))
    later = time.time() + 3600
    report = await sweep_stale_runs(store, max_age_seconds=1800, now=later)

    after = tracker.get_status(job.id) or {}
    _take_dead_letter(queue, job)
    queue.connection.delete(f"{tracker.PREFIX}{job.id}")
    assert before["status"] == "running", log
    assert len(report.stale) == 1
    assert after["status"] == "failed"
    assert "no progress" in after["error"]
