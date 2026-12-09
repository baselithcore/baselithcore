"""Runtime enforcement chokepoint for the orchestration loop.

Bridges the safety primitives that :class:`~baselith.core.orchestration.mixins.execution.ExecutionMixin`
injects onto the orchestration context — :class:`~baselith.core.orchestration.limits.LoopBudget`,
:class:`~baselith.core.orchestration.contract.ContractValidator` and
:class:`~baselith.core.orchestration.autonomy.AutonomyPolicy` — to the points where
handlers actually iterate and invoke tools.

Historically these primitives were constructed and placed on the context but
never consulted on the hot path, so their caps/gates were advisory only. These
helpers give handlers (and the parallel tool executor) a single, uniform place
to enforce them.

Each helper is a **no-op when its primitive is absent** from the context, so
handlers may call them unconditionally without breaking legacy or
non-orchestrated code paths (backward compatible by construction).
"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Mapping
from functools import partial
from typing import Any

from baselith.core.auth.principal import current_principal
from baselith.core.observability.logging import get_logger
from baselith.core.orchestration.autonomy import AutonomyPolicy, enforce_approval
from baselith.core.orchestration.checkpoint_approval_match import args_preview
from baselith.core.orchestration.hook_decisions import (
    PreHookOutcome,
    ToolHookDenied,
)
from baselith.core.orchestration.hook_views import args_digest, redaction_result

logger = get_logger(__name__)

__all__ = ["enforce_iteration", "enforce_tool_invocation"]

_UNSET = object()


#: Longest approval reason shown to a reviewer (characters, after joining).
_MAX_REASON_CHARS = 1000


def _args_digest(args: Any) -> str:
    """SHA-256 hex over the canonicalized arguments — never the raw values."""
    return args_digest(args)


class _GateDigest:
    """The digest of the arguments a gate is deciding on, computed once.

    The hook event, the approval binding and the audit record all carry the
    SHA-256 of the same arguments, and serialising a large argument three
    times is the cost of the gate. The digest is remembered against the
    arguments *object* it was taken from: the original arguments and the
    redacted copy a hook asked for are two objects and get two digests, so
    each record still names exactly what it describes.
    """

    __slots__ = ("_args", "_digest")

    def __init__(self) -> None:
        self._args: Any = _UNSET
        self._digest: str | None = None

    def of(self, args: Any | None) -> str | None:
        """``args``' digest (``None`` for no arguments); one hash per object."""
        if args is None:
            return None
        if args is not self._args or self._digest is None:
            digest = _args_digest(args)  # raises before anything is remembered
            self._args, self._digest = args, digest
        return self._digest


def _optional_str(value: Any) -> str | None:
    """``value`` as a non-empty string, or ``None``."""
    if value is None:
        return None
    text = value if isinstance(value, str) else str(value)
    return text or None


def _run_id(context: Mapping[str, Any]) -> str | None:
    """The context's ``run_id``, else the checkpoint's."""
    run_id = context.get("run_id")
    if run_id is None:
        run_id = getattr(context.get("checkpoint"), "run_id", None)
    return _optional_str(run_id)


async def _emit_tool_audit(
    context: Mapping[str, Any],
    tool_name: str,
    category: str,
    args: Any | None,
    *,
    blocked: str | None = None,
    rule: str | None = None,
    obligations: Mapping[str, Any] | None = None,
    digests: _GateDigest | None = None,
) -> None:
    """Record the invocation on the audit trail; never breaks the tool path."""
    try:
        from baselith.core.observability.audit import AuditEventType, get_audit_logger

        details: dict[str, Any] = {}
        if args is not None:
            details["args_digest"] = (digests or _GateDigest()).of(args)
        agent_id = context.get("agent_id")
        if agent_id:
            details["agent_id"] = agent_id
        # Who the call is for and through which client, when the task acts under a
        # principal. The user is also the event's ``user_id`` (below, and by the
        # audit logger when no request bound one); what the user id alone cannot
        # say is that an agent acted *for* them, and which one.
        principal = current_principal()
        if principal is not None and principal.client_id:
            details["client_id"] = principal.client_id
        if principal is not None and principal.delegated:
            details["delegated"] = True
            if principal.user_id:
                details["on_behalf_of"] = principal.user_id
        if blocked is not None:
            details["reason"] = blocked
        if rule is not None:
            details["rule"] = rule
        if obligations:
            details.update(obligations)
        await get_audit_logger().log(
            AuditEventType.TOOL_BLOCKED if blocked else AuditEventType.TOOL_INVOKE,
            resource=tool_name,
            action=category,
            tenant_id=context.get("tenant_id"),
            details=details,
            success=blocked is None,
        )
    except Exception:  # pragma: no cover - observability must not break tools
        logger.debug("tool_audit_emit_failed", exc_info=True)


