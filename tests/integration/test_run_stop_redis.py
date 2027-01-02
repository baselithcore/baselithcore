"""Integration test: a stop asked in one process takes effect in another.

Runs only against a reachable Redis, and only with the real-service opt-in::

    docker compose up -d redis
    BASELITH_TEST_REAL_REDIS=1 python -m pytest tests/integration/test_run_stop_redis.py

This process is the API replica the administrator talks to: it has the bridge, the
shared checkpoint store and the code behind the routes. The run executes in
``baselith queue worker``, the command an operator starts. A global stop is in
force on the whole Redis while a test runs, so do not point this at one in use.
"""

from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import textwrap
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
import yaml
from redis import Redis
from rq import Queue, Retry
from rq.job import Job, JobStatus

from baselith.core.orchestration.checkpoint_sqlite import SQLiteCheckpointStore
from baselith.core.orchestration.run_cancel import (
    RunExecutingElsewhereError,
    cancel_run,
)
from baselith.core.orchestration.run_events import get_run_event_stream
from baselith.core.orchestration.run_events_bridge import RedisRunEventsBridge
from baselith.core.orchestration.run_stops import (
    STOPS_KEY,
    lift_stop,
    list_stops,
    set_stop,
)
from baselith.core.task_queue.dead_letter import DeadLetterQueue
from baselith.core.task_queue.jobs.agent_run import agent_job_run_id, queue_holds
from baselith.core.task_queue.status import TaskStatus, TaskTracker
from tests.integration.test_worker_bootstrap_redis import REDIS_URL, _command

pytestmark = [pytest.mark.integration]

#: Long enough for a stop to land well inside one.
STEP_SECONDS = 0.25

#: An agent that works in steps, each behind the gate every tool call goes through.
PLUGIN = f"""
import asyncio
from pathlib import Path
from baselith.core.orchestration.enforcement import enforce_tool_invocation
from baselith.core.plugins import Plugin

DIARY = Path(__file__).with_name("diary.txt")

class Handler:
    async def handle(self, query, context):
        if "flaky" in query and not DIARY.exists():
            DIARY.write_text("step\\n")
            raise RuntimeError("no scales today")
        for _ in range(60 if "long" in query else 2):
            await enforce_tool_invocation(context, "weigh_parcel")
            with DIARY.open("a") as diary:
                diary.write("step\\n")
            await asyncio.sleep({STEP_SECONDS})
        return {{"response": "weighed"}}

class Courier(Plugin):
    def get_intent_patterns(self):
        return [{{"name": "track_parcel", "patterns": ["parcel"], "priority": 100}}]

    def get_flow_handlers(self):
        return {{"track_parcel": Handler()}}
"""


@pytest.fixture
def queue(monkeypatch: pytest.MonkeyPatch) -> Iterator[Queue]:
    if os.environ.get("BASELITH_TEST_REAL_REDIS") != "1":
        pytest.skip("set BASELITH_TEST_REAL_REDIS=1 (and run a Redis) to enable")
    connection = Redis.from_url(REDIS_URL)
    try:
        connection.ping()
    except Exception as exc:
        connection.close()
        pytest.skip(f"Redis not reachable at {REDIS_URL}: {exc}")
    queue = Queue(f"itest-{uuid.uuid4().hex[:8]}", connection=connection)
    connection.delete(STOPS_KEY)
    # The queue this process asks about a job: the worker's, not the default one.
    monkeypatch.setattr("baselith.core.task_queue._redis_conn", connection)
    try:
        yield queue
    finally:
        queue.delete(delete_jobs=True)
        connection.delete(STOPS_KEY)
        connection.close()


