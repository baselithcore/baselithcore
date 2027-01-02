"""Recovery gives up on a run it has re-entered too often without progress.

A run that takes its process down (out of memory, a native crash) leaves its
checkpoint ``running`` and nothing else. Every sweep then resumed it, and every
sweep lost a replica to it. ``process`` is the real orchestrator here and the
death is a ``BaseException`` no handler records, which leaves the checkpoint
exactly as a killed process does; ``tests/chaos/test_durable_process_kill.py``
kills a real process.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from prometheus_client import REGISTRY

from baselith.core.config.orchestration import OrchestrationConfig
from baselith.core.orchestration.checkpoint import (
    STATUS_COMPLETED,
    STATUS_FAILED,
    STATUS_RUNNING,
    Checkpoint,
    CheckpointManager,
    InMemoryCheckpointStore,
)
from baselith.core.orchestration.checkpoint_errors import CheckpointLeaseHeldError
from baselith.core.orchestration.checkpoint_init import init_checkpoint
from baselith.core.orchestration.checkpoint_lease import hand_over_lease
from baselith.core.orchestration.checkpoint_sqlite import SQLiteCheckpointStore
from baselith.core.orchestration.limits import LoopBudget
from baselith.core.orchestration.orchestrator import Orchestrator
from baselith.core.orchestration.recovery import RecoveryReport, run_recovery_cycle
from baselith.core.orchestration.run_events import EventType, get_run_event_stream

pytestmark = [pytest.mark.unit]

INTENT = "attempts"
LIMIT = 3  # the default of ORCHESTRATOR_RECOVERY_MAX_RESUME_ATTEMPTS
METRIC = "mas_recovery_resume_exhausted_total"

Act = Callable[[dict[str, Any]], Awaitable[str]]


class _Died(BaseException):
    """The process went away in the middle of the run."""


class _Handler:
    """A flow handler whose every attempt does what the test says."""

    def __init__(self, act: Act) -> None:
        self._act = act
        self.attempts = 0

    async def handle(self, query: str, context: dict[str, Any]) -> dict[str, Any]:
        self.attempts += 1
        return {"response": await self._act(context)}


async def _die(context: dict[str, Any]) -> str:
    raise _Died


def _orchestrator(store: Any, act: Act) -> tuple[Orchestrator, _Handler]:
    orchestrator = Orchestrator(checkpoint_store=store, default_intent=INTENT)
    handler = _Handler(act)
    orchestrator.register_handler(INTENT, handler)
    return orchestrator, handler


async def _seed(store: Any, run_id: str, **fields: Any) -> None:
    fields = {"query": "q", "intent": INTENT, "tenant_id": "default", **fields}
    await store.save(Checkpoint(run_id=run_id, **fields))


async def _cycle(orchestrator: Any, store: Any, **kwargs: Any) -> RecoveryReport | None:
    """One recovery cycle; ``None`` when the process died in it."""
    try:
        report, _ = await run_recovery_cycle(
            orchestrator,
            store,
            stale_after_seconds=3600,
            resume_after_seconds=0.0,
            **kwargs,
        )
    except _Died:
        return None
    return report


def _given_up() -> float:
    return REGISTRY.get_sample_value(METRIC) or 0.0


@pytest.fixture(params=["memory", "sqlite"])
def store(request: pytest.FixtureRequest, tmp_path: Any) -> Iterator[Any]:
    if request.param == "memory":
        yield InMemoryCheckpointStore()
        return
    opened = SQLiteCheckpointStore(tmp_path / "checkpoints.db")
    yield opened
    opened.close()


# --------------------------------------------------------------------------- #
# The limit
# --------------------------------------------------------------------------- #


async def test_a_run_that_kills_its_process_is_closed_after_the_limit(
    store: Any,
) -> None:
    await _seed(store, "poison")
    orchestrator, handler = _orchestrator(store, _die)

    assert [await _cycle(orchestrator, store) for _ in range(LIMIT)] == [None] * LIMIT
    assert (await store.load("poison")).status == STATUS_RUNNING

    report = await _cycle(orchestrator, store)

    assert handler.attempts == LIMIT, "closed without being re-entered once more"
    assert report is not None and report.resumed == []
    closed = await store.load("poison")
    assert closed.status == STATUS_FAILED
    assert closed.error == report.failed["poison"]
    assert closed.error.startswith("resume_attempts_exhausted: ")
    assert "3 times" in closed.error
    assert closed.resume_attempts == LIMIT
    assert closed.owner is None and closed.lease_expires_at is None
    # A closed run is not resumable: the next cycle does not see it.
    again = await _cycle(orchestrator, store)
    assert again is not None and again.failed == {} and handler.attempts == LIMIT


async def test_closing_a_run_reports_it_everywhere_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from baselith.core.orchestration.run_completion import (
        COMPLETION_NOTIFY_KEY,
        register_completion_notifier,
    )

    told: list[dict[str, Any]] = []

    async def _notify(spec: dict[str, Any], result: dict[str, Any]) -> None:
        told.append(result)

    register_completion_notifier("test.recovery_attempts", _notify)
    store = InMemoryCheckpointStore()
    await _seed(
        store,
        "poison",
        resume_attempts=LIMIT,
        inputs={COMPLETION_NOTIFY_KEY: {"kind": "test.recovery_attempts"}},
    )
    orchestrator, handler = _orchestrator(store, _die)
    before = _given_up()

    with caplog.at_level(logging.WARNING):
        async with get_run_event_stream().subscribe("poison") as events:
            await _cycle(orchestrator, store)
            event = await asyncio.wait_for(anext(events), timeout=1)
            assert events._queue.empty()

    assert handler.attempts == 0
    assert event.type == EventType.ERROR
    assert event.data == {
        "run_id": "poison",
        "error": "resume_attempts_exhausted",
        "resume_attempts": LIMIT,
    }
    assert _given_up() == before + 1
    lines = [r for r in caplog.records if "recovery_run_given_up" in r.getMessage()]
    assert len(lines) == 1 and "poison" in lines[0].getMessage()
    assert len(told) == 1 and told[0]["error"] is True
    assert "resume_attempts_exhausted" in told[0]["response"]


async def test_a_run_that_dies_before_its_checkpoint_is_claimed_is_counted_too() -> (
    None
):
    """The query guard runs before ``process`` claims the run, and can be what dies."""
    store = InMemoryCheckpointStore()
    await _seed(store, "poison")
    orchestrator = SimpleNamespace(process=AsyncMock(side_effect=_Died))

    for _ in range(LIMIT + 1):
        await _cycle(orchestrator, store)

    assert orchestrator.process.await_count == LIMIT
    assert (await store.load("poison")).status == STATUS_FAILED


async def test_a_resume_that_keeps_raising_is_bounded_as_well() -> None:
    store = InMemoryCheckpointStore()
    await _seed(store, "broken")
    orchestrator = SimpleNamespace(process=AsyncMock(side_effect=RuntimeError("no")))

    for _ in range(LIMIT):
        report = await _cycle(orchestrator, store)
        assert report is not None and report.failed == {"broken": "no"}
    await _cycle(orchestrator, store)

    assert orchestrator.process.await_count == LIMIT
    assert (await store.load("broken")).status == STATUS_FAILED


# --------------------------------------------------------------------------- #
# What puts the count back, and what never moves it
# --------------------------------------------------------------------------- #


async def test_a_run_that_completes_a_step_every_time_is_never_closed(
    store: Any,
) -> None:
    await _seed(store, "slow")
    steps = iter(range(LIMIT * 3))

    async def _one_step_then_die(context: dict[str, Any]) -> str:
        done = len(context["checkpoint"].checkpoint.steps)
        for n in range(done + 1):  # what is recorded replays, then one new step

            async def _tool(n: int = n) -> int:
                return n

            await context["checkpoint"].run_step("work", {"n": n}, _tool)
        raise _Died

    orchestrator, handler = _orchestrator(store, _one_step_then_die)

    for _ in steps:
        assert await _cycle(orchestrator, store) is None

    assert handler.attempts == LIMIT * 3
    run = await store.load("slow")
    assert run.status == STATUS_RUNNING and run.resume_attempts == 0


async def test_a_resume_somebody_asked_for_is_not_counted(store: Any) -> None:
    await _seed(store, "asked", resume_attempts=LIMIT - 1)
    orchestrator, _ = _orchestrator(store, _die)

    for _ in range(LIMIT * 2):
        with pytest.raises(_Died):
            await orchestrator.process("q", run_id="asked", resume=True)

    assert (await store.load("asked")).resume_attempts == LIMIT - 1


async def test_a_run_nothing_re_entered_keeps_its_allowance() -> None:
    """A workflow run that finds no free slot was not resumed."""
    from baselith.core.workflows.runtime import RuntimeBusyError
    from baselith.core.workflows.service import set_workflow_service

    store = InMemoryCheckpointStore()
    await _seed(store, "wf", query='"job"', intent="workflow:gated")
    runtime = SimpleNamespace(resume=AsyncMock(side_effect=RuntimeBusyError()))
    set_workflow_service(SimpleNamespace(runtime=runtime))
    try:
        for _ in range(LIMIT * 2):
            report = await _cycle(SimpleNamespace(), store)
            assert report is not None and report.skipped == ["wf"]
    finally:
        set_workflow_service(None)

    run = await store.load("wf")
    assert run.status == STATUS_RUNNING and run.resume_attempts == 0
    assert run.owner is None


async def test_a_run_that_finished_before_the_claim_is_left_alone() -> None:
    class _FinishedMeanwhile(InMemoryCheckpointStore):
        async def claim_resume(self, run_id: str, *args: Any, **kwargs: Any) -> Any:
            self._store[run_id]["status"] = STATUS_COMPLETED
            return await super().claim_resume(run_id, *args, **kwargs)

    store = _FinishedMeanwhile()
    await _seed(store, "done")
    orchestrator, handler = _orchestrator(store, _die)

    report = await _cycle(orchestrator, store)

    assert report is not None and report.skipped == ["done"]
    assert handler.attempts == 0
    run = await store.load("done")
    assert (run.status, run.resume_attempts) == (STATUS_COMPLETED, 0)
    assert run.owner is None


async def test_a_fork_starts_with_its_own_allowance() -> None:
    from baselith.core.orchestration.checkpoint_history import fork_run

    store = InMemoryCheckpointStore(history_enabled=True)
    await _seed(store, "source", resume_attempts=2)

    fork = await fork_run(store, "source", 1, "fork")

    assert fork is not None and fork.resume_attempts == 0


# --------------------------------------------------------------------------- #
# The other runs of the sweep
# --------------------------------------------------------------------------- #


async def test_a_run_that_was_cut_short_before_is_re_entered_alone() -> None:
    """It may be the one that takes the process down, and a run that shares the
    process with it would lose the attempt, and then its allowance, to it."""
    store = InMemoryCheckpointStore()
    await _seed(store, "twice", resume_attempts=2)
    await _seed(store, "once", resume_attempts=1)
    for name in ("new-a", "new-b"):
        await _seed(store, name)
    running: set[str] = set()
    order: list[str] = []
    together: dict[str, set[str]] = {}

    async def _act(context: dict[str, Any]) -> str:
        run_id = context["checkpoint"].run_id
        order.append(run_id)
        running.add(run_id)
        await asyncio.sleep(0.02)
        together[run_id] = set(running)
        running.discard(run_id)
        return "ok"

    orchestrator, _ = _orchestrator(store, _act)

    report = await _cycle(orchestrator, store)

    assert report is not None and len(report.resumed) == 4
    assert together["new-a"] | together["new-b"] == {"new-a", "new-b"}
    assert order[2:] == ["once", "twice"], "least suspect first"
    assert together["once"] == {"once"} and together["twice"] == {"twice"}


# --------------------------------------------------------------------------- #
# The setting
# --------------------------------------------------------------------------- #


def test_the_limit_is_a_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    name = "ORCHESTRATOR_RECOVERY_MAX_RESUME_ATTEMPTS"
    monkeypatch.delenv(name, raising=False)
    assert OrchestrationConfig().recovery_max_resume_attempts == LIMIT
    monkeypatch.setenv(name, "7")
    assert OrchestrationConfig().recovery_max_resume_attempts == 7
    monkeypatch.setenv(name, "-1")
    with pytest.raises(ValueError):
        OrchestrationConfig()


async def test_zero_turns_the_limit_off(store: Any) -> None:
    await _seed(store, "poison")
    orchestrator, handler = _orchestrator(store, _die)

    for _ in range(LIMIT * 2):
        assert await _cycle(orchestrator, store, max_resume_attempts=0) is None

    assert handler.attempts == LIMIT * 2
    run = await store.load("poison")
    assert run.status == STATUS_RUNNING and run.resume_attempts == 0


async def test_a_store_that_cannot_count_is_recovered_as_before() -> None:
    class _NoCount(InMemoryCheckpointStore):
        claim_resume = None  # type: ignore[assignment]

    store = _NoCount()
    await _seed(store, "r1")
    orchestrator, _ = _orchestrator(store, AsyncMock(return_value="ok"))

    report = await _cycle(orchestrator, store)

    assert report is not None and report.resumed == ["r1"]
    assert (await store.load("r1")).status == STATUS_COMPLETED


async def test_a_run_that_keeps_raising_still_goes_stale(store: Any) -> None:
    """The stale sweep judges the row the resume pass left, not an earlier copy."""
    await _seed(store, "silent")
    orchestrator = SimpleNamespace(process=AsyncMock(side_effect=RuntimeError("no")))

    _, stale = await run_recovery_cycle(
        orchestrator, store, stale_after_seconds=0.0, resume_after_seconds=0.0
    )

    assert stale.stale == ["silent"]
    assert (await store.load("silent")).status == STATUS_FAILED


async def test_only_the_first_attempt_adopts_the_lease_the_sweep_took() -> None:
    """A second resume of the same run in that context is a second executor."""
    store = InMemoryCheckpointStore()
    await _seed(store, "handed")
    await store.claim_resume("handed", "sweep", 30.0)

    async def _resume() -> CheckpointManager:
        return await init_checkpoint(
            store, "q", {}, INTENT, LoopBudget(), run_id="handed", resume=True
        )

    with hand_over_lease("handed", "sweep"):
        first = await _resume()
        with pytest.raises(CheckpointLeaseHeldError):
            await _resume()
    assert first.checkpoint.owner == "sweep"
    await first.end_attempt()
    assert (await store.load("handed")).owner is None
