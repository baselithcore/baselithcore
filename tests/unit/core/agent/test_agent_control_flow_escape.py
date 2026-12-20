"""A tool body that raises run-control exceptions must stop the run, not feed the model.

``ApprovalPendingError`` (a durable pause), ``BudgetExceededError`` (a cap was
hit) and ``CheckpointConflictError`` (another writer owns the run) are the
loop's own control flow. The enforcement gate already lets them out; a *tool
body* that raised one (a nested agent that reached an approval gate, a plugin
that spent past the request's budget) used to have it rendered as an ordinary
``is_error`` observation, so the run carried on, the model was told to "try
something else", and the next recorded step wrote ``running`` over the
persisted ``awaiting_approval``.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from baselith.core.agent import Agent
from baselith.core.orchestration.autonomy import ApprovalPendingError
from baselith.core.orchestration.checkpoint import (
    STATUS_AWAITING_APPROVAL,
    Checkpoint,
    CheckpointManager,
    InMemoryCheckpointStore,
)
from baselith.core.orchestration.checkpoint_errors import CheckpointConflictError
from baselith.core.orchestration.idempotency import InMemoryToolLedger
from baselith.core.orchestration.limits import BudgetExceededError, LoopBudget
from baselith.core.reasoning.react import ToolDefinition
from baselith.core.services.llm.tool_calling import LLMResult
from tests.unit.core.agent.test_agent_messages import _call, _service

pytestmark = pytest.mark.unit


def _pending() -> BaseException:
    return ApprovalPendingError("nested", "destructive", "run-x")


def _budget() -> BaseException:
    return BudgetExceededError("max_tool_calls", LoopBudget().snapshot())


def _conflict() -> BaseException:
    return CheckpointConflictError("run-x", 1)


CASES = [
    pytest.param(_pending, ApprovalPendingError, id="approval-pending"),
    pytest.param(_budget, BudgetExceededError, id="budget-exceeded"),
    pytest.param(_conflict, CheckpointConflictError, id="checkpoint-conflict"),
]


def _raising(make: Callable[[], BaseException], *, category: str) -> ToolDefinition:
    async def nested(task: str) -> str:
        """Hand a task to a nested worker."""
        raise make()

    return ToolDefinition(name="nested", fn=nested, description="d", category=category)


@pytest.mark.asyncio
class TestTheRunStops:
    @pytest.mark.parametrize(("make", "expected"), CASES)
    async def test_the_exception_reaches_the_caller(
        self, make: Callable[[], BaseException], expected: type[BaseException]
    ) -> None:
        svc = _service([_call("nested", {"task": "x"}), LLMResult(text="carried on")])
        agent = Agent(
            tools=[_raising(make, category="read_only")],
            llm_service=svc,
            loop_limits=None,
        )

        with pytest.raises(expected):
            await agent.run("go")

        # The second model turn never happened: the model was not told to retry.
        assert svc.generate_messages.await_count == 1

    async def test_an_ordinary_error_is_still_an_observation(self) -> None:
        async def broken(task: str) -> str:
            """Fail like any tool."""
            raise ValueError("boom")

        svc = _service([_call("broken", {"task": "x"}), LLMResult(text="recovered")])
        agent = Agent(
            tools=[
                ToolDefinition(
                    name="broken", fn=broken, description="d", category="read_only"
                )
            ],
            llm_service=svc,
            loop_limits=None,
        )

        result = await agent.run("go")

        assert result.text == "recovered"

    async def test_the_events_stream_ends_in_failed_not_a_second_turn(self) -> None:
        from baselith.core.agent.events import Failed

        svc = _service([_call("nested", {"task": "x"}), LLMResult(text="carried on")])
        agent = Agent(
            tools=[_raising(_pending, category="read_only")],
            llm_service=svc,
            loop_limits=None,
        )

        events = [event async for event in agent.run_events("go")]

        assert isinstance(events[-1], Failed)
        assert isinstance(events[-1].error, ApprovalPendingError)


@pytest.mark.asyncio
class TestTheLedgerClaimIsReleased:
    @pytest.mark.parametrize(("make", "expected"), CASES)
    async def test_a_retry_of_the_run_can_run_the_call_again(
        self, make: Callable[[], BaseException], expected: type[BaseException]
    ) -> None:
        """An effectful call that paused holds no claim a resume would trip over."""
        ledger = InMemoryToolLedger()
        attempts: list[int] = []

        async def nested(task: str) -> str:
            """Hand a task to a nested worker."""
            attempts.append(len(attempts))
            if len(attempts) == 1:
                raise make()
            return "done"

        tool = ToolDefinition(
            name="nested", fn=nested, description="d", category="mutating"
        )
        first = _service([_call("nested", {"task": "x"}), LLMResult(text="unused")])
        with pytest.raises(expected):
            await Agent(
                tools=[tool], llm_service=first, tool_ledger=ledger, loop_limits=None
            ).run("go", run_id="run-ledger")

        second = _service([_call("nested", {"task": "x"}), LLMResult(text="ok")])
        result = await Agent(
            tools=[tool], llm_service=second, tool_ledger=ledger, loop_limits=None
        ).run("go", run_id="run-ledger")

        assert attempts == [0, 1]
        assert result.text == "ok"


@pytest.mark.asyncio
class TestTheCheckpointKeepsItsPause:
    async def test_a_pause_inside_a_tool_stays_awaiting_approval(self) -> None:
        store = InMemoryCheckpointStore()
        manager = CheckpointManager(store, Checkpoint(run_id="run-p", query="q"))
        await store.save(manager.checkpoint)

        async def nested(task: str) -> str:
            """Hand a task to a nested worker that reached an approval gate."""
            await manager.await_approval("wipe", "destructive", "digest-1")
            raise ApprovalPendingError("wipe", "destructive", "run-p")

        tool = ToolDefinition(
            name="nested", fn=nested, description="d", category="read_only"
        )
        svc = _service([_call("nested", {"task": "x"}), LLMResult(text="carried on")])

        with pytest.raises(ApprovalPendingError):
            await Agent(tools=[tool], llm_service=svc, loop_limits=None).run(
                "go", checkpoint=manager
            )

        stored: Any = await store.load("run-p")
        assert stored.status == STATUS_AWAITING_APPROVAL
        assert stored.pending_approval is not None
        # The interrupted call was not recorded as done, so the resume runs it.
        assert not [s for s in stored.steps.values() if s["tool_name"] == "nested"]