class _Deployment:
    """A worker process, and what this process sees of it."""

    def __init__(self, root: Path, queue: Queue) -> None:
        plugin = root / "plugins" / "courier"
        plugin.mkdir(parents=True)
        (plugin / "manifest.yaml").write_text("name: courier\nversion: 1.0.0\n")
        (plugin / "plugin.py").write_text(textwrap.dedent(PLUGIN))
        (root / "configs").mkdir()
        (root / "configs" / "plugins.yaml").write_text(
            yaml.safe_dump({"courier": {"enabled": True}})
        )
        # See the same lines in test_worker_bootstrap_redis.py.
        (root / "shims").mkdir()
        (root / "shims" / "setproctitle.py").write_text("raise ImportError\n")
        self.root, self.queue = root, queue
        self.diary = plugin / "diary.txt"
        self.store = SQLiteCheckpointStore(str(root / "runs.db"))
        self.tracker = TaskTracker(queue.connection)
        self.log = root / "worker.log"

    @asynccontextmanager
    async def worker(self, **env: str) -> AsyncIterator[None]:
        """The worker, for the duration of the block."""
        command = _command(
            self.root,
            self.queue.name,
            "http://127.0.0.1:9",
            TELEMETRY_ENABLED="false",
            CACHE_REDIS_URL=REDIS_URL,
            ORCHESTRATOR_CHECKPOINT_BACKEND="sqlite",
            ORCHESTRATOR_CHECKPOINT_SQLITE_PATH=str(self.root / "runs.db"),
            **env,
        )
        with self.log.open("w") as log:
            process = await asyncio.to_thread(
                subprocess.Popen, **command, stdout=log, stderr=log
            )
            try:
                yield
            finally:
                for sig in (signal.SIGTERM, signal.SIGTERM):  # the second: now
                    process.send_signal(sig)
                    await asyncio.sleep(0.2)
                try:
                    await asyncio.to_thread(process.wait, 20)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()

    def enqueue(self, query: str, retry_in: int = 0) -> Job:
        job: Job = self.queue.enqueue(
            "baselith.core.task_queue.jobs.agent_run.run_agent_task",
            query,
            meta={"tenant_id": "acme"},
            retry=Retry(max=2, interval=retry_in),
        )
        self.tracker.set_status(job.id, TaskStatus.QUEUED, tenant_id="acme")
        return job

    @property
    def steps(self) -> int:
        return len(self.diary.read_text().split()) if self.diary.exists() else 0

    async def until(self, condition: Callable[[], Any]) -> None:
        for _ in range(600):
            if condition():
                return
            await asyncio.sleep(0.1)
        pytest.fail(f"never happened; worker log:\n{self.log.read_text()[-5000:]}")

    async def ends(self, job: Job) -> dict[str, Any]:
        """The task's record once it is over."""
        over = {TaskStatus.COMPLETED.value, TaskStatus.FAILED.value}
        await self.until(
            lambda: (self.tracker.get_status(job.id) or {}).get("status") in over
        )
        record: dict[str, Any] = self.tracker.get_status(job.id)
        DeadLetterQueue(self.queue.connection).purge(job.id)
        self.queue.connection.delete(f"{self.tracker.PREFIX}{job.id}")
        return record


@pytest.fixture
def deployment(tmp_path: Path, queue: Queue) -> _Deployment:
    return _Deployment(tmp_path, queue)


@asynccontextmanager
async def _replica() -> AsyncIterator[None]:
    """Make this process an API replica with the bridge on."""
    bridge = RedisRunEventsBridge(redis_url=REDIS_URL)
    await bridge.start()
    try:
        assert await bridge.wait_ready(5)
        yield
    finally:
        await bridge.stop()


async def _stop_everything(deployment: _Deployment, run_id: str) -> None:
    report = await set_stop(deployment.store, principal="root")
    assert report.confirmed, report
    assert report.processes == 2  # this one and the job's


async def _cancel_one(deployment: _Deployment, run_id: str) -> None:
    result = await cancel_run(deployment.store, run_id, principal="root")
    assert (result.status, result.delivered) == ("cancel_requested", "broadcast")


