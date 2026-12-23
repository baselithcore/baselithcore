"""Integration test: a job goes through the installed rq on a real Redis.

Runs only against a reachable Redis, and only with the real-service opt-in::

    docker compose up -d redis
    BASELITH_TEST_REAL_REDIS=1 python -m pytest tests/integration/test_worker_redis.py

The unit tests replace ``rq.Worker.perform_job`` with a mock, which accepts any
call. rq 3 added an argument to that method: every job failed before it
started, and the unit tests stayed green.
"""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from redis import Redis
from rq import Queue
from rq.job import Job, JobStatus

from baselith.core.context import get_current_tenant_id

pytestmark = [pytest.mark.integration]

REDIS_URL = os.environ.get("BASELITH_TEST_REDIS_URL", "redis://localhost:6379/0")
REPO_ROOT = Path(__file__).resolve().parents[2]

# In its own process, as in production: the worker forks for every job, and
# forking a process that already runs threads is not safe on macOS.
_WORKER = """
import sys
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


def test_a_job_runs_under_the_tenant_it_was_enqueued_with(queue: Queue) -> None:
    job: Job = queue.enqueue(get_current_tenant_id, meta={"tenant_id": "acme"})

    worker = subprocess.run(
        [sys.executable, "-c", _WORKER, REDIS_URL, queue.name],
        cwd=REPO_ROOT,
        env={**os.environ, "OBJC_DISABLE_INITIALIZE_FORK_SAFETY": "YES"},
        capture_output=True,
        text=True,
        timeout=90,
        check=False,
    )

    try:
        assert job.get_status() is JobStatus.FINISHED, worker.stderr[-2000:]
        assert job.return_value() == "acme"
    finally:
        job.delete()
