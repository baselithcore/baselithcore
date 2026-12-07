"""Tests for the orchestration enforcement chokepoint.

Verifies that ``baselith.core.orchestration.enforcement`` actually enforces the loop
budget, agent contract, and autonomy approval primitives that
``ExecutionMixin`` places on the context — and that it is a strict no-op when a
primitive is absent (backward compatibility).
"""

from __future__ import annotations

import pytest

from baselith.core.orchestration.autonomy import (
    ApprovalRequiredError,
    AutonomyLevel,
    AutonomyPolicy,
)
from baselith.core.orchestration.contract import (
    AgentContract,
    Capabilities,
    ContractValidator,
    ContractViolationError,
)
from baselith.core.orchestration.enforcement import (
    enforce_iteration,
    enforce_tool_invocation,
)
from baselith.core.orchestration.limits import (
    BudgetExceededError,
    LoopBudget,
    LoopLimits,
)


def _contract(allowed=None, forbidden=None) -> ContractValidator:
    contract = AgentContract(
        name="t",
        version="1.0",
        identity="tester",
        capabilities=Capabilities(
            allowed_tools=allowed or [],
            must_not=forbidden or [],
        ),
    )
    return ContractValidator(contract)


# --- enforce_iteration -----------------------------------------------------


def test_enforce_iteration_noop_without_context() -> None:
    enforce_iteration(None)
    enforce_iteration({})  # no loop_budget key


def test_enforce_iteration_ticks_budget() -> None:
    budget = LoopBudget(limits=LoopLimits(max_iterations=2))
    ctx = {"loop_budget": budget}
    enforce_iteration(ctx)
    assert budget.iterations == 1


def test_enforce_iteration_raises_at_cap() -> None:
    budget = LoopBudget(limits=LoopLimits(max_iterations=1))
    ctx = {"loop_budget": budget}
    enforce_iteration(ctx)  # 1 ok
    with pytest.raises(BudgetExceededError):
        enforce_iteration(ctx)  # 2 > cap


# --- enforce_tool_invocation -----------------------------------------------


async def test_tool_invocation_noop_without_primitives() -> None:
    await enforce_tool_invocation(None, "any")
    await enforce_tool_invocation({}, "any", "destructive")


async def test_tool_invocation_records_budget() -> None:
    budget = LoopBudget(limits=LoopLimits(max_tool_calls=1))
    ctx = {"loop_budget": budget}
    await enforce_tool_invocation(ctx, "search")
    assert budget.tool_calls == 1
    with pytest.raises(BudgetExceededError):
        await enforce_tool_invocation(ctx, "search")


async def test_tool_invocation_charges_cost() -> None:
    budget = LoopBudget(limits=LoopLimits(budget_usd=0.10))
    ctx = {"loop_budget": budget}
    with pytest.raises(BudgetExceededError):
        await enforce_tool_invocation(ctx, "expensive", cost_usd=0.5)


async def test_tool_invocation_contract_blocks_forbidden() -> None:
    ctx = {"contract_validator": _contract(forbidden=["delete_db"])}
    with pytest.raises(ContractViolationError):
        await enforce_tool_invocation(ctx, "delete_db")


async def test_tool_invocation_contract_allows_listed() -> None:
    ctx = {"contract_validator": _contract(allowed=["search"])}
    await enforce_tool_invocation(ctx, "search")
    with pytest.raises(ContractViolationError):
        await enforce_tool_invocation(ctx, "other")


async def test_tool_invocation_autonomy_fails_closed() -> None:
    # SUPERVISED requires approval for mutating tools; no human channel present.
    ctx = {"autonomy_policy": AutonomyPolicy(level=AutonomyLevel.SUPERVISED)}
    with pytest.raises(ApprovalRequiredError):
        await enforce_tool_invocation(ctx, "write", "mutating")


async def test_tool_invocation_read_only_passes_supervised() -> None:
    ctx = {"autonomy_policy": AutonomyPolicy(level=AutonomyLevel.SUPERVISED)}
    await enforce_tool_invocation(ctx, "read", "read_only")


async def test_tool_invocation_order_contract_before_budget() -> None:
    # A forbidden tool must be rejected by the contract *before* it consumes
    # any budget (fail-closed ordering).
    budget = LoopBudget()
    ctx = {
        "contract_validator": _contract(forbidden=["delete_db"]),
        "loop_budget": budget,
    }
    with pytest.raises(ContractViolationError):
        await enforce_tool_invocation(ctx, "delete_db")
    assert budget.tool_calls == 0


# --- invocation policies: audit / hooks / rate limit -------------------------


class _RecordingSink:
    def __init__(self) -> None:
        self.events: list = []

    async def write(self, event) -> None:
        self.events.append(event)


@pytest.fixture
def audit_sink(monkeypatch):
    from baselith.core.observability import audit as audit_module

    sink = _RecordingSink()
    logger = audit_module.AuditLogger(sinks=[sink])
    monkeypatch.setattr(audit_module, "get_audit_logger", lambda: logger)
    return sink


