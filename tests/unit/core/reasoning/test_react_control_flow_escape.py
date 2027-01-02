"""A ReAct tool body that raises run-control exceptions stops the run.

Same rule as the typed agent: the gate already lets ``ApprovalPendingError``
and ``BudgetExceededError`` out, and a tool *body* that raises one (a nested
agent that reached an approval gate) must not be turned into an ``Error
executing ...`` observation the model is asked to work around.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from baselith.core.orchestration.autonomy import (
    ApprovalPendingError,
    AutonomyLevel,
    AutonomyPolicy,
)
from baselith.core.orchestration.checkpoint import (
    Checkpoint,
    CheckpointManager,
    InMemoryCheckpointStore,
)
from baselith.core.orchestration.checkpoint_errors import CheckpointConflictError
from baselith.core.orchestration.idempotency import InMemoryToolLedger
from baselith.core.orchestration.limits import BudgetExceededError, LoopBudget
from baselith.core.orchestration.run_control import RunStoppedError
from baselith.core.orchestration.run_failure import steers_run
from baselith.core.reasoning.react import ReActAgent, ToolDefinition

pytestmark = pytest.mark.unit

FULL = AutonomyPolicy(level=AutonomyLevel.FULLY_AUTONOMOUS)

CASES = [
    pytest.param(
        lambda: ApprovalPendingError("nested", "destructive", "run-x"),
        ApprovalPendingError,
        id="approval-pending",
    ),
    pytest.param(
        lambda: BudgetExceededError("max_tool_calls", LoopBudget().snapshot()),
        BudgetExceededError,
        id="budget-exceeded",
    ),
    pytest.param(
        lambda: CheckpointConflictError("run-x", 1),
        CheckpointConflictError,
        id="checkpoint-conflict",
    ),
    pytest.param(
        lambda: RunStoppedError("stopped by an administrator"),
        RunStoppedError,
        id="run-stopped",
    ),
]


@pytest.mark.parametrize(("make", "expected"), CASES)
def test_it_is_never_taken_for_a_model_outage(
    make: Callable[[], BaseException], expected: type[BaseException]
) -> None:
    assert steers_run(make())


def _agent(fn: Callable[..., object], *, category: str, **kwargs: object) -> ReActAgent:
    return ReActAgent(
        tools=[
            ToolDefinition(name="nested", fn=fn, description="d", category=category)
        ],
        autonomy_policy=FULL,
        **kwargs,  # type: ignore[arg-type]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(("make", "expected"), CASES)
async def test_the_exception_reaches_the_caller(
    make: Callable[[], BaseException], expected: type[BaseException]
) -> None:
    async def nested(**_: object) -> str:
        raise make()

    agent = _agent(nested, category="read_only")

    with pytest.raises(expected):
        await agent._execute_tool_call("nested", {})


@pytest.mark.asyncio
@pytest.mark.parametrize(("make", "expected"), CASES)
async def test_it_also_stops_an_overlapped_turn(
    make: Callable[[], BaseException], expected: type[BaseException]
) -> None:
    async def nested(**_: object) -> str:
        raise make()

    async def other(**_: object) -> str:
        return "fine"

    agent = ReActAgent(
        tools=[
            ToolDefinition(
                name="nested", fn=nested, description="d", category="read_only"
            ),
            ToolDefinition(
                name="other", fn=other, description="d", category="read_only"
            ),
        ],
        autonomy_policy=FULL,
    )

    with pytest.raises(expected):
        await agent._execute_tool_calls([("nested", {}), ("other", {})])


@pytest.mark.asyncio
async def test_a_pause_is_not_retried_as_a_transient_failure() -> None:
    """``ApprovalPendingError`` is an ``OSError``; the retry loop must not see it."""
    attempts: list[int] = []

    async def nested(**_: object) -> str:
        attempts.append(1)
        raise ApprovalPendingError("nested", "destructive", "run-x")

    agent = _agent(nested, category="read_only", tool_retries=3, retry_backoff=0.0)

    with pytest.raises(ApprovalPendingError):
        await agent._execute_tool_call("nested", {})

    assert attempts == [1]


@pytest.mark.asyncio
async def test_an_ordinary_error_is_still_an_observation() -> None:
    async def broken(**_: object) -> str:
        raise ValueError("boom")

    observation = await _agent(broken, category="read_only")._execute_tool_call(
        "nested", {}
    )

    assert observation.startswith("Error executing 'nested'")


@pytest.mark.asyncio
@pytest.mark.parametrize(("make", "expected"), CASES)
async def test_a_released_claim_lets_the_resume_run_the_call_again(
    make: Callable[[], BaseException], expected: type[BaseException]
) -> None:
    ledger = InMemoryToolLedger()
    attempts: list[int] = []

    async def nested(**_: object) -> str:
        attempts.append(len(attempts))
        if len(attempts) == 1:
            raise make()
        return "done"

    def build() -> ReActAgent:
        agent = _agent(nested, category="mutating")
        agent._tool_ledger = ledger
        agent._ledger_run_id = "run-ledger"
        return agent

    with pytest.raises(expected):
        await build()._execute_tool_call("nested", {})

    observation = await build()._execute_tool_call("nested", {})

    assert attempts == [0, 1]
    assert "done" in observation


@pytest.mark.asyncio
async def test_a_raising_step_is_not_recorded_in_the_checkpoint() -> None:
    store = InMemoryCheckpointStore()
    checkpoint = Checkpoint(run_id="run-r", query="q")
    await store.save(checkpoint)
    manager = CheckpointManager(store, checkpoint)

    async def nested(**_: object) -> str:
        raise ApprovalPendingError("nested", "destructive", "run-r")

    agent = _agent(nested, category="read_only", checkpoint=manager)

    with pytest.raises(ApprovalPendingError):
        await agent._execute_tool_call("nested", {})

    stored = await store.load("run-r")
    assert stored is not None
    assert not stored.steps