@pytest.mark.parametrize("stop", [_stop_everything, _cancel_one])
async def test_a_run_in_the_worker_ends_within_a_step(
    deployment: _Deployment, stop: Callable[[_Deployment, str], Any]
) -> None:
    async with _replica(), deployment.worker(BASELITH_RUN_EVENTS_BRIDGE="redis"):
        job = deployment.enqueue("a long parcel")
        run_id = agent_job_run_id(job.id)
        feed = get_run_event_stream().subscribe(run_id)
        await deployment.until(lambda: deployment.steps >= 2)

        before = deployment.steps
        await stop(deployment, run_id)
        record = await deployment.ends(job)
        assert deployment.steps <= before + 1

        assert record["status"] == "failed"
        checkpoint = await deployment.store.load(run_id)
        assert checkpoint is not None
        assert (checkpoint.status, checkpoint.error) == ("failed", "cancelled")
        # Whoever follows the run on this replica is told how it ended.
        events = []
        while not events or events[-1].type.value != "error":
            events.append(await asyncio.wait_for(anext(feed), 5))
        assert events[-1].data["error"] == "cancelled"
        # The queue had two more attempts for this job: they must not resume it.
        await asyncio.sleep(4 * STEP_SECONDS)
        assert deployment.steps <= before + 1
        assert deployment.queue.count == 0


async def test_a_stop_holds_for_later_runs_until_it_is_lifted(
    deployment: _Deployment,
) -> None:
    async with _replica(), deployment.worker(BASELITH_RUN_EVENTS_BRIDGE="redis"):
        await set_stop(deployment.store, tenant_id="acme", principal="root")
        refused = await deployment.ends(deployment.enqueue("a parcel"))
        assert refused["status"] == "failed"
        assert deployment.steps == 0

        [stop] = await list_stops()
        await lift_stop(stop, principal="root")
        served = await deployment.ends(deployment.enqueue("a parcel"))
        assert served["status"] == "completed"
        assert deployment.steps == 2


async def _cancel_the_failed(deployment: _Deployment, run_id: str) -> None:
    [job_id] = deployment.queue.scheduled_job_registry.get_job_ids()
    assert queue_holds(job_id)  # read, not assumed for want of an answer
    result = await cancel_run(deployment.store, run_id, principal="root")
    assert result.status == "cancelled"


async def _stop_the_tenant(deployment: _Deployment, run_id: str) -> None:
    await set_stop(deployment.store, tenant_id="acme", principal="root")


@pytest.mark.parametrize("stop", [_stop_the_tenant, _cancel_the_failed])
async def test_an_attempt_already_scheduled_runs_nothing(
    deployment: _Deployment, stop: Callable[[_Deployment, str], Any]
) -> None:
    """The first attempt failed on its own; the stop lands before the second."""
    async with _replica(), deployment.worker(BASELITH_RUN_EVENTS_BRIDGE="redis"):
        job = deployment.enqueue("a flaky parcel", retry_in=3)
        await deployment.until(
            lambda: job.get_status(refresh=True) == JobStatus.SCHEDULED
        )
        await stop(deployment, agent_job_run_id(job.id))
        record = await deployment.ends(job)
        assert record["status"] == "failed"
        assert deployment.steps == 1
        assert len(deployment.queue.scheduled_job_registry) == 0  # no third one


async def test_without_an_answer_from_the_executor_there_is_no_confirmation(
    deployment: _Deployment,
) -> None:
    """The bridge is on here and off in the worker: somebody listens, not it."""
    async with _replica(), deployment.worker(BASELITH_RUN_EVENTS_BRIDGE=""):
        job = deployment.enqueue("a long parcel")
        run_id = agent_job_run_id(job.id)
        await deployment.until(lambda: deployment.steps >= 1)

        with pytest.raises(RunExecutingElsewhereError):
            await cancel_run(deployment.store, run_id, principal="root")
        report = await set_stop(deployment.store, principal="root")

        assert not report.confirmed
        assert report.unconfirmed_runs == [run_id]
        before = deployment.steps
        await deployment.until(lambda: deployment.steps > before)  # it goes on
