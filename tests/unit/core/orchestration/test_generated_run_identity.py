"""A run nobody named still gets one identity for its tool-hook events.

A plain ``ReActAgent`` or typed ``Agent`` run with no checkpoint, no explicit
run id and no host scope used to send ``run_id=None``: a hook that tracks
where an argument came from across calls (taint), or stops a run or an agent
by id, had nothing to key on. The run entry points now bind a generated run
id (and the agent's ``name`` as agent id when nothing else names it) as the
ambient hook scope. A host scope, the checkpoint's id and an explicit run id
all win, and the generated id reaches the hook events only, never a ledger.
"""

from __future__ import annotations

from typing import Any

import pytest

from baselith.core.orchestration.autonomy import AutonomyLevel, AutonomyPolicy
from baselith.core.orchestration.hook_identity import (
    HookScope,
    current_hook_scope,
    hook_run_scope,
)
from baselith.core.orchestration.hooks import ToolHookEvent, ToolHookRegistry

pytestmark = [pytest.mark.unit]

_FULL = AutonomyPolicy(level=AutonomyLevel.FULLY_AUTONOMOUS)


def _recording() -> tuple[ToolHookRegistry, list[ToolHookEvent]]:
    registry = ToolHookRegistry()
    seen: list[ToolHookEvent] = []

    async def observe(event: ToolHookEvent) -> None:
        seen.append(event)

    registry.register("pre", "*", observe)
    registry.register("post", "*", observe)
    return registry, seen


def _pairs(seen: list[ToolHookEvent]) -> list[tuple[str, str | None, str | None]]:
    return [(event.phase, event.agent_id, event.run_id) for event in seen]


# --- ReAct --------------------------------------------------------------------


class _TextLLM:
    """A text-only service: two tool calls, then a final answer, per run."""

    def __init__(self) -> None:
        self.turn = 0

    async def generate_response(self, **_kw: Any) -> str:
        self.turn += 1
        if self.turn % 3 == 0:
            return "Final Answer: done"
        return "Thought: look\nAction: t()"


def _react(registry: ToolHookRegistry, **kwargs: Any) -> Any:
    from baselith.core.reasoning.react import ReActAgent, ToolDefinition

    async def lookup(**_kw: Any) -> str:
        return "ok"

    agent = ReActAgent(
        tools=[
            ToolDefinition(name="t", fn=lookup, description="d", category="read_only")
        ],
        autonomy_policy=_FULL,
        llm_service=_TextLLM(),
        **kwargs,
    )
    agent._tool_hooks = registry
    return agent


async def test_react_runs_get_one_generated_id_each() -> None:
    registry, seen = _recording()
    agent = _react(registry)
    await agent.run("go")
    first = {run for _p, _a, run in _pairs(seen)}
    seen.clear()
    await agent.run("again")
    second = {run for _p, _a, run in _pairs(seen)}
    # Both phases of both calls of one run share it; the next run differs.
    assert len(first) == 1 and len(second) == 1
    (first_id,), (second_id,) = first, second
    assert first_id and second_id and first_id != second_id
    assert [phase for phase, _a, _r in _pairs(seen)] == ["pre", "post"] * 2
    assert current_hook_scope() == HookScope()


async def test_react_uses_the_agent_name_when_nothing_else_names_it() -> None:
    registry, seen = _recording()
    agent = _react(registry)
    agent.name = "researcher"
    await agent.run("go")
    assert {agent_id for _p, agent_id, _r in _pairs(seen)} == {"researcher"}


async def test_react_explicit_agent_id_beats_the_name() -> None:
    registry, seen = _recording()
    agent = _react(registry)
    agent.name = "researcher"
    agent.agent_id = "agent-7"
    await agent.run("go")
    assert {agent_id for _p, agent_id, _r in _pairs(seen)} == {"agent-7"}


async def test_react_host_scope_wins() -> None:
    registry, seen = _recording()
    agent = _react(registry)
    agent.name = "researcher"
    with hook_run_scope(run_id="host-run", agent_id="host-agent"):
        await agent.run("go")
    assert set(_pairs(seen)) == {
        ("pre", "host-agent", "host-run"),
        ("post", "host-agent", "host-run"),
    }


async def test_react_host_agent_scope_keeps_its_agent_and_gets_a_run() -> None:
    registry, seen = _recording()
    agent = _react(registry)
    agent.name = "researcher"
    with hook_run_scope(agent_id="host-agent"):
        await agent.run("go")
    agents = {agent_id for _p, agent_id, _r in _pairs(seen)}
    runs = {run for _p, _a, run in _pairs(seen)}
    assert agents == {"host-agent"} and len(runs) == 1 and None not in runs


async def test_react_checkpoint_id_wins() -> None:
    from baselith.core.orchestration.checkpoint import Checkpoint, CheckpointManager
    from baselith.core.orchestration.checkpoint_memory import InMemoryCheckpointStore

    store = InMemoryCheckpointStore()
    checkpoint = Checkpoint(run_id="cp-run", query="q")
    await store.save(checkpoint)
    registry, seen = _recording()
    agent = _react(registry, checkpoint=CheckpointManager(store, checkpoint))
    agent.name = "researcher"
    await agent.run("go")
    assert {run for _p, _a, run in _pairs(seen)} == {"cp-run"}
    # No run id was generated, so the name was not bound either.
    assert {agent_id for _p, agent_id, _r in _pairs(seen)} == {None}


# --- typed Agent ----------------------------------------------------------------


