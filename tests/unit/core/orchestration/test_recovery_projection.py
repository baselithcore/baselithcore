"""Recovery reads a page of runs once, resumes with bounded concurrency, and drains a backlog.

Before, each sweep listed the resumable page and then ``load``-ed every run to
read a status and two timestamps (up to 70 sequential round trips per cycle),
resumed one run at a time, and slept the whole interval (300 s) between batches
of 20 however long the backlog was. The store here implements ``run_states`` the
way the Postgres store does, and counts what is asked of it.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest

from baselith.core.orchestration import recovery
from baselith.core.orchestration.checkpoint import (
    STATUS_COMPLETED,
    Checkpoint,
    InMemoryCheckpointStore,
)
from baselith.core.orchestration.checkpoint_projection import (
    RunState,
    load_checkpoints,
    project_run_states,
    state_from_checkpoint,
    state_from_row,
)
from baselith.core.orchestration.recovery import (
    recovery_sweep_loop,
    resume_interrupted_runs,
    run_recovery_cycle,
    sweep_stale_runs,
)

pytestmark = [pytest.mark.unit]


class _CountingStore(InMemoryCheckpointStore):
    """An in-memory store that projects like the Postgres one and counts calls."""

    def __init__(self) -> None:
        super().__init__()
        self.lists = 0
        self.loads: list[str] = []
        self.projections: list[list[str]] = []

    async def list_resumable(self, tenant_id=None, *, limit=None):
        self.lists += 1
        return await super().list_resumable(tenant_id, limit=limit)

    async def load(self, run_id):
        self.loads.append(run_id)
        return await super().load(run_id)

    async def run_states(self, run_ids):
        self.projections.append(list(run_ids))
        states: dict[str, RunState] = {}
        for run_id in run_ids:
            checkpoint = await InMemoryCheckpointStore.load(self, run_id)
            if checkpoint is not None:
                # What a projection returns: facts, not the document.
                state = state_from_checkpoint(checkpoint)
                states[run_id] = RunState(**{**_fields(state), "checkpoint": None})
        return states


def _fields(state: RunState) -> dict[str, Any]:
    return {
        name: getattr(state, name)
        for name in (
            "run_id",
            "status",
            "tenant_id",
            "owner",
            "lease_expires_at",
            "updated_at",
            "loop_progress_at",
            "yielded",
            "orchestrated",
        )
    }


async def _seed(store, run_id, *, age=0.0, lease_in: float | None = None):
    checkpoint = Checkpoint(run_id=run_id, query="q", intent="i", status="running")
    await store.save(checkpoint)
    row = store._store[run_id]
    row["updated_at"] = time.time() - age
    if lease_in is not None:
        row["owner"] = "someone"
        row["lease_expires_at"] = time.time() + lease_in


class _Orchestrator:
    def __init__(self, store, delay: float = 0.0) -> None:
        self.store = store
        self.delay = delay
        self.running = 0
        self.peak = 0
        self.calls: list[str] = []

    async def process(self, query, context=None, run_id=None, resume=False):
        self.running += 1
        self.peak = max(self.peak, self.running)
        try:
            if self.delay:
                await asyncio.sleep(self.delay)
            self.calls.append(run_id)
            checkpoint = await InMemoryCheckpointStore.load(self.store, run_id)
            checkpoint.status = STATUS_COMPLETED
            await InMemoryCheckpointStore.save(self.store, checkpoint)
            return {"response": "ok"}
        finally:
            self.running -= 1


# --------------------------------------------------------------------------- #
# One read for the whole cycle
# --------------------------------------------------------------------------- #


async def test_a_cycle_lists_and_projects_once_for_both_sweeps() -> None:
    store = _CountingStore()
    for i in range(6):
        await _seed(store, f"r{i}", age=900)
    await _seed(store, "wedged", age=9000, lease_in=-1)
    orchestrator = _Orchestrator(store)

    resumed, stale = await run_recovery_cycle(
        orchestrator,
        store,
        stale_after_seconds=3600,
        resume_after_seconds=300,
    )

    assert store.lists == 1  # was one per sweep
    assert len(store.projections) == 1  # one statement, not one load per run
    assert len(store.projections[0]) == 7
    assert sorted(resumed.resumed) == sorted(orchestrator.calls)
    # The projection decided; only runs actually acted on were loaded whole.
    assert set(store.loads) <= set(orchestrator.calls) | set(stale.stale)


async def test_a_run_a_projection_calls_stale_is_judged_again_on_the_fresh_row() -> (
    None
):
    store = _CountingStore()
    await _seed(store, "moved", age=9000, lease_in=-1)
    original = store.run_states

    async def _projection_then_progress(run_ids):
        states = await original(run_ids)
        # The run saves a step after the projection was read.
        store._store["moved"]["updated_at"] = time.time()
        return states

    store.run_states = _projection_then_progress  # type: ignore[method-assign]

    report = await sweep_stale_runs(store, max_age_seconds=3600)

    assert report.stale == []
    assert (await store.load("moved")).status == "running"


async def test_the_stale_sweep_leaves_out_runs_the_resume_pass_just_re_entered() -> (
    None
):
    store = _CountingStore()
    await _seed(store, "just-resumed", age=9000, lease_in=-1)
    orchestrator = _Orchestrator(store)

    resumed, stale = await run_recovery_cycle(
        orchestrator, store, stale_after_seconds=3600, resume_after_seconds=300
    )

    assert resumed.resumed == ["just-resumed"]
    assert stale.stale == []


# --------------------------------------------------------------------------- #
# Fallback for stores that cannot project
# --------------------------------------------------------------------------- #


async def test_a_store_without_run_states_is_read_run_by_run_exactly_as_before() -> (
    None
):
    store = InMemoryCheckpointStore()
    await _seed(store, "a", age=900)
    await _seed(store, "b", age=900)

    states = await project_run_states(store, ["a", "b", "gone"])

    assert set(states) == {"a", "b"}  # a deleted run is simply absent
    assert states["a"].checkpoint is not None  # kept, so the sweep does not reload it


async def test_the_fallback_does_not_load_a_run_twice_when_it_is_resumed() -> None:
    class _NoProjection(_CountingStore):
        run_states = None  # a store with no ``run_states``: the loading fallback

    store = _NoProjection()
    await _seed(store, "r1", age=900)

    report = await resume_interrupted_runs(_Orchestrator(store), store)

    assert report.resumed == ["r1"]
    assert store.loads.count("r1") == 1


async def test_load_checkpoints_uses_load_many_when_the_store_has_it() -> None:
    class _Bulk:
        def __init__(self) -> None:
            self.asked: list[list[str]] = []

        async def load_many(self, run_ids):
            self.asked.append(list(run_ids))
            return {"a": Checkpoint(run_id="a")}

    store = _Bulk()
    assert set(await load_checkpoints(store, ["a", "b"])) == {"a"}
    assert store.asked == [["a", "b"]]


async def test_load_checkpoints_skips_a_run_that_cannot_be_read() -> None:
    class _Flaky:
        async def load(self, run_id):
            if run_id == "bad":
                raise RuntimeError("corrupt row")
            return Checkpoint(run_id=run_id)

    assert set(await load_checkpoints(_Flaky(), ["ok", "bad"])) == {"ok"}


# --------------------------------------------------------------------------- #
# The projection itself
# --------------------------------------------------------------------------- #


def test_a_lease_is_measured_on_the_database_clock() -> None:
    state = state_from_row(
        {"run_id": "r", "status": "running", "owner": "w", "lease_remaining": 30.0},
        now=1_000.0,
    )
    assert state.lease_expires_at == 1_030.0
    assert state.lease_live(now=1_000.0) and not state.lease_live(now=1_031.0)


def test_an_unleased_run_has_no_lease_expiry() -> None:
    state = state_from_row(
        {"run_id": "r", "status": "running", "lease_remaining": None}, now=1.0
    )
    assert state.lease_expires_at is None and not state.lease_live()


def test_progress_is_the_newer_of_the_save_and_the_heartbeat() -> None:
    state = state_from_row(
        {
            "run_id": "r",
            "status": "running",
            "doc_updated_at": 100.0,
            "loop_progress": 250.0,
        }
    )
    assert state.last_progress_at == 250.0
    assert state_from_row({"run_id": "r", "status": "running"}).last_progress_at == 0.0


@pytest.mark.parametrize("junk", ["soon", None, True, [1], {"a": 1}])
def test_a_malformed_stamp_reads_as_no_progress_never_an_error(junk: Any) -> None:
    state = state_from_row(
        {
            "run_id": "r",
            "status": "running",
            "doc_updated_at": junk,
            "loop_progress": junk,
        }
    )
    assert state.last_progress_at == 0.0


# --------------------------------------------------------------------------- #
# Resume concurrency and head-of-line
# --------------------------------------------------------------------------- #


async def test_resumes_run_concurrently_up_to_the_bound() -> None:
    store = _CountingStore()
    for i in range(8):
        await _seed(store, f"r{i}", age=900)
    orchestrator = _Orchestrator(store, delay=0.05)

    started = time.perf_counter()
    report = await resume_interrupted_runs(orchestrator, store, concurrency=4)
    elapsed = time.perf_counter() - started

    assert len(report.resumed) == 8
    assert orchestrator.peak == 4
    assert elapsed < 0.35  # eight 50 ms resumes, four at a time (serial: 0.4 s)


async def test_concurrency_one_is_the_old_serial_behaviour() -> None:
    store = _CountingStore()
    for i in range(4):
        await _seed(store, f"r{i}", age=900)
    orchestrator = _Orchestrator(store, delay=0.01)

    await resume_interrupted_runs(orchestrator, store, concurrency=1)

    assert orchestrator.peak == 1


async def test_a_failed_resume_does_not_stop_its_siblings() -> None:
    store = _CountingStore()
    for name in ("bad", "good1", "good2"):
        await _seed(store, name, age=900)

    class _Picky(_Orchestrator):
        async def process(self, query, context=None, run_id=None, resume=False):
            if run_id == "bad":
                raise RuntimeError("poisoned")
            return await super().process(query, context, run_id, resume)

    report = await resume_interrupted_runs(_Picky(store), store, concurrency=3)

    assert sorted(report.resumed) == ["good1", "good2"]
    assert "poisoned" in report.failed["bad"]


async def test_runs_with_a_live_lease_at_the_front_do_not_hide_the_ones_behind() -> (
    None
):
    """Head-of-line: the sweep used to look only at the first ``max_runs``."""
    store = _CountingStore()
    for i in range(25):
        await _seed(store, f"held{i:02d}", age=5000 + (25 - i), lease_in=3600)
    await _seed(store, "orphan", age=100, lease_in=-1)
    orchestrator = _Orchestrator(store)

    report = await resume_interrupted_runs(orchestrator, store, max_runs=20)

    assert report.resumed == ["orphan"]


async def test_the_backlog_is_reported() -> None:
    store = _CountingStore()
    for i in range(7):
        await _seed(store, f"r{i}", age=900)

    report = await resume_interrupted_runs(_Orchestrator(store), store, max_runs=3)

    assert len(report.resumed) == 3 and report.backlog == 4


# --------------------------------------------------------------------------- #
# The loop does not sleep the interval while a backlog remains
# --------------------------------------------------------------------------- #


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    recorded: list[float] = []
    real = asyncio.sleep

    async def _sleep(delay: float, *args: Any, **kwargs: Any) -> None:
        recorded.append(delay)
        await real(0)

    monkeypatch.setattr(recovery.asyncio, "sleep", _sleep)
    return recorded


async def test_a_backlog_is_drained_without_sleeping_the_interval(
    sleeps: list[float],
) -> None:
    store = _CountingStore()
    for i in range(45):  # more than one cycle's 20
        await _seed(store, f"r{i:02d}", age=900)
    orchestrator = _Orchestrator(store)

    await recovery_sweep_loop(
        orchestrator,
        store,
        interval_seconds=300,
        stale_after_seconds=10_000,
        resume_after_seconds=300,
        max_cycles=3,
    )

    assert len(orchestrator.calls) == 45
    assert 300 not in sleeps  # three cycles, no interval wait in between


async def test_without_a_backlog_the_loop_sleeps_the_interval(
    sleeps: list[float],
) -> None:
    store = _CountingStore()
    await _seed(store, "only", age=900)

    await recovery_sweep_loop(
        _Orchestrator(store),
        store,
        interval_seconds=300,
        stale_after_seconds=10_000,
        resume_after_seconds=300,
        max_cycles=2,
    )

    assert sleeps == [300]


async def test_a_backlog_that_makes_no_progress_does_not_spin(
    sleeps: list[float],
) -> None:
    """Runs that keep failing leave the resumable set never: back to the interval."""
    store = _CountingStore()
    for i in range(30):
        await _seed(store, f"r{i:02d}", age=900)

    class _AlwaysFails(_Orchestrator):
        async def process(self, *args: Any, **kwargs: Any):
            raise RuntimeError("provider down")

    await recovery_sweep_loop(
        _AlwaysFails(store),
        store,
        interval_seconds=300,
        stale_after_seconds=10_000,
        resume_after_seconds=300,
        max_cycles=3,
    )

    assert sleeps == [300, 300]


async def test_a_long_backlog_is_bounded_by_the_burst_cap(sleeps: list[float]) -> None:
    store = _CountingStore()
    for i in range(80):
        await _seed(store, f"r{i:02d}", age=900)

    await recovery_sweep_loop(
        _Orchestrator(store),
        store,
        interval_seconds=300,
        stale_after_seconds=10_000,
        resume_after_seconds=300,
        max_cycles=6,
        max_burst_cycles=2,
    )

    # 20 per cycle; after two back-to-back repeats the loop must sleep once.
    assert 300 in sleeps
