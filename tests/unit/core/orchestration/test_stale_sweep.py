"""Tests for the stale-run sweep (wedged vs slow runs)."""

from __future__ import annotations

import time

import pytest

from baselith.core.orchestration.checkpoint import (
    STATUS_AWAITING_APPROVAL,
    STATUS_FAILED,
    STATUS_RUNNING,
    Checkpoint,
)
from baselith.core.orchestration.checkpoint_memory import InMemoryCheckpointStore
from baselith.core.orchestration.recovery import sweep_stale_runs

pytestmark = [pytest.mark.unit]


async def _seed(store, run_id: str, *, status: str, age_seconds: float) -> None:
    checkpoint = Checkpoint(run_id=run_id, status=status)
    await store.save(checkpoint)
    stored = store._store[run_id]
    stored["updated_at"] = time.time() - age_seconds


class TestSweepStaleRuns:
    async def test_stale_running_run_marked_failed(self):
        store = InMemoryCheckpointStore()
        await _seed(store, "old", status=STATUS_RUNNING, age_seconds=7200)
        await _seed(store, "fresh", status=STATUS_RUNNING, age_seconds=10)

        report = await sweep_stale_runs(store, max_age_seconds=3600)
        assert report.stale == ["old"]

        old = await store.load("old")
        assert old is not None and old.status == STATUS_FAILED
        assert "stale" in (old.error or "")

        fresh = await store.load("fresh")
        assert fresh is not None and fresh.status == STATUS_RUNNING

    async def test_awaiting_approval_never_swept(self):
        store = InMemoryCheckpointStore()
        await _seed(store, "wait", status=STATUS_AWAITING_APPROVAL, age_seconds=7200)
        report = await sweep_stale_runs(store, max_age_seconds=3600)
        assert report.stale == []
        loaded = await store.load("wait")
        assert loaded is not None and loaded.status == STATUS_AWAITING_APPROVAL

    async def test_loop_heartbeat_keeps_run_alive(self):
        store = InMemoryCheckpointStore()
        await _seed(store, "beating", status=STATUS_RUNNING, age_seconds=7200)
        stored = store._store["beating"]
        stored["plugin_data"] = {"loop_last_progress_at": time.time() - 30}

        report = await sweep_stale_runs(store, max_age_seconds=3600)
        assert report.stale == []


class TestWaitingClientIsTold:
    """A client polling a queued job used to wait on ``running`` for good."""

    @pytest.fixture
    def told(self):
        from baselith.core.context import get_current_tenant_id
        from baselith.core.orchestration import run_completion

        calls = []

        async def notifier(spec, result):
            calls.append((get_current_tenant_id(), spec["task_id"], result))

        run_completion.register_completion_notifier("test.kind", notifier)
        yield calls
        run_completion._notifiers.pop("test.kind")

    @staticmethod
    async def _seed_queued(store, run_id: str, *, age_seconds: float) -> None:
        await store.save(
            Checkpoint(
                run_id=run_id,
                tenant_id="acme",
                status=STATUS_RUNNING,
                inputs={"completion_notify": {"kind": "test.kind", "task_id": "t1"}},
            )
        )
        store._store[run_id]["updated_at"] = time.time() - age_seconds

    async def test_a_run_given_up_on_is_reported_as_its_tenant(self, told):
        store = InMemoryCheckpointStore()
        await self._seed_queued(store, "old", age_seconds=7200)

        await sweep_stale_runs(store, max_age_seconds=3600)

        [(tenant, task_id, result)] = told
        assert (tenant, task_id) == ("acme", "t1")
        assert result["error"] is True
        assert "no progress" in result["response"]

    async def test_a_run_still_within_the_threshold_is_not(self, told):
        store = InMemoryCheckpointStore()
        await self._seed_queued(store, "fresh", age_seconds=10)

        await sweep_stale_runs(store, max_age_seconds=3600)

        assert told == []

    @pytest.mark.parametrize("key", ["checkpoint_conflict", "interrupted_by_shutdown"])
    async def test_a_run_that_moved_to_another_executor_is_not_a_failure(
        self, told, key
    ):
        from baselith.core.orchestration.run_completion import notify_resumed_completion

        store = InMemoryCheckpointStore()
        await self._seed_queued(store, "moved", age_seconds=0)
        checkpoint = await store.load("moved")

        ran = await notify_resumed_completion(checkpoint, {"error": True, key: True})

        assert ran is False
        assert told == []
