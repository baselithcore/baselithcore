"""The tool calls of one ReAct turn overlap under a checkpoint when asked to.

Same contract as the typed agent's (``test_durable_tool_fanout``): off by
default, ``ORCHESTRATOR_DURABLE_PARALLEL`` overlaps the calls of a native
multi-tool turn, replay does not depend on the order they ran in.
"""

from __future__ import annotations

import asyncio

import pytest

from baselith.core.config.orchestration import OrchestrationConfig
from baselith.core.config.overrides import override_config
from baselith.core.orchestration.autonomy import AutonomyLevel, AutonomyPolicy
from baselith.core.orchestration.checkpoint import Checkpoint, CheckpointManager
from baselith.core.orchestration.checkpoint_memory import InMemoryCheckpointStore
from baselith.core.reasoning.react import ReActAgent, ToolDefinition
from baselith.core.services.llm.tool_calling import LLMResult, ToolCall
from tests.unit.core.reasoning.test_react_native import ScriptedNativeLLM

pytestmark = pytest.mark.unit

PARALLEL_ON = OrchestrationConfig(durable_parallel=True)


class _Look:
    def __init__(self, delay: float = 0.03) -> None:
        self.delay = delay
        self.ran: list[str] = []
        self.running = 0
        self.peak = 0

    def tool(self) -> ToolDefinition:
        async def look(q: str) -> str:
            self.ran.append(q)
            self.running += 1
            self.peak = max(self.peak, self.running)
            try:
                await asyncio.sleep(self.delay)
            finally:
                self.running -= 1
            return f"found {q}"

        return ToolDefinition(
            name="look", fn=look, description="d", category="read_only"
        )


def _turn(*queries: str) -> LLMResult:
    return LLMResult(
        text=None,
        tool_calls=[
            ToolCall(id=f"id-{i}", name="look", arguments={"q": q})
            for i, q in enumerate(queries)
        ],
        stop_reason="tool_use",
    )


def _agent(look: _Look, script: list[LLMResult], manager: CheckpointManager):
    return ReActAgent(
        tools=[look.tool()],
        llm_service=ScriptedNativeLLM(script),
        native_tools=True,
        autonomy_policy=AutonomyPolicy(level=AutonomyLevel.FULLY_AUTONOMOUS),
        checkpoint=manager,
    )


async def _manager(store: InMemoryCheckpointStore) -> CheckpointManager:
    checkpoint = Checkpoint(run_id="react-1", query="q")
    await store.save(checkpoint)
    return CheckpointManager(store, checkpoint)


async def _run(look: _Look, queries: list[str], *, parallel: bool):
    store = InMemoryCheckpointStore()
    manager = await _manager(store)
    agent = _agent(look, [_turn(*queries), LLMResult(text="done")], manager)
    if parallel:
        with override_config(PARALLEL_ON):
            await agent.run("q")
    else:
        await agent.run("q")
    return store, manager


async def test_a_durable_turn_overlaps_its_calls_when_asked() -> None:
    look = _Look()
    _, manager = await _run(look, ["a", "b", "c", "d"], parallel=True)

    assert look.peak == 4
    assert len([k for k in manager.checkpoint.steps if k.startswith("v2:look:")]) == 4


async def test_by_default_a_durable_turn_is_sequential() -> None:
    look = _Look(0.005)
    await _run(look, ["a", "b", "c"], parallel=False)

    assert look.peak == 1


async def test_the_ceiling_is_eight() -> None:
    look = _Look(0.01)
    await _run(look, [str(i) for i in range(11)], parallel=True)

    assert look.peak == 8
    assert len(look.ran) == 11


async def test_the_steps_are_the_sequential_steps() -> None:
    queries = ["a", "b", "a"]
    _, sequential = await _run(_Look(0.001), queries, parallel=False)
    _, overlapped = await _run(_Look(0.001), queries, parallel=True)

    assert set(sequential.checkpoint.steps) == set(overlapped.checkpoint.steps)


async def test_an_overlapped_turn_replays_in_any_order_without_executing() -> None:
    store, _ = await _run(_Look(0.005), ["a", "b", "c"], parallel=True)
    loaded = await store.load("react-1")
    assert loaded is not None

    again = _Look(0.005)
    resumed = _agent(
        again,
        [_turn("c", "a", "b"), LLMResult(text="done")],
        CheckpointManager(store, loaded),
    )
    with override_config(PARALLEL_ON):
        await resumed.run("q")

    assert again.ran == []
