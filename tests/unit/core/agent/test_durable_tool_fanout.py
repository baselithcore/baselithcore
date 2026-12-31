"""The tool calls of one model turn overlap in a durable run when asked to.

The calls that may overlap (read-only ones, and those declared ``concurrent``)
do not depend on each other. Without a checkpoint they already ran together; with
one they ran one at a time (3 turns of 4 calls took 636 ms against 194 ms).
``ORCHESTRATOR_DURABLE_PARALLEL`` lets them overlap under the checkpoint as
well. Replay does not depend on the order they ran in.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest

from baselith.core.agent import Agent
from baselith.core.config.orchestration import OrchestrationConfig
from baselith.core.config.overrides import override_config
from baselith.core.orchestration.checkpoint import Checkpoint, CheckpointManager
from baselith.core.orchestration.checkpoint_memory import InMemoryCheckpointStore
from baselith.core.orchestration.idempotency import InMemoryToolLedger
from baselith.core.reasoning.react import ToolDefinition
from baselith.core.services.llm.tool_calling import LLMResult, ToolCall
from tests.unit.core.agent.test_agent import _mock_service

pytestmark = pytest.mark.unit

PARALLEL_ON = OrchestrationConfig(durable_parallel=True)


class _Tools:
    """Async tools that record how many of them ran at once."""

    def __init__(self, delay: float = 0.05) -> None:
        self.delay = delay
        self.ran: list[str] = []
        self.running = 0
        self.peak = 0

    def definitions(self) -> list[ToolDefinition]:
        async def look(q: str) -> str:
            self.ran.append(f"look:{q}")
            self.running += 1
            self.peak = max(self.peak, self.running)
            try:
                await asyncio.sleep(self.delay)
            finally:
                self.running -= 1
            return f"found {q}"

        return [ToolDefinition(name="look", fn=look, description="d", concurrent=True)]


def _tool_steps(manager: CheckpointManager) -> list[str]:
    """The steps the tools recorded (the agent also records its model turns)."""
    return [key for key in manager.checkpoint.steps if key.startswith("v2:look:")]


def _turn(*queries: str) -> LLMResult:
    return LLMResult(
        text="",
        tool_calls=[
            ToolCall(id=f"id-{i}", name="look", arguments={"q": q})
            for i, q in enumerate(queries)
        ],
    )


async def _manager(
    store: InMemoryCheckpointStore, run_id: str = "run-1"
) -> CheckpointManager:
    checkpoint = Checkpoint(run_id=run_id, query="q")
    await store.save(checkpoint)
    return CheckpointManager(store, checkpoint)


async def _durable_run(
    tools: _Tools, queries: list[str], *, parallel: bool, store: Any = None
) -> tuple[Any, InMemoryCheckpointStore, CheckpointManager]:
    store = store or InMemoryCheckpointStore()
    manager = await _manager(store)
    agent = Agent(
        tools=tools.definitions(),
        llm_service=_mock_service([_turn(*queries), LLMResult(text="done")]),
        tool_ledger=InMemoryToolLedger(),
    )
    if parallel:
        with override_config(PARALLEL_ON):
            result = await agent.run("q", run_id="run-1", checkpoint=manager)
    else:
        result = await agent.run("q", run_id="run-1", checkpoint=manager)
    return result, store, manager


async def test_the_calls_of_a_turn_overlap_under_a_checkpoint() -> None:
    tools = _Tools(0.05)
    result, _, manager = await _durable_run(tools, ["a", "b", "c", "d"], parallel=True)

    assert result.output == "done"
    assert tools.peak == 4
    assert len(_tool_steps(manager)) == 4


async def test_by_default_a_durable_turn_runs_its_calls_one_at_a_time() -> None:
    tools = _Tools(0.005)
    await _durable_run(tools, ["a", "b", "c"], parallel=False)

    assert tools.peak == 1


async def test_a_turn_wider_than_the_ceiling_runs_eight_at_a_time() -> None:
    tools = _Tools(0.01)
    await _durable_run(tools, [str(i) for i in range(11)], parallel=True)

    assert tools.peak == 8
    assert len(tools.ran) == 11


async def test_the_overlapped_steps_are_the_sequential_steps() -> None:
    queries = ["a", "b", "a", "c"]  # a repeated call is a second occurrence
    _, _, sequential = await _durable_run(_Tools(0.001), queries, parallel=False)
    _, _, overlapped = await _durable_run(_Tools(0.001), queries, parallel=True)

    assert set(sequential.checkpoint.steps) == set(overlapped.checkpoint.steps)
    assert len(_tool_steps(overlapped)) == 4


async def test_an_overlapped_turn_replays_without_executing() -> None:
    tools = _Tools(0.005)
    first, store, _ = await _durable_run(tools, ["a", "b", "c"], parallel=True)
    loaded = await store.load("run-1")
    assert loaded is not None

    replay = _Tools(0.005)
    agent = Agent(
        tools=replay.definitions(),
        llm_service=_mock_service([_turn("c", "a", "b"), LLMResult(text="done")]),
        tool_ledger=InMemoryToolLedger(),
    )
    with override_config(PARALLEL_ON):
        again = await agent.run(
            "q", run_id="run-1", checkpoint=CheckpointManager(store, loaded)
        )

    assert again.output == first.output
    assert replay.ran == []  # a different order, nothing executed twice


async def test_a_step_is_keyed_the_same_whatever_order_the_calls_finished_in() -> None:
    finished = {q: asyncio.Event() for q in "abc"}
    waits_for = {"c": "b", "a": "c"}

    class _Staggered(_Tools):
        def definitions(self) -> list[ToolDefinition]:
            async def look(q: str) -> str:
                if q in waits_for:
                    await finished[waits_for[q]].wait()
                    await asyncio.sleep(0.01)  # let the earlier call be recorded
                finished[q].set()
                return f"found {q}"

            return [
                ToolDefinition(name="look", fn=look, description="d", concurrent=True)
            ]

    _, _, manager = await _durable_run(_Staggered(), ["a", "b", "c"], parallel=True)
    trajectory = [t for t in manager.checkpoint.trajectory if t["tool"] == "look"]

    # completion order was b, c, a; cursors are taken in emission order
    assert [t["args"]["q"] for t in trajectory] == ["b", "c", "a"]
    by_arg = {t["args"]["q"]: t["cursor"] for t in trajectory}
    assert by_arg["a"] < by_arg["b"] < by_arg["c"]


async def test_the_overlapped_calls_run_on_the_tool_pool_with_their_context() -> None:
    """Sync tools overlap too, each on a tool-pool thread carrying the caller's tenant."""
    import threading

    from baselith.core.context import (
        get_tenant_or_default,
        reset_tenant_context,
        set_tenant_context,
    )

    lock = threading.Lock()
    state = {"running": 0, "peak": 0}
    seen: list[tuple[str, str]] = []

    def look(q: str) -> str:
        with lock:
            state["running"] += 1
            state["peak"] = max(state["peak"], state["running"])
            seen.append((threading.current_thread().name, get_tenant_or_default()))
        time.sleep(0.05)
        with lock:
            state["running"] -= 1
        return q

    agent = Agent(
        tools=[ToolDefinition(name="look", fn=look, description="d", concurrent=True)],
        llm_service=_mock_service([_turn("a", "b", "c"), LLMResult(text="done")]),
        tool_ledger=InMemoryToolLedger(),
    )
    manager = await _manager(InMemoryCheckpointStore())
    token = set_tenant_context("tenant-9")
    try:
        with override_config(PARALLEL_ON):
            await agent.run("q", run_id="run-1", checkpoint=manager)
    finally:
        reset_tenant_context(token)

    assert len(seen) == 3
    assert all(name.startswith("baselith-tool") for name, _ in seen)
    assert {tenant for _, tenant in seen} == {"tenant-9"}
    assert state["peak"] == 3


