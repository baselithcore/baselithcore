"""The ambient hook scope names the agent and run of calls nobody labelled.

A host that owns its own tool loop on top of the core ``Agent`` cannot pass a
``run_id`` without turning on the idempotency ledger, and usually sets no
``agent_id``. :func:`hook_run_scope` lets it name both for the tool-hook
events only: an explicit id on the context or the agent still wins, and the
ambient run id never reaches a ledger key.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from baselith.core.orchestration.autonomy import AutonomyLevel, AutonomyPolicy
from baselith.core.orchestration.enforcement import enforce_tool_invocation
from baselith.core.orchestration.hook_identity import (
    HookScope,
    current_hook_scope,
    hook_run_scope,
    resolve_hook_identity,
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


def _ids(seen: list[ToolHookEvent]) -> dict[str, tuple[str | None, str | None]]:
    return {event.phase: (event.agent_id, event.run_id) for event in seen}


# --- the scope itself ---------------------------------------------------------


def test_the_hook_module_re_exports_the_scope() -> None:
    from baselith.core.orchestration import hooks

    assert hooks.hook_run_scope is hook_run_scope
    assert hooks.current_hook_scope is current_hook_scope
    assert hooks.HookScope is HookScope


def test_no_scope_is_empty() -> None:
    assert current_hook_scope() == HookScope(run_id=None, agent_id=None)


def test_scope_binds_and_restores() -> None:
    with hook_run_scope(run_id="r-1", agent_id="a-1") as scope:
        assert scope == HookScope(run_id="r-1", agent_id="a-1")
        assert current_hook_scope() == scope
    assert current_hook_scope() == HookScope()


def test_scope_restores_when_the_body_raises() -> None:
    with pytest.raises(RuntimeError), hook_run_scope(run_id="r-1"):
        raise RuntimeError("boom")
    assert current_hook_scope() == HookScope()


def test_inner_values_win_and_none_inherits() -> None:
    with hook_run_scope(run_id="outer-run", agent_id="outer-agent"):
        with hook_run_scope(agent_id="inner-agent"):
            assert current_hook_scope() == HookScope("outer-run", "inner-agent")
        with hook_run_scope(run_id="inner-run"):
            assert current_hook_scope() == HookScope("inner-run", "outer-agent")
        assert current_hook_scope() == HookScope("outer-run", "outer-agent")


async def test_scope_survives_awaits_and_reaches_child_tasks() -> None:
    async def read_later() -> HookScope:
        await asyncio.sleep(0)
        return current_hook_scope()

    with hook_run_scope(run_id="r-2", agent_id="a-2"):
        await asyncio.sleep(0)
        assert current_hook_scope() == HookScope("r-2", "a-2")
        task = asyncio.create_task(read_later())
        gathered = await asyncio.gather(read_later(), read_later())
        assert await task == HookScope("r-2", "a-2")
        assert set(gathered) == {HookScope("r-2", "a-2")}


async def test_sibling_tasks_do_not_see_each_others_scope() -> None:
    entered = asyncio.Event()
    release = asyncio.Event()

    async def scoped() -> None:
        with hook_run_scope(run_id="mine"):
            entered.set()
            await release.wait()

    async def unscoped() -> HookScope:
        await entered.wait()
        try:
            return current_hook_scope()
        finally:
            release.set()

    _, other = await asyncio.gather(scoped(), unscoped())
    assert other == HookScope()


def test_values_are_bounded_and_stripped_of_control_characters() -> None:
    dirty = "ru\u0000n\u001b[31m‮-​1\n"
    with hook_run_scope(run_id=dirty, agent_id="x" * 1000) as scope:
        assert scope.run_id == "run[31m-1"
        assert scope.agent_id == "x" * 256


def test_a_value_of_only_control_characters_is_none() -> None:
    with hook_run_scope(run_id="outer"):
        with hook_run_scope(run_id="\u0000\u0007 \t") as scope:
            # Nothing usable: the outer value is inherited, never a blank id.
            assert scope.run_id == "outer"


def test_a_non_string_value_is_rejected() -> None:
    with pytest.raises(TypeError):
        with hook_run_scope(run_id=42):  # type: ignore[arg-type]
            pass


def test_resolver_order_explicit_then_ambient_then_none() -> None:
    assert resolve_hook_identity(None, None) == (None, None)
    with hook_run_scope(run_id="amb-run", agent_id="amb-agent"):
        assert resolve_hook_identity(None, None) == ("amb-agent", "amb-run")
        assert resolve_hook_identity("explicit", None) == ("explicit", "amb-run")
        assert resolve_hook_identity(None, "run-x") == ("amb-agent", "run-x")
        assert resolve_hook_identity("", "") == ("amb-agent", "amb-run")


# --- every event site resolves through it -------------------------------------


async def test_chokepoint_pre_event_reads_the_scope() -> None:
    registry, seen = _recording()
    with hook_run_scope(run_id="r-3", agent_id="a-3"):
        await enforce_tool_invocation({"tool_hooks": registry}, "t", args={})
    assert _ids(seen) == {"pre": ("a-3", "r-3")}


async def test_chokepoint_context_keys_win_over_the_scope() -> None:
    registry, seen = _recording()
    with hook_run_scope(run_id="amb-run", agent_id="amb-agent"):
        await enforce_tool_invocation(
            {"tool_hooks": registry, "agent_id": "ctx-agent", "run_id": "ctx-run"},
            "t",
            args={},
        )
    assert _ids(seen) == {"pre": ("ctx-agent", "ctx-run")}


def _react(registry: ToolHookRegistry) -> Any:
    from baselith.core.reasoning.react import ReActAgent, ToolDefinition

    async def lookup(**_kw: Any) -> str:
        return "ok"

    agent = ReActAgent(
        tools=[
            ToolDefinition(name="t", fn=lookup, description="d", category="read_only")
        ],
        autonomy_policy=_FULL,
    )
    agent._tool_hooks = registry
    return agent


async def test_react_both_phases_read_the_scope() -> None:
    registry, seen = _recording()
    agent = _react(registry)
    with hook_run_scope(run_id="r-4", agent_id="a-4"):
        await agent._execute_tool_call("t", {})
    assert _ids(seen) == {"pre": ("a-4", "r-4"), "post": ("a-4", "r-4")}


async def test_react_explicit_agent_id_wins_over_the_scope() -> None:
    registry, seen = _recording()
    agent = _react(registry)
    agent.agent_id = "react-7"
    with hook_run_scope(run_id="r-4", agent_id="a-4"):
        await agent._execute_tool_call("t", {})
    assert _ids(seen) == {"pre": ("react-7", "r-4"), "post": ("react-7", "r-4")}


class _Service:
    supports_messages = True

    def __init__(self, tool: str = "t", arguments: dict[str, Any] | None = None):
        from baselith.core.services.llm.tool_calling import LLMResult, ToolCall

        self.turns = [
            LLMResult(
                text=None,
                tool_calls=[ToolCall(id="c1", name=tool, arguments=arguments or {})],
                native=True,
            ),
            LLMResult(text="done", tool_calls=[], native=True),
        ]

    async def generate_messages(self, *_a: Any, **_k: Any) -> Any:
        return self.turns.pop(0)


def _typed(registry: ToolHookRegistry, **kwargs: Any) -> Any:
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
    agent._tool_hooks = registry
    return agent


async def test_typed_agent_both_phases_read_the_scope() -> None:
    registry, seen = _recording()
    agent = _typed(registry)
    with hook_run_scope(run_id="r-5", agent_id="a-5"):
        await agent.run("go")
    assert _ids(seen) == {"pre": ("a-5", "r-5"), "post": ("a-5", "r-5")}


async def test_typed_agent_explicit_run_id_wins_over_the_scope() -> None:
    registry, seen = _recording()
    agent = _typed(registry)
    with hook_run_scope(run_id="amb", agent_id="a-5"):
        await agent.run("go", run_id="run-explicit")
    assert _ids(seen) == {
        "pre": ("a-5", "run-explicit"),
        "post": ("a-5", "run-explicit"),
    }


async def test_parallel_both_phases_read_the_scope() -> None:
    from baselith.core.orchestration.parallel import ParallelToolExecutor, ToolCall

    registry, seen = _recording()
    executor = ParallelToolExecutor(autonomy_policy=_FULL, tool_hooks=registry)

    async def lookup() -> str:
        return "ok"

    executor.register_tool("t", lookup, category="read_only")
    with hook_run_scope(run_id="r-6", agent_id="a-6"):
        await executor.execute_parallel([ToolCall(tool_name="t")])
    assert _ids(seen) == {"pre": ("a-6", "r-6"), "post": ("a-6", "r-6")}


async def test_parallel_explicit_ids_win_over_the_scope() -> None:
    from baselith.core.orchestration.parallel import ParallelToolExecutor, ToolCall

    registry, seen = _recording()
    executor = ParallelToolExecutor(
        autonomy_policy=_FULL, tool_hooks=registry, agent_id="planner", run_id="r-x"
    )

    async def lookup() -> str:
        return "ok"

    executor.register_tool("t", lookup, category="read_only")
    with hook_run_scope(run_id="amb", agent_id="amb"):
        await executor.execute_parallel([ToolCall(tool_name="t")])
    assert _ids(seen) == {"pre": ("planner", "r-x"), "post": ("planner", "r-x")}


# --- never durable state ------------------------------------------------------


def _effectful(ledger: Any, effect: list[int]) -> Any:
    from baselith.core.agent.agent import Agent
    from baselith.core.reasoning.react import ToolDefinition

    def charge(amount: int = 1) -> str:
        effect.append(amount)
        return "charged"

    return Agent(
        tools=[
            ToolDefinition(
                name="charge",
                fn=charge,
                description="d",
                category="external_side_effect",
            )
        ],
        llm_service=_Service("charge", {"amount": 10}),
        tool_ledger=ledger,
    )


async def test_the_ambient_run_id_never_changes_a_ledger_key() -> None:
    from baselith.core.orchestration.idempotency import InMemoryToolLedger

    plain, scoped = InMemoryToolLedger(), InMemoryToolLedger()
    effect: list[int] = []
    await _effectful(plain, effect).run("pay", run_id="run-1")
    with hook_run_scope(run_id="ambient-run", agent_id="host"):
        await _effectful(scoped, effect).run("pay", run_id="run-1")
    assert list(plain._entries) == list(scoped._entries)
    assert len(plain._entries) == 1


async def test_the_ambient_run_id_never_turns_the_ledger_on() -> None:
    from baselith.core.orchestration.idempotency import InMemoryToolLedger

    ledger = InMemoryToolLedger()
    effect: list[int] = []
    with hook_run_scope(run_id="ambient-run"):
        for _ in range(2):
            await _effectful(ledger, effect).run("pay")
    # No caller run id: nothing to deduplicate against, so both calls ran.
    assert effect == [10, 10]
    assert len(ledger._entries) == 0