class _Service:
    supports_messages = True

    def __init__(
        self, tool: str = "t", arguments: dict[str, Any] | None = None, calls: int = 2
    ) -> None:
        self.tool, self.arguments, self.calls = tool, arguments or {}, calls
        self.turns: list[Any] = []

    def _script(self) -> list[Any]:
        """``calls`` turns of one tool call each, then a final answer."""
        from baselith.core.services.llm.tool_calling import LLMResult, ToolCall

        return [
            LLMResult(
                text=None,
                tool_calls=[
                    ToolCall(id=f"c{n}", name=self.tool, arguments=dict(self.arguments))
                ],
                native=True,
            )
            for n in range(self.calls)
        ] + [LLMResult(text="done", tool_calls=[], native=True)]

    async def generate_messages(self, *_a: Any, **_k: Any) -> Any:
        if not self.turns:
            self.turns = self._script()
        return self.turns.pop(0)


def _typed(registry: ToolHookRegistry | None = None, **kwargs: Any) -> Any:
    from baselith.core.agent.agent import Agent
    from baselith.core.reasoning.react import ToolDefinition

    async def lookup() -> str:
        return "ok"

    agent = Agent(
        tools=[
            ToolDefinition(name="t", fn=lookup, description="d", category="read_only")
        ],
        llm_service=_Service(),
        **kwargs,
    )
    if registry is not None:
        agent._tool_hooks = registry
    return agent


async def test_typed_runs_get_one_generated_id_each() -> None:
    registry, seen = _recording()
    agent = _typed(registry)
    agent.name = "writer"
    await agent.run("go")
    first = set(_pairs(seen))
    seen.clear()
    await agent.run("again")
    second = set(_pairs(seen))
    (first_run,) = {run for _p, _a, run in first}
    (second_run,) = {run for _p, _a, run in second}
    assert first_run and second_run and first_run != second_run
    assert {agent_id for _p, agent_id, _r in first | second} == {"writer"}
    assert current_hook_scope() == HookScope()


async def test_typed_explicit_run_id_and_checkpoint_win() -> None:
    from baselith.core.orchestration.checkpoint import Checkpoint, CheckpointManager
    from baselith.core.orchestration.checkpoint_memory import InMemoryCheckpointStore

    registry, seen = _recording()
    await _typed(registry).run("go", run_id="explicit")
    assert {run for _p, _a, run in _pairs(seen)} == {"explicit"}
    seen.clear()
    store = InMemoryCheckpointStore()
    checkpoint = Checkpoint(run_id="cp-run", query="q")
    await store.save(checkpoint)
    await _typed(registry).run("go", checkpoint=CheckpointManager(store, checkpoint))
    assert {run for _p, _a, run in _pairs(seen)} == {"cp-run"}


async def test_typed_host_scope_wins() -> None:
    registry, seen = _recording()
    agent = _typed(registry)
    agent.name = "writer"
    with hook_run_scope(run_id="host-run", agent_id="host-agent"):
        await agent.run("go")
    assert {(a, r) for _p, a, r in _pairs(seen)} == {("host-agent", "host-run")}


async def test_typed_stream_shares_one_id_and_never_leaks_the_scope() -> None:
    from baselith.core.agent.events import Completed

    registry, seen = _recording()
    agent = _typed(registry)
    between: list[HookScope] = []
    async for event in agent.run_events("go"):
        # The consumer's own context holds no scope between events.
        between.append(current_hook_scope())
        if isinstance(event, Completed):
            break
    assert set(between) == {HookScope()}
    runs = {run for _p, _a, run in _pairs(seen)}
    assert len(runs) == 1 and None not in runs
    assert len(seen) == 4


async def test_typed_stream_closed_early_leaves_no_scope_behind() -> None:
    registry, seen = _recording()
    agent = _typed(registry)
    stream = agent.run_events("go")
    await stream.__anext__()
    assert current_hook_scope() == HookScope()
    await stream.aclose()
    assert current_hook_scope() == HookScope()
    # Started again in a host scope: the host's id wins inside the stream.
    with hook_run_scope(run_id="host-run"):
        async for _event in _typed(registry).run_events("go"):
            assert current_hook_scope() == HookScope(run_id="host-run")
    assert {run for _p, _a, run in _pairs(seen)[-4:]} == {"host-run"}


# --- never durable state --------------------------------------------------------


def _effectful(ledger: Any, effect: list[int]) -> Any:
    from baselith.core.agent.agent import Agent
    from baselith.core.reasoning.react import ToolDefinition

    def charge(amount: int = 1) -> str:
        effect.append(amount)
        return "charged"

    service = _Service("charge", {"amount": 10}, calls=1)
    return Agent(
        tools=[
            ToolDefinition(
                name="charge",
                fn=charge,
                description="d",
                category="external_side_effect",
            )
        ],
        llm_service=service,
        tool_ledger=ledger,
    )


async def test_the_generated_id_never_reaches_the_ledger() -> None:
    from baselith.core.orchestration.idempotency import InMemoryToolLedger

    ledger = InMemoryToolLedger()
    effect: list[int] = []
    await _effectful(ledger, effect).run("pay")
    # No caller run id: the ledger stays off, whatever the hook events say.
    assert len(ledger._entries) == 0
    plain, scoped = InMemoryToolLedger(), InMemoryToolLedger()
    await _effectful(plain, effect).run("pay", run_id="run-1")
    with hook_run_scope(agent_id="host"):
        await _effectful(scoped, effect).run("pay", run_id="run-1")
    assert list(plain._entries) == list(scoped._entries)
    assert len(plain._entries) == 1
