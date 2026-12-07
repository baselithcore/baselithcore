"""Both phases of a tool call carry the same agent, run and tenant.

A hook that correlates calls (the result of one with the arguments of the
next) keys on these fields; a pre event and a post event of one call that
disagree on any of them never match. Also: the obligations hooks return reach
the audit trail, and the grant record is attributed to the system.
"""

from __future__ import annotations

from typing import Any

import pytest

from baselith.core.orchestration.autonomy import (
    ApprovalRequiredError,
    AutonomyLevel,
    AutonomyPolicy,
)
from baselith.core.orchestration.contract import (
    AgentContract,
    ContractValidator,
)
from baselith.core.orchestration.enforcement import enforce_tool_invocation
from baselith.core.orchestration.hooks import (
    RedactArgs,
    RequireApproval,
    ToolHookEvent,
    ToolHookRegistry,
)

pytestmark = [pytest.mark.unit]

_FULL = AutonomyPolicy(level=AutonomyLevel.FULLY_AUTONOMOUS)


def _validator(name: str) -> ContractValidator:
    return ContractValidator(AgentContract(name=name, version="1.0", identity="t"))


def _recording() -> tuple[ToolHookRegistry, list[ToolHookEvent]]:
    registry = ToolHookRegistry()
    seen: list[ToolHookEvent] = []

    async def observe(event: ToolHookEvent) -> None:
        seen.append(event)

    registry.register("pre", "*", observe)
    registry.register("post", "*", observe)
    return registry, seen


def _phases(seen: list[ToolHookEvent]) -> dict[str, ToolHookEvent]:
    return {event.phase: event for event in seen}


class _Scope:
    """A child checkpoint scope: run-level id and a per-scope ledger id."""

    run_id = "run-1"
    ledger_run_id = "run-1/crew/task-0"

    def approval_decision(self, *args: Any) -> None:
        return None

    def next_occurrence(self, *args: Any) -> int:
        return 0

    async def run_step(self, name: str, payload: Any, fn: Any, **kwargs: Any) -> Any:
        return await fn()


# --- ReAct --------------------------------------------------------------------


def _react(registry: ToolHookRegistry, **kwargs: Any) -> Any:
    from baselith.core.reasoning.react import ReActAgent, ToolDefinition

    async def lookup(**_kw: Any) -> str:
        return "ok"

    agent = ReActAgent(
        tools=[
            ToolDefinition(name="t", fn=lookup, description="d", category="read_only")
        ],
        autonomy_policy=_FULL,
        **kwargs,
    )
    agent._tool_hooks = registry
    return agent


async def test_react_agent_id_is_the_contract_name_on_both_phases() -> None:
    registry, seen = _recording()
    agent = _react(registry, contract_validator=_validator("atlas"))
    await agent._execute_tool_call("t", {})
    phases = _phases(seen)
    assert phases["pre"].agent_id == phases["post"].agent_id == "atlas"


async def test_react_explicit_agent_id_wins() -> None:
    registry, seen = _recording()
    agent = _react(registry, contract_validator=_validator("atlas"))
    agent.agent_id = "react-7"
    await agent._execute_tool_call("t", {})
    assert {e.agent_id for e in seen} == {"react-7"}


async def test_react_without_identity_is_none() -> None:
    registry, seen = _recording()
    await _react(registry)._execute_tool_call("t", {})
    assert {e.agent_id for e in seen} == {None}


async def test_react_run_id_agrees_inside_a_child_scope() -> None:
    registry, seen = _recording()
    agent = _react(registry, checkpoint=_Scope())
    await agent._execute_tool_call("t", {})
    phases = _phases(seen)
    assert phases["pre"].run_id == phases["post"].run_id == "run-1"


# --- typed agent --------------------------------------------------------------


def _typed(registry: ToolHookRegistry) -> Any:
    from baselith.core.agent.agent import Agent
    from baselith.core.reasoning.react import ToolDefinition

    async def lookup() -> str:
        return "ok"

    agent = Agent(
        tools=[
            ToolDefinition(name="t", fn=lookup, description="d", category="read_only")
        ]
    )
    agent._tool_hooks = registry
    agent._contract_validator = _validator("writer")
    return agent


