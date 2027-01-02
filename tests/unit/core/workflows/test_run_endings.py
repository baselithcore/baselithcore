"""How a workflow ends when a cap, a lost lease or a failed tool stops it."""

from __future__ import annotations

from typing import Any

import pytest

from baselith.core.orchestration.checkpoint_errors import CheckpointConflictError
from baselith.core.orchestration.limits import BudgetExceededError
from baselith.core.orchestration.run_control import RunStoppedError
from baselith.core.plugins.result import fail, partial
from baselith.core.services.llm.exceptions import LLMProviderError
from baselith.core.workflows.builder import (
    NodeType,
    WorkflowDefinition,
    WorkflowEdge,
    WorkflowNode,
)
from baselith.core.workflows.executor import (
    ExecutionStatus,
    WorkflowExecutor,
    WorkflowResult,
)
from baselith.core.workflows.flow_handler import WorkflowFlowHandler


def _run_of(node: WorkflowNode) -> WorkflowDefinition:
    workflow = WorkflowDefinition(id="w", name="w")
    start = WorkflowNode(id="s", type=NodeType.START, label="s")
    end = WorkflowNode(id="e", type=NodeType.END, label="e")
    for item in (start, node, end):
        workflow.add_node(item)
    workflow.add_edge(WorkflowEdge(id="a", source_id="s", target_id=node.id))
    workflow.add_edge(WorkflowEdge(id="b", source_id=node.id, target_id="e"))
    return workflow


class _Tool:
    """A tool that raises or returns the same thing every time it is called."""

    def __init__(self, outcome: Any) -> None:
        self.outcome = outcome
        self.calls = 0

    async def __call__(self, _last: Any) -> Any:
        self.calls += 1
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome


def _tool_node(tool: _Tool, **options: Any) -> WorkflowNode:
    config = {"fn": tool, "category": "read_only"}
    return WorkflowNode(
        id="t", type=NodeType.TOOL, label="t", config=config, retry_backoff=0, **options
    )


async def _execute(node: WorkflowNode, given: Any = "q") -> WorkflowResult:
    return await WorkflowExecutor().execute(_run_of(node), given)


def _cap() -> BudgetExceededError:
    return BudgetExceededError("max_tool_calls", {})


@pytest.mark.parametrize(
    ("raised", "code"),
    [
        (_cap(), "budget_exceeded"),
        (LLMProviderError("503"), "provider_unavailable"),
        (ValueError("no"), "run_failed"),
    ],
)
async def test_a_failed_run_says_why_as_a_code(raised: Exception, code: str) -> None:
    result = await _execute(_tool_node(_Tool(raised)))
    assert (result.status, result.error_code) == (ExecutionStatus.FAILED, code)


async def test_the_orchestrated_result_carries_the_code() -> None:
    handler = WorkflowFlowHandler(_run_of(_tool_node(_Tool(_cap()))))
    answer = await handler.handle("q", {})
    assert answer["error"] is True
    assert answer["error_code"] == "budget_exceeded"


async def test_a_spent_budget_is_not_retried() -> None:
    capped, broken = _Tool(_cap()), _Tool(ValueError("no"))
    await _execute(_tool_node(capped, retries=2))
    await _execute(_tool_node(broken, retries=2))
    assert (capped.calls, broken.calls) == (1, 3)


@pytest.mark.parametrize("kind", [NodeType.SUBGRAPH, NodeType.ITERATION])
async def test_a_cap_inside_a_nested_run_ends_the_outer_one(kind: NodeType) -> None:
    tool = _Tool(_cap())
    nested = WorkflowNode(
        id="n",
        type=kind,
        label="n",
        retries=2,
        retry_backoff=0,
        config={"workflow": _run_of(_tool_node(tool)), "on_error": "continue"},
    )
    result = await _execute(nested, ["a", "b"])
    assert (result.status, result.error_code) == (
        ExecutionStatus.FAILED,
        "budget_exceeded",
    )
    assert tool.calls == 1


@pytest.mark.parametrize(
    "raised", [CheckpointConflictError("taken"), RunStoppedError("stopped")]
)
async def test_what_is_about_the_run_reaches_the_caller(raised: Exception) -> None:
    tool = _Tool(raised)
    with pytest.raises(type(raised)):
        await _execute(_tool_node(tool, retries=2))
    assert tool.calls == 1


async def test_a_failed_skill_result_fails_the_node_without_quoting_it() -> None:
    tool = _Tool(fail("the upstream said: <secret>", error_code="quota"))
    result = await _execute(_tool_node(tool, retries=1))
    assert result.status is ExecutionStatus.FAILED
    assert result.error == "Tool node 't': the tool failed (quota)"
    assert tool.calls == 2  # a reported failure may be retried


async def test_a_partial_result_is_still_a_result() -> None:
    answer = partial(["one"], "the second page is missing")
    result = await _execute(_tool_node(_Tool(answer)))
    assert result.status is ExecutionStatus.COMPLETED
    assert result.output == answer