async def test_tool_invocation_emits_audit_event(audit_sink) -> None:
    await enforce_tool_invocation(
        {"tenant_id": "t1", "agent_id": "atlas"},
        "search",
        "read_only",
        args={"q": "x"},
    )
    from baselith.core.observability.audit import AuditEventType

    invoke = [
        e for e in audit_sink.events if e.event_type == AuditEventType.TOOL_INVOKE
    ]
    assert len(invoke) == 1
    event = invoke[0]
    assert event.resource == "search"
    assert event.action == "read_only"
    assert event.tenant_id == "t1"
    assert event.details["agent_id"] == "atlas"
    assert len(event.details["args_digest"]) == 64  # sha256 hex


async def test_blocked_tool_emits_blocked_audit(audit_sink) -> None:
    ctx = {"contract_validator": _contract(forbidden=["delete_db"])}
    with pytest.raises(ContractViolationError):
        await enforce_tool_invocation(ctx, "delete_db")
    from baselith.core.observability.audit import AuditEventType

    blocked = [
        e for e in audit_sink.events if e.event_type == AuditEventType.TOOL_BLOCKED
    ]
    assert len(blocked) == 1
    assert blocked[0].success is False
    assert blocked[0].resource == "delete_db"


async def test_pre_hook_dispatched_and_can_block(audit_sink) -> None:
    from baselith.core.orchestration.hooks import ToolHookRegistry

    registry = ToolHookRegistry()
    seen = []

    async def observer(event) -> None:
        seen.append(event.tool_name)

    async def deny(event) -> None:
        raise PermissionError("policy says no")

    registry.register("pre", "*", observer)
    await enforce_tool_invocation({"tool_hooks": registry}, "search")
    assert seen == ["search"]

    registry.register("pre", "rm_*", deny)
    with pytest.raises(PermissionError):
        await enforce_tool_invocation({"tool_hooks": registry}, "rm_rf")


async def test_rate_limiter_enforced_from_context(audit_sink) -> None:
    from baselith.core.orchestration.rate_limit import (
        ToolRateLimiter,
        ToolRateLimitExceededError,
    )

    limiter = ToolRateLimiter(max_calls=1, window_seconds=60)
    ctx = {"tool_rate_limiter": limiter, "tenant_id": "t1"}
    await enforce_tool_invocation(ctx, "send_email", "external_side_effect")
    with pytest.raises(ToolRateLimitExceededError):
        await enforce_tool_invocation(ctx, "send_email", "external_side_effect")


# --- pre-hook decisions at the chokepoint -----------------------------------

from baselith.core.orchestration.autonomy import ApprovalPendingError  # noqa: E402
from baselith.core.orchestration.hook_views import args_digest  # noqa: E402
from baselith.core.orchestration.hooks import (  # noqa: E402
    RedactArgs,
    RequireApproval,
    ToolHookDenied,
    ToolHookEvent,
    ToolHookRegistry,
)


class _Human:
    def __init__(self, answer: bool = True) -> None:
        self.answer = answer
        self.requests: list[tuple[str, dict]] = []

    async def request_approval(self, description, timeout=None, context=None):
        self.requests.append((description, dict(context or {})))
        return self.answer


class _Checkpoint:
    run_id = "run-42"

    def __init__(self) -> None:
        self.awaited: list[tuple] = []

    def approval_decision(self, tool_name, category, *bound):
        return None

    async def await_approval(self, tool_name, category, *bound, preview=None):
        self.awaited.append((tool_name, category, bound, preview))


def _hooks(*decisions) -> ToolHookRegistry:
    registry = ToolHookRegistry()
    for decision in decisions:

        async def hook(event, _d=decision):
            if isinstance(_d, BaseException):
                raise _d
            return _d

        registry.register("pre", "*", hook)
    return registry


_FULL = AutonomyPolicy(level=AutonomyLevel.FULLY_AUTONOMOUS)


async def test_require_approval_forces_one_request(audit_sink) -> None:
    human = _Human()
    ctx = {
        "tool_hooks": _hooks(
            RequireApproval("wire", rule="r1"), RequireApproval("pii")
        ),
        "autonomy_policy": _FULL,  # the matrix alone would not ask
        "human_intervention": human,
    }
    assert await enforce_tool_invocation(ctx, "pay", "mutating", args={"a": 1}) is None
    assert len(human.requests) == 1
    description, context = human.requests[0]
    assert "[hook r1] wire; [hook] pii" in description
    assert context["reason"] == "[hook r1] wire; [hook] pii"


async def test_require_approval_is_refused_without_a_channel(audit_sink) -> None:
    ctx = {"tool_hooks": _hooks(RequireApproval("check"))}  # no policy either
    with pytest.raises(ApprovalRequiredError):
        await enforce_tool_invocation(ctx, "pay", "read_only", args={"a": 1})


async def test_require_approval_pauses_durably_with_a_checkpoint(audit_sink) -> None:
    checkpoint = _Checkpoint()
    ctx = {"tool_hooks": _hooks(RequireApproval("check")), "checkpoint": checkpoint}
    with pytest.raises(ApprovalPendingError):
        await enforce_tool_invocation(ctx, "pay", "read_only", args={"a": 1})
    (tool, category, bound, preview) = checkpoint.awaited[0]
    assert (tool, category) == ("pay", "read_only")
    assert bound == (args_digest({"a": 1}),)
    assert preview.startswith("[hook] check | ")