async def test_typed_agent_ids_agree_inside_a_child_scope() -> None:
    from baselith.core.agent._tool_dispatch import gate_context
    from baselith.core.agent._tool_runtime import execute_tool_calls
    from baselith.core.services.llm.tool_calling import ToolCall

    registry, seen = _recording()
    agent = _typed(registry)
    context = gate_context(agent)
    context["run_id"] = "run-1"  # what the loop puts there (the run-level id)
    await execute_tool_calls(
        agent,
        [ToolCall(id="c1", name="t", arguments={})],
        context=context,
        run_id="run-1/crew/task-0",  # the scope's ledger id
        step_offset=0,
    )
    phases = _phases(seen)
    assert phases["pre"].run_id == phases["post"].run_id == "run-1"
    assert phases["pre"].agent_id == phases["post"].agent_id == "writer"


async def test_typed_agent_loop_puts_the_run_level_id_on_both_phases() -> None:
    from baselith.core.agent.agent import Agent
    from baselith.core.reasoning.react import ToolDefinition
    from baselith.core.services.llm.tool_calling import LLMResult, ToolCall

    class _Service:
        supports_messages = True

        def __init__(self) -> None:
            self.turns = [
                LLMResult(
                    text=None,
                    tool_calls=[ToolCall(id="c1", name="t", arguments={})],
                    native=True,
                ),
                LLMResult(text="done", tool_calls=[], native=True),
            ]

        async def generate_messages(self, *_a: Any, **_k: Any) -> Any:
            return self.turns.pop(0)

    async def lookup() -> str:
        return "ok"

    registry, seen = _recording()
    agent = Agent(
        tools=[
            ToolDefinition(name="t", fn=lookup, description="d", category="read_only")
        ],
        llm_service=_Service(),
    )
    agent._tool_hooks = registry
    await agent.run("go", run_id="run-5")
    phases = _phases(seen)
    assert phases["pre"].run_id == phases["post"].run_id == "run-5"


# --- parallel executor --------------------------------------------------------


def _parallel(registry: ToolHookRegistry, **kwargs: Any) -> Any:
    from baselith.core.orchestration.parallel import ParallelToolExecutor

    executor = ParallelToolExecutor(
        autonomy_policy=_FULL, tool_hooks=registry, **kwargs
    )

    async def lookup() -> str:
        return "ok"

    executor.register_tool("t", lookup, category="read_only")
    return executor


async def test_parallel_ids_and_tenant_agree_on_both_phases() -> None:
    from baselith.core.context import reset_tenant_context, set_tenant_context
    from baselith.core.orchestration.parallel import ToolCall

    registry, seen = _recording()
    executor = _parallel(registry, agent_id="planner", run_id="run-3")
    token = set_tenant_context("t-9")
    try:
        results = await executor.execute_parallel([ToolCall(tool_name="t")])
    finally:
        reset_tenant_context(token)
    assert results[0].success
    phases = _phases(seen)
    for event in phases.values():
        assert (event.agent_id, event.run_id, event.tenant_id) == (
            "planner",
            "run-3",
            "t-9",
        )


async def test_parallel_defaults_leave_ids_unset() -> None:
    from baselith.core.orchestration.parallel import ToolCall

    registry, seen = _recording()
    await _parallel(registry).execute_parallel([ToolCall(tool_name="t")])
    assert {(e.agent_id, e.run_id) for e in seen} == {(None, None)}


async def test_parallel_rate_limiter_sees_the_tenant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from baselith.core.context import reset_tenant_context, set_tenant_context
    from baselith.core.orchestration.parallel import ToolCall

    tenants: list[str | None] = []

    class _Limiter:
        def check(self, tool: str, category: str, *, tenant_id: str | None) -> None:
            tenants.append(tenant_id)

    from baselith.core.orchestration import rate_limit

    monkeypatch.setattr(rate_limit, "get_default_tool_rate_limiter", _Limiter)
    registry, _ = _recording()
    executor = _parallel(registry)
    token = set_tenant_context("t-9")
    try:
        await executor.execute_parallel([ToolCall(tool_name="t")])
    finally:
        reset_tenant_context(token)
    assert tenants == ["t-9"]


# --- obligations on the audit trail -------------------------------------------


class _Sink:
    def __init__(self) -> None:
        self.events: list[Any] = []

    async def write(self, event: Any) -> None:
        self.events.append(event)