async def test_a_checkpoint_with_positional_steps_keeps_the_turn_sequential() -> None:
    store = InMemoryCheckpointStore()
    legacy = Checkpoint(run_id="run-1", query="q")
    legacy.steps["0:look:abcdef0123456789"] = {
        "tool_name": "look",
        "args": {},
        "result": {"observation": "x", "is_error": False},
        "category": "tool",
        "at": 0.0,
    }
    await store.save(legacy)
    tools = _Tools(0.005)
    agent = Agent(
        tools=tools.definitions(),
        llm_service=_mock_service([_turn("a", "b", "c"), LLMResult(text="done")]),
        tool_ledger=InMemoryToolLedger(),
    )
    with override_config(PARALLEL_ON):
        await agent.run(
            "q", run_id="run-1", checkpoint=CheckpointManager(store, legacy)
        )

    assert tools.peak == 1


async def test_a_hard_failure_cancels_the_calls_still_running() -> None:
    log: list[str] = []

    class _FailingLedger(InMemoryToolLedger):
        """The first claim fails the way an unreachable ledger does."""

        failed = False

        async def begin(self, key: str, *, run_id: str, tool: str) -> Any:
            if not self.failed:
                self.failed = True
                await asyncio.sleep(0.01)
                raise ConnectionError("ledger unreachable")
            return await super().begin(key, run_id=run_id, tool=tool)

    async def look(q: str) -> str:
        try:
            await asyncio.sleep(0.5)
        except asyncio.CancelledError:
            log.append(f"cancelled:{q}")
            raise
        log.append(f"finished:{q}")
        return q

    agent = Agent(
        tools=[ToolDefinition(name="look", fn=look, description="d", concurrent=True)],
        llm_service=_mock_service([_turn("x", "a", "b"), LLMResult(text="done")]),
        tool_ledger=_FailingLedger(),
    )
    manager = await _manager(InMemoryCheckpointStore())
    with override_config(PARALLEL_ON), pytest.raises(ConnectionError):
        await agent.run("q", run_id="run-1", checkpoint=manager)

    assert sorted(log) == ["cancelled:a", "cancelled:b"]
    await asyncio.sleep(0.6)
    assert not any(entry.startswith("finished") for entry in log)