async def test_hook_deny_happens_before_any_approval_request(audit_sink) -> None:
    human = _Human()
    ctx = {
        "tool_hooks": _hooks(ToolHookDenied("blocked by policy", rule="deny-1")),
        "autonomy_policy": AutonomyPolicy(level=AutonomyLevel.SUPERVISED),
        "human_intervention": human,
    }
    with pytest.raises(ToolHookDenied):
        await enforce_tool_invocation(ctx, "wipe", "destructive", args={})
    assert human.requests == []
    from baselith.core.observability.audit import AuditEventType

    blocked = [
        e for e in audit_sink.events if e.event_type == AuditEventType.TOOL_BLOCKED
    ]
    assert blocked[0].details["reason"] == "blocked by policy"
    assert blocked[0].details["rule"] == "deny-1"


async def test_redaction_without_accepts_rewrite_denies(audit_sink) -> None:
    ctx = {"tool_hooks": _hooks(RedactArgs(("email",), rule="mask-1"))}
    with pytest.raises(ToolHookDenied) as caught:
        await enforce_tool_invocation(ctx, "send", args={"to": "a@example.com"})
    assert caught.value.rule == "mask-1"


async def test_redaction_without_arguments_denies(audit_sink) -> None:
    ctx = {"tool_hooks": _hooks(RedactArgs(("email",)))}
    with pytest.raises(ToolHookDenied):
        await enforce_tool_invocation(ctx, "send", accepts_rewrite=True)


async def test_redaction_unknown_kind_denies(audit_sink) -> None:
    ctx = {"tool_hooks": _hooks(RedactArgs(("shoe_size",)))}
    with pytest.raises(ToolHookDenied):
        await enforce_tool_invocation(
            ctx, "send", args={"to": "x"}, accepts_rewrite=True
        )


async def test_redaction_returns_masked_args_and_reviewer_sees_them(
    audit_sink,
) -> None:
    checkpoint = _Checkpoint()
    original = {"to": "jane@example.com", "body": "hi"}
    ctx = {
        "tool_hooks": _hooks(
            RedactArgs(("email",), paths=("to",)), RequireApproval("pii out")
        ),
        "checkpoint": checkpoint,
    }
    with pytest.raises(ApprovalPendingError):
        await enforce_tool_invocation(
            ctx, "send", "external_side_effect", args=original, accepts_rewrite=True
        )
    masked = {"to": "[EMAIL_REDACTED]", "body": "hi"}
    (_, _, bound, preview) = checkpoint.awaited[0]
    assert bound == (args_digest(masked),)
    assert "jane" not in preview and "[EMAIL_REDACTED]" in preview
    assert original == {"to": "jane@example.com", "body": "hi"}

    ctx = {"tool_hooks": _hooks(RedactArgs(("email",), paths=("to",)))}
    rewritten = await enforce_tool_invocation(
        ctx, "send", args=original, accepts_rewrite=True
    )
    assert rewritten == masked
    assert original["to"] == "jane@example.com"
    from baselith.core.observability.audit import AuditEventType

    invoked = [
        e for e in audit_sink.events if e.event_type == AuditEventType.TOOL_INVOKE
    ]
    assert invoked[-1].details["args_digest"] == args_digest(masked)


async def test_redaction_that_matches_nothing_returns_none(audit_sink) -> None:
    ctx = {"tool_hooks": _hooks(RedactArgs(("email",)))}
    result = await enforce_tool_invocation(
        ctx, "send", args={"to": "nobody"}, accepts_rewrite=True
    )
    assert result is None


async def test_pre_event_carries_agent_and_run_ids(audit_sink) -> None:
    registry = ToolHookRegistry()
    seen: list[ToolHookEvent] = []

    async def observe(event):
        seen.append(event)

    registry.register("pre", "*", observe)
    await enforce_tool_invocation(
        {"tool_hooks": registry, "agent_id": "atlas", "run_id": "r1"}, "search"
    )
    await enforce_tool_invocation(
        {"tool_hooks": registry, "checkpoint": _Checkpoint()}, "search"
    )
    assert (seen[0].agent_id, seen[0].run_id) == ("atlas", "r1")
    assert seen[1].run_id == "run-42"


async def test_legacy_duck_typed_registry_still_works(audit_sink) -> None:
    seen: list[str] = []

    class _Legacy:
        async def dispatch_pre(self, event):
            seen.append(event.tool_name)

    await enforce_tool_invocation({"tool_hooks": _Legacy()}, "search", args={"q": 1})
    assert seen == ["search"]


async def test_registry_returning_garbage_blocks(audit_sink) -> None:
    class _Odd:
        async def dispatch_pre(self, event, *, args=None):
            return "yes"

    with pytest.raises(ToolHookDenied):
        await enforce_tool_invocation({"tool_hooks": _Odd()}, "search")
