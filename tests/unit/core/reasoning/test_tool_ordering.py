"""Calls of one turn overlap only when they cannot disturb each other."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from baselith.core.agent import Agent
from baselith.core.agent._tool_dispatch import gate_context
from baselith.core.agent._tool_runtime import execute_tool_calls
from baselith.core.agent.as_tool import agent_tool
from baselith.core.config import override_config
from baselith.core.config.orchestration import OrchestrationConfig
from baselith.core.orchestration.autonomy import AutonomyLevel, AutonomyPolicy
from baselith.core.orchestration.checkpoint import (
    Checkpoint,
    CheckpointManager,
    InMemoryCheckpointStore,
)
from baselith.core.reasoning.react import ReActAgent, ToolDefinition
from baselith.core.reasoning.tool_ordering import may_overlap, overlap_groups
from baselith.core.services.llm.tool_calling import ToolCall

pytestmark = pytest.mark.unit


def _tool(name: str, **options: Any) -> ToolDefinition:
    return ToolDefinition(name=name, fn=lambda: "", description="d", **options)


READ = _tool("read", category="read_only")
WRITE = _tool("write", category="mutating")
PLAIN = _tool("plain")


@pytest.mark.parametrize(
    ("tool", "expected"),
    [
        (READ, True),
        (WRITE, False),
        (PLAIN, False),
        (_tool("send", category="external_side_effect"), False),
        (_tool("odd", category="no_such_category"), False),
        (_tool("own_row", category="mutating", concurrent=True), True),
        (_tool("cursor", category="read_only", concurrent=False), False),
    ],
)
def test_only_calls_that_disturb_nothing_may_overlap(
    tool: ToolDefinition, expected: bool
) -> None:
    assert may_overlap(tool) is expected


@pytest.mark.parametrize(
    ("turn", "groups"),
    [
        ([], []),
        ([WRITE], [["write"]]),
        ([READ, READ, READ], [["read", "read", "read"]]),
        (
            [READ, READ, WRITE, READ],
            [["read", "read"], ["write"], ["read"]],
        ),
        ([WRITE, PLAIN, READ], [["write"], ["plain"], ["read"]]),
    ],
)
def test_a_call_with_effects_splits_the_turn(
    turn: list[ToolDefinition], groups: list[list[str]]
) -> None:
    split = overlap_groups(turn, lambda tool: tool)
    assert [[tool.name for tool in group] for group in split] == groups


def test_the_setting_restores_one_overlapping_group() -> None:
    with override_config(OrchestrationConfig(ordered_tool_calls=False)):
        assert len(overlap_groups([WRITE, READ, WRITE], lambda tool: tool)) == 1


class _File:
    """A file whose write takes a moment, so a read beside it sees the old text."""

    def __init__(self) -> None:
        self.text = "old"

    def tools(self) -> list[ToolDefinition]:
        async def write(text: str) -> str:
            await asyncio.sleep(0.01)
            self.text = text
            return "written"

        async def read() -> str:
            return self.text

        return [
            ToolDefinition("write", write, "d", category="mutating"),
            ToolDefinition("read", read, "d", category="read_only"),
        ]


async def _agent_turn(file: _File, checkpoint: Any | None = None) -> list[str]:
    agent = Agent(tools=file.tools(), llm_service=object())
    outcomes = await execute_tool_calls(
        agent,
        [
            ToolCall(id="1", name="read", arguments={}),
            ToolCall(id="2", name="write", arguments={"text": "new"}),
            ToolCall(id="3", name="read", arguments={}),
        ],
        context=gate_context(agent),
        run_id=None,
        step_offset=0,
        checkpoint=checkpoint,
    )
    return [observation for observation, _ in outcomes]


def _assert_in_order(observations: list[str]) -> None:
    before, written, after = observations
    assert "old" in before
    assert "written" in written
    assert "new" in after


async def test_a_typed_agent_reads_what_it_wrote_earlier_in_the_turn() -> None:
    _assert_in_order(await _agent_turn(_File()))


async def test_so_does_a_durable_run_that_overlaps_its_calls() -> None:
    store = InMemoryCheckpointStore()
    checkpoint = Checkpoint(run_id="run-1", query="q")
    await store.save(checkpoint)
    with override_config(OrchestrationConfig(durable_parallel=True)):
        observations = await _agent_turn(
            _File(), checkpoint=CheckpointManager(store, checkpoint)
        )
    _assert_in_order(observations)


@pytest.mark.parametrize("durable", [False, True])
async def test_so_does_a_react_agent(durable: bool) -> None:
    store = InMemoryCheckpointStore()
    checkpoint = Checkpoint(run_id="run-1", query="q")
    await store.save(checkpoint)
    agent = ReActAgent(
        tools=_File().tools(),
        llm_service=object(),
        autonomy_policy=AutonomyPolicy(level=AutonomyLevel.FULLY_AUTONOMOUS),
        checkpoint=CheckpointManager(store, checkpoint) if durable else None,
    )
    with override_config(OrchestrationConfig(durable_parallel=True)):
        observations = await agent._execute_tool_calls(
            [("read", {}), ("write", {"text": "new"}), ("read", {})]
        )
    _assert_in_order(observations)


async def test_a_failed_barrier_stops_the_calls_behind_it() -> None:
    """A run-control error of one call must leave the later ones unstarted."""
    from baselith.core.orchestration.limits import BudgetExceededError

    started: list[str] = []

    async def stop() -> str:
        raise BudgetExceededError("max_tool_calls", {})

    async def later() -> str:
        started.append("later")
        return ""

    agent = Agent(
        tools=[
            ToolDefinition("stop", stop, "d", category="mutating"),
            ToolDefinition("later", later, "d", category="mutating"),
        ],
        llm_service=object(),
    )
    with pytest.raises(BudgetExceededError):
        await execute_tool_calls(
            agent,
            [
                ToolCall(id="1", name="stop", arguments={}),
                ToolCall(id="2", name="later", arguments={}),
            ],
            context=gate_context(agent),
            run_id=None,
            step_offset=0,
        )
    assert started == []


@pytest.mark.parametrize(
    ("inner", "options", "expected"),
    [
        ([READ], {}, True),
        ([READ, WRITE], {}, False),
        ([PLAIN], {}, False),
        ([WRITE], {"concurrent": True}, True),
    ],
)
def test_an_agent_used_as_a_tool_overlaps_when_its_own_tools_may(
    inner: list[ToolDefinition], options: dict[str, Any], expected: bool
) -> None:
    tool = agent_tool(Agent(tools=inner), name="helper", description="d", **options)
    assert may_overlap(tool) is expected
