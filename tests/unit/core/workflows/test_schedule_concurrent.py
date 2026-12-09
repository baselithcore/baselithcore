"""Due scheduled workflows start together; a slow one delays nobody.

``run_due`` ran its due workflows one after the other (six 50 ms runs took
306 ms), and ``run_forever`` awaited the whole pass, so one slow run held back
every workflow behind it and the next pass. Runs now start as tasks. A busy
runtime is not a failed run: the workflow is deferred to the next pass.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from baselith.core.workflows.builder import WorkflowDefinition
from baselith.core.workflows.executor import ExecutionStatus, WorkflowResult
from baselith.core.workflows.runtime import RuntimeBusyError
from baselith.core.workflows.schedule import WorkflowScheduler

pytestmark = pytest.mark.unit

T0 = datetime(2026, 1, 1, 0, 0, 30, tzinfo=UTC)
MINUTE_LATER = T0 + timedelta(minutes=1)


class _Executor:
    def __init__(self, delay: float = 0.05) -> None:
        self.delay = delay
        self.running = 0
        self.peak = 0
        self.started: list[str] = []
        self.finished: list[str] = []
        self.busy_for: set[str] = set()
        self.per_workflow: dict[str, int] = {}
        self.per_workflow_peak: dict[str, int] = {}
        self.delays: dict[str, float] = {}

    async def execute(
        self,
        workflow: WorkflowDefinition,
        initial_input: Any = None,
        checkpoint: Any = None,
    ) -> WorkflowResult:
        if workflow.id in self.busy_for:
            raise RuntimeBusyError("8 workflow runs already in flight")
        self.started.append(workflow.id)
        self.running += 1
        self.peak = max(self.peak, self.running)
        count = self.per_workflow[workflow.id] = (
            self.per_workflow.get(workflow.id, 0) + 1
        )
        self.per_workflow_peak[workflow.id] = max(
            self.per_workflow_peak.get(workflow.id, 0), count
        )
        try:
            await asyncio.sleep(self.delays.get(workflow.id, self.delay))
        finally:
            self.running -= 1
            self.per_workflow[workflow.id] -= 1
        self.finished.append(workflow.id)
        return WorkflowResult(workflow_id=workflow.id, status=ExecutionStatus.COMPLETED)


class _Webhooks:
    def __init__(self) -> None:
        self.events: list[str] = []

    async def emit(
        self, event_type: str, data: dict[str, Any], *, tenant_id: str = "default"
    ) -> list[Any]:
        self.events.append(event_type)
        return []


def _workflow(index: int, schedule: str = "* * * * *") -> WorkflowDefinition:
    return WorkflowDefinition(
        id=f"w{index}", name=f"w{index}", schedule=schedule, on_failure="wf.failed"
    )


def _scheduler(executor: _Executor, count: int, **kwargs: Any) -> WorkflowScheduler:
    scheduler = WorkflowScheduler(executor, clock=lambda: T0, **kwargs)
    for i in range(count):
        scheduler.register(_workflow(i))
    return scheduler


async def test_due_runs_overlap_and_return_in_fire_order() -> None:
    executor = _Executor(0.05)
    scheduler = _scheduler(executor, 6)

    results = await scheduler.run_due(MINUTE_LATER)

    assert executor.peak == 6
    assert [r.workflow_id for r in results] == [f"w{i}" for i in range(6)]
    assert all(r.status is ExecutionStatus.COMPLETED for r in results)


async def test_every_started_workflow_is_rescheduled() -> None:
    scheduler = _scheduler(_Executor(0.001), 2)

    await scheduler.run_due(MINUTE_LATER)

    assert scheduler.due(MINUTE_LATER) == []


async def test_a_busy_runtime_defers_the_run_instead_of_failing_it() -> None:
    executor = _Executor(0.001)
    executor.busy_for = {"w1"}
    webhooks = _Webhooks()
    scheduler = _scheduler(executor, 3, webhook_service=webhooks)

    results = await scheduler.run_due(MINUTE_LATER)

    assert [r.workflow_id for r in results] == ["w0", "w2"]
    assert webhooks.events == []  # no on_failure for a deferral
    # still due: it is retried at the next pass, once the runtime has room
    assert [w.id for w in scheduler.due(MINUTE_LATER)] == ["w1"]
    executor.busy_for = set()
    retried = await scheduler.run_due(MINUTE_LATER + timedelta(seconds=10))
    assert [r.workflow_id for r in retried] == ["w1"]
    assert scheduler.due(MINUTE_LATER + timedelta(seconds=10)) == []


async def test_a_real_failure_is_still_a_failure() -> None:
    class _Boom(_Executor):
        async def execute(
            self, workflow: Any, initial_input: Any = None, checkpoint: Any = None
        ) -> Any:
            raise RuntimeError("kaput")

    webhooks = _Webhooks()
    scheduler = WorkflowScheduler(_Boom(), clock=lambda: T0, webhook_service=webhooks)
    scheduler.register(_workflow(0))

    results = await scheduler.run_due(MINUTE_LATER)

    assert results[0].status is ExecutionStatus.FAILED
    assert webhooks.events == ["wf.failed"]


async def test_a_workflow_is_not_started_again_while_its_run_is_going() -> None:
    executor = _Executor(0.1)
    scheduler = _scheduler(executor, 1)

    first = scheduler.start_due(MINUTE_LATER)
    await asyncio.sleep(0.01)
    second = scheduler.start_due(MINUTE_LATER + timedelta(minutes=1))

    assert len(first) == 1 and second == []
    assert executor.per_workflow_peak["w0"] == 1
    await first[0]
    # it stayed due, and starts once now that the run has ended
    third = scheduler.start_due(MINUTE_LATER + timedelta(minutes=2))
    assert len(third) == 1
    await third[0]


async def test_a_slow_run_does_not_delay_the_next_pass_or_its_neighbours() -> None:
    executor = _Executor(0.001)
    executor.delays = {"slow": 0.4}
    ticks = iter(T0 + timedelta(minutes=i) for i in range(1, 100))
    scheduler = WorkflowScheduler(executor, clock=lambda: next(ticks))
    scheduler.register(WorkflowDefinition(id="slow", name="slow", schedule="* * * * *"))
    scheduler.register(WorkflowDefinition(id="fast", name="fast", schedule="* * * * *"))

    runner = asyncio.ensure_future(scheduler.run_forever(interval=0.02))
    await asyncio.sleep(0.15)
    fast_runs = executor.finished.count("fast")
    slow_finished = "slow" in executor.finished
    runner.cancel()
    with pytest.raises(asyncio.CancelledError):
        await runner

    assert not slow_finished  # still running...
    assert fast_runs >= 3  # ...and the passes carried on without it


async def test_cancelling_the_loop_cancels_the_runs_in_flight() -> None:
    cancelled: list[str] = []

    class _Hanging(_Executor):
        async def execute(
            self, workflow: Any, initial_input: Any = None, checkpoint: Any = None
        ) -> Any:
            try:
                await asyncio.sleep(5)
            except asyncio.CancelledError:
                cancelled.append(workflow.id)
                raise

    scheduler = WorkflowScheduler(_Hanging(), clock=lambda: MINUTE_LATER)
    scheduler.register(WorkflowDefinition(id="h", name="h", schedule="* * * * *"))
    scheduler._entries["h"].next_run_at = T0
    runner = asyncio.ensure_future(scheduler.run_forever(interval=0.01))
    await asyncio.sleep(0.05)
    runner.cancel()
    with pytest.raises(asyncio.CancelledError):
        await runner

    assert cancelled == ["h"]
    assert not scheduler._tasks