def enforce_iteration(context: Mapping[str, Any] | None) -> None:
    """Advance the per-request loop budget by one iteration.

    Call once per loop step in an agentic handler to enforce the iteration
    cap. No-op when no ``loop_budget`` is present on the context.

    Args:
        context: The orchestration context carrying ``loop_budget``.

    Raises:
        BudgetExceededError: The iteration cap has been reached.
    """
    if not context:
        return
    budget = context.get("loop_budget")
    if budget is not None:
        budget.tick()


def _hooks_for(context: Mapping[str, Any]) -> Any:
    """The context's hook registry, else the process-wide one."""
    hooks = context.get("tool_hooks")
    if hooks is None:
        from baselith.core.orchestration.hooks import get_tool_hook_registry

        hooks = get_tool_hook_registry()
    return hooks


async def _run_pre_hooks(
    context: Mapping[str, Any],
    tool_name: str,
    category: str,
    args: Any | None,
    digests: _GateDigest,
) -> PreHookOutcome:
    """Dispatch the pre-hooks and read their obligations (fail closed)."""
    from baselith.core.orchestration.hook_identity import (
        principal_identity,
        resolve_hook_identity,
    )
    from baselith.core.orchestration.hooks import ToolHookEvent

    hooks = _hooks_for(context)
    agent_id, run_id = resolve_hook_identity(
        _optional_str(context.get("agent_id")), _run_id(context)
    )
    user_id, client_id = principal_identity()
    event = ToolHookEvent(
        tool_name=tool_name,
        category=category,
        phase="pre",
        tenant_id=context.get("tenant_id"),
        args_digest=digests.of(args),
        agent_id=agent_id,
        run_id=run_id,
        user_id=user_id,
        client_id=client_id,
    )
    dispatch = hooks.dispatch_pre
    # A duck-typed registry that predates argument views takes the event only.
    if _accepts_args(dispatch):
        outcome = await dispatch(event, args=args)
    else:
        outcome = await dispatch(event)
    if outcome is None:
        return PreHookOutcome()
    if not isinstance(outcome, PreHookOutcome):
        raise ToolHookDenied(
            f"the hook registry returned an unsupported value "
            f"({type(outcome).__name__}) for tool '{tool_name}'",
            rule="hook.invalid_return",
        )
    return outcome


def _accepts_args(fn: Any) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return "args" in params or any(
        p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
    )


async def _redacted_args(
    outcome: PreHookOutcome, args: Any | None, *, accepts_rewrite: bool
) -> tuple[Any | None, int | None]:
    """Apply the hooks' redactions: ``(final_args, matches)``.

    ``matches`` is the number of substitutions, ``None`` when no redaction
    was asked for (nothing ran).

    Raises:
        ToolHookDenied: A redaction was asked for on a path that cannot apply
            it, on a call without arguments, or for an unknown PII kind.
    """
    if not outcome.redactions:
        return args, None
    rule = outcome.redactions[0].rule
    if not accepts_rewrite:
        raise ToolHookDenied(
            "a pre-hook requires argument redaction and this call path cannot "
            "apply rewritten arguments",
            rule=rule,
        )
    if args is None:
        raise ToolHookDenied(
            "a pre-hook requires argument redaction and the call carries no "
            "arguments to redact",
            rule=rule,
        )
    # The real arguments are masked whole (they are what runs), so their size
    # is the caller's: off the event loop, a multi-megabyte argument costs a
    # worker thread, not every in-flight request.
    result = await asyncio.to_thread(redaction_result, args, outcome.redactions)
    return result.args, result.matches


#: Longest hook rule id recorded on the audit trail.
_MAX_RULE_CHARS = 200