@pytest.fixture
def audit_sink(monkeypatch: pytest.MonkeyPatch) -> _Sink:
    from baselith.core.observability import audit as audit_module

    sink = _Sink()
    logger = audit_module.AuditLogger(sinks=[sink])
    monkeypatch.setattr(audit_module, "get_audit_logger", lambda: logger)
    return sink


class _Human:
    def __init__(self, answer: bool) -> None:
        self.answer = answer

    async def request_approval(self, *_a: Any, **_k: Any) -> bool:
        return self.answer


def _obligating() -> ToolHookRegistry:
    registry = ToolHookRegistry()

    async def decide(event: ToolHookEvent) -> list[Any]:
        return [
            RequireApproval("pii", rule="r-approve"),
            RedactArgs(("iban", "email"), rule="r-mask"),
            RedactArgs(("email",), rule="r-mask"),
        ]

    registry.register("pre", "*", decide)
    return registry


def _details(sink: _Sink, event_type: str) -> dict[str, Any]:
    matching = [e for e in sink.events if e.event_type.value == event_type]
    assert len(matching) == 1
    return dict(matching[0].details)


async def test_obligations_are_recorded_on_tool_invoke(audit_sink: _Sink) -> None:
    ctx = {"tool_hooks": _obligating(), "human_intervention": _Human(True)}
    await enforce_tool_invocation(
        ctx, "send", args={"to": "a@example.com"}, accepts_rewrite=True
    )
    details = _details(audit_sink, "tool.invoke")
    assert details["hook_rules"] == ["r-approve", "r-mask"]
    assert details["approval_required_by_hook"] is True
    assert details["redacted_kinds"] == ["email", "iban"]
    assert "a@example.com" not in repr(details)


async def test_obligations_are_recorded_on_tool_blocked(audit_sink: _Sink) -> None:
    ctx = {"tool_hooks": _obligating(), "human_intervention": _Human(False)}
    with pytest.raises(ApprovalRequiredError):
        await enforce_tool_invocation(
            ctx, "send", args={"to": "a@example.com"}, accepts_rewrite=True
        )
    details = _details(audit_sink, "tool.blocked")
    assert details["hook_rules"] == ["r-approve", "r-mask"]
    assert details["approval_required_by_hook"] is True
    assert details["redacted_kinds"] == ["email", "iban"]


async def test_no_obligations_adds_no_keys(audit_sink: _Sink) -> None:
    await enforce_tool_invocation({"tool_hooks": ToolHookRegistry()}, "s", args={})
    details = _details(audit_sink, "tool.invoke")
    assert not {"hook_rules", "approval_required_by_hook", "redacted_kinds"} & set(
        details
    )


async def test_refused_redaction_records_rules_but_no_kinds(audit_sink: _Sink) -> None:
    registry = ToolHookRegistry()

    async def mask(event: ToolHookEvent) -> RedactArgs:
        return RedactArgs(("email",), rule="r-mask")

    registry.register("pre", "*", mask)
    with pytest.raises(PermissionError):
        await enforce_tool_invocation({"tool_hooks": registry}, "s", args={"a": "b"})
    details = _details(audit_sink, "tool.blocked")
    assert details["hook_rules"] == ["r-mask"]
    assert "redacted_kinds" not in details


# --- the grant record is a system event ----------------------------------------


async def test_grant_audit_is_attributed_to_the_system(audit_sink: _Sink) -> None:
    from baselith.core.context import (
        reset_tenant_context,
        reset_user_context,
        set_tenant_context,
        set_user_context,
    )

    registry = ToolHookRegistry(args_grant=lambda owner: True)

    async def observe(event: ToolHookEvent) -> None:
        return None

    registry.register("pre", "*", observe, wants_args=True, owner="guard")
    user = set_user_context("caller-1")
    tenant = set_tenant_context("tenant-1")
    try:
        await registry.dispatch_pre(ToolHookEvent(tool_name="t"), args={"a": 1})
    finally:
        reset_tenant_context(tenant)
        reset_user_context(user)
    grant = [e for e in audit_sink.events if e.event_type.value == "tool.hook_grant"]
    assert len(grant) == 1
    assert grant[0].user_id == "system"
    assert grant[0].tenant_id is None
    assert grant[0].resource == "guard"