def _obligation_details(
    outcome: PreHookOutcome | None, *, matches: int | None
) -> dict[str, Any]:
    """What the hooks asked for, for the audit record: ids, kinds, counts.

    No reason text and never an argument value: ``hook_rules`` (sorted,
    de-duplicated rule ids of every obligation returned),
    ``approval_required_by_hook`` and, once the redaction pass ran on the
    real arguments (``matches`` is not ``None``), ``redacted_kinds`` and
    ``redaction_matches``.
    """
    if outcome is None or outcome.empty:
        return {}
    details: dict[str, Any] = {}
    declared: list[str | None] = [a.rule for a in outcome.approvals]
    declared.extend(r.rule for r in outcome.redactions)
    rules = {str(rule)[:_MAX_RULE_CHARS] for rule in declared if rule is not None}
    if rules:
        details["hook_rules"] = sorted(rules)
    if outcome.approvals:
        details["approval_required_by_hook"] = True
    if matches is not None and outcome.redactions:
        details["redacted_kinds"] = sorted(
            {kind for r in outcome.redactions for kind in r.kinds}
        )
        details["redaction_matches"] = matches
    return details


def _approval_reason(outcome: PreHookOutcome) -> str:
    """The hooks' reasons for the reviewer: origin-prefixed, masked, one line.

    Each reason is shown as ``[hook <rule>] <reason>``, so a reviewer can tell
    hook-authored text from the runtime's own, and can neither be fooled by a
    reason that fakes a second line nor lose the arguments behind a long one
    (:func:`~baselith.core.orchestration.autonomy.enforce_approval` caps it).
    """
    from baselith.core.orchestration.hook_redaction import mask_view_text, single_line

    parts = []
    for approval in outcome.approvals:
        origin = single_line(str(approval.rule or ""), _MAX_RULE_CHARS)
        prefix = f"[hook {origin}]" if origin else "[hook]"
        text = single_line(mask_view_text(approval.reason or ""), _MAX_REASON_CHARS)
        parts.append(f"{prefix} {text}".strip())
    joined = "; ".join(parts) or "[hook] a tool hook requires human approval"
    return single_line(joined, _MAX_REASON_CHARS)


async def enforce_tool_invocation(
    context: Mapping[str, Any] | None,
    tool_name: str,
    category: str = "read_only",
    *,
    cost_usd: float | None = None,
    args: Any | None = None,
    accepts_rewrite: bool = False,
) -> Any | None:
    """Gate a single tool invocation through every configured control.

    Fail-closed order:

    1. **Contract** — ``contract_validator.check_tool_call`` rejects tools that
       violate the agent's ``allowed_tools`` / ``must_not`` capabilities, and
       ``baselith.core.plugins.access.check_tool_permitted`` rejects one outside the
       bound plugin's declared ``permissions.tools``.
    2. **Pre-hooks** — a raising hook blocks the call; the obligations hooks
       return (:class:`~baselith.core.orchestration.hook_decisions.RequireApproval`,
       :class:`~baselith.core.orchestration.hook_decisions.RedactArgs`) are
       collected. Policy decides before a person is asked.
    3. **Redaction** — requested PII kinds are masked in a copy of the
       arguments; the reviewer, the budget and the audit see the final ones.
    4. **Autonomy** — ``enforce_approval`` requires human approval for tools
       whose ``category`` needs it at the active autonomy level, or whenever a
       hook required it (one request either way), and fails closed when no
       approval channel is available.
    5. **Budget** — ``loop_budget.record_tool_call`` (and optional
       ``loop_budget.charge``) enforce the tool-call count and USD caps.
    6. **Rate limit**, then the **audit** record.

    Each control is skipped only when its primitive is not on the context.

    Args:
        context: The orchestration context carrying the safety primitives
            (``agent_id`` and ``run_id`` are read onto the hook event when
            present; the run id falls back to the checkpoint's).
        tool_name: Name of the tool being invoked (for the contract check and
            audit/error context).
        category: Autonomy category — one of ``read_only`` / ``mutating`` /
            ``destructive`` / ``external_side_effect``. Defaults to the most
            permissive; side-effecting tools MUST pass their real category to
            be gated.
        cost_usd: Optional estimated cost of this call, charged against the
            budget's USD cap.
        args: The call's arguments; hashed (never stored raw) for the audit
            record and the approval binding, and the source of a granted
            hook's view.
        accepts_rewrite: The caller executes with the arguments this returns.
            Without it a hook-requested redaction denies the call.

    Returns:
        The arguments to execute with when a redaction changed them, else
        ``None`` (run with the original arguments).

    Raises:
        ContractViolationError: Tool not permitted by the agent contract.
        ToolNotPermittedError: Tool outside the bound plugin's declared
            ``permissions.tools`` set (only under
            ``BASELITH_PLUGIN_PERMISSIONS=enforce``).
        ToolHookDenied: A pre-hook refused the call, returned an unreadable
            value, or asked for a redaction that cannot be applied.
        ApprovalRequiredError: Approval required but unavailable or denied.
        BudgetExceededError: Tool-call or cost cap exceeded.
        ValueError: Unknown autonomy category.
    """
    if not context:
        return None
    final_args = args
    digests = _GateDigest()
    changed = False
    outcome: PreHookOutcome | None = None
    matches: int | None = None
    try:
        validator = context.get("contract_validator")
        if validator is not None:
            validator.check_tool_call(tool_name)
        # Declared plugin capability, when a plugin is bound to this call. Sits
        # next to the contract check because both answer "may this tool run at
        # all?", before the approval and budget questions of *whether it
        # should*. Imported lazily: orchestration must stay usable without the
        # plugin machinery loaded.
        from baselith.core.plugins.access import check_tool_permitted

        check_tool_permitted(tool_name)
        # Pre-hooks before the approval gate: a policy must decide before a
        # person is asked, and the reviewer must approve the arguments that
        # will actually run (the redacted ones).
        outcome = await _run_pre_hooks(context, tool_name, category, args, digests)
        final_args, matches = await _redacted_args(
            outcome, args, accepts_rewrite=accepts_rewrite
        )
        changed = bool(matches)
        digest = digests.of(final_args)
        policy = context.get("autonomy_policy")
        if outcome.approvals:
            # One request, whatever the matrix says. Without a policy on the
            # context the default one only names the level for the reviewer;
            # the request still fails closed without a channel.
            await enforce_approval(
                policy if policy is not None else AutonomyPolicy(),
                category,
                tool_name,
                context.get("human_intervention"),
                checkpoint=context.get("checkpoint"),
                args_digest=digest,
                args_preview=partial(args_preview, final_args),
                force=True,
                reason=_approval_reason(outcome),
            )
        elif policy is not None:
            # The checkpoint manager (when configured) makes the gate durable:
            # recorded decisions are consumed on resume, and a missing channel
            # pauses the run awaiting_approval instead of failing terminally.
            await enforce_approval(
                policy,
                category,
                tool_name,
                context.get("human_intervention"),
                checkpoint=context.get("checkpoint"),
                # Binds a durable approval to this call's arguments, so approving
                # one invocation never authorises another of the same tool.
                args_digest=digest,
                # What the reviewer reads: a hash alone approves unseen input.
                # Built only if the matrix asks for a person: a call that needs
                # no approval pays nothing for text nobody will read.
                args_preview=partial(args_preview, final_args),
            )
        budget = context.get("loop_budget")
        if budget is not None:
            budget.record_tool_call()
            if cost_usd is not None:
                budget.charge(cost_usd)
        # Burst limit for side-effecting categories: per-request budgets cap
        # totals, this caps rate. Context override first, else the
        # config-resolved default (None while disabled).
        limiter = context.get("tool_rate_limiter", _UNSET)
        if limiter is _UNSET:
            from baselith.core.orchestration.rate_limit import (
                get_default_tool_rate_limiter,
            )

            limiter = get_default_tool_rate_limiter()
        if limiter is not None:
            limiter.check(tool_name, category, tenant_id=context.get("tenant_id"))
    except Exception as exc:
        denied = exc if isinstance(exc, ToolHookDenied) else None
        await _emit_tool_audit(
            context,
            tool_name,
            category,
            final_args,
            blocked=denied.reason if denied is not None else str(exc),
            rule=denied.rule if denied is not None else None,
            obligations=_obligation_details(outcome, matches=matches),
            digests=digests,
        )
        raise
    await _emit_tool_audit(
        context,
        tool_name,
        category,
        final_args,
        obligations=_obligation_details(outcome, matches=matches),
        digests=digests,
    )
    return final_args if changed else None
