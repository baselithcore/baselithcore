"""The audit record of one tool call: what it carries and how it is written.

Split from :mod:`baselith.core.orchestration.enforcement`, which decides. This
module only reports: the decision of the chokepoint and, for a call made
through :mod:`baselith.core.orchestration.governed_call`, how the call ended.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Literal

from baselith.core.observability.logging import get_logger
from baselith.core.orchestration.hook_views import args_digest

if TYPE_CHECKING:
    from baselith.core.orchestration.hook_decisions import PreHookOutcome

logger = get_logger(__name__)

__all__ = [
    "MAX_RULE_CHARS",
    "RECORD_KEY",
    "CallOutcome",
    "GateDigest",
    "audited_run_id",
    "context_run_id",
    "emit_tool_audit",
    "emit_tool_audit_detached",
    "obligation_details",
    "optional_str",
]

#: How a call ended, as ``details.outcome`` names it. ``unknown`` is a call whose
#: answer was lost: it may have taken effect.
CallOutcome = Literal["success", "failure", "refused", "unknown"]

#: Longest hook rule id recorded on the audit trail.
MAX_RULE_CHARS = 200

#: Gate-context key carrying the record the chokepoint hands its decision to
#: (:class:`~baselith.core.orchestration.governed_call.ToolCallRecord`).
RECORD_KEY = "_tool_call_record"

_UNSET = object()


class GateDigest:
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
            digest = args_digest(args)  # raises before anything is remembered
            self._args, self._digest = args, digest
        return self._digest


def optional_str(value: Any) -> str | None:
    """``value`` as a non-empty string, or ``None``."""
    if value is None:
        return None
    text = value if isinstance(value, str) else str(value)
    return text or None


def context_run_id(context: Mapping[str, Any]) -> str | None:
    """The context's ``run_id``, else the checkpoint's."""
    run_id = context.get("run_id")
    if run_id is None:
        run_id = getattr(context.get("checkpoint"), "run_id", None)
    return optional_str(run_id)


def audited_run_id(context: Mapping[str, Any]) -> str | None:
    """The run a record belongs to: the call's own, the request's, the scope's.

    The ambient scope comes last: it is a label a host chose, or one generated
    for a run nobody named, and a durable run's id must never lose to it.
    """
    explicit = context_run_id(context)
    if explicit is not None:
        return explicit
    from baselith.core.orchestration.budget_context import get_request_gate
    from baselith.core.orchestration.hook_identity import current_hook_scope

    request = get_request_gate()
    inherited = request.run_id if request is not None else None
    return inherited or current_hook_scope().run_id


def obligation_details(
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
    rules = {str(rule)[:MAX_RULE_CHARS] for rule in declared if rule is not None}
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


def _details(
    context: Mapping[str, Any],
    args: Any | None,
    *,
    blocked: str | None,
    rule: str | None,
    obligations: Mapping[str, Any] | None,
    digests: GateDigest | None,
    outcome: CallOutcome | None,
    duration_ms: float | None,
    extra: Mapping[str, Any] | None,
) -> dict[str, Any]:
    from baselith.core.auth.principal import current_principal
    from baselith.core.context import get_current_plugin
    from baselith.core.orchestration.run_policy_scope import describe_run_policy

    policy, fingerprint = describe_run_policy()
    details: dict[str, Any] = {
        "run_policy": policy,
        "run_policy_fingerprint": fingerprint,
    }
    if args is not None:
        details["args_digest"] = (digests or GateDigest()).of(args)
    agent_id = context.get("agent_id")
    if agent_id:
        details["agent_id"] = agent_id
    run_id = audited_run_id(context)
    if run_id is None and outcome is not None:
        # A call outside any run: an id of its own, so every record has one.
        run_id = uuid.uuid4().hex
    if run_id is not None:
        details["run_id"] = run_id
    plugin = get_current_plugin()
    if plugin:
        details["plugin"] = plugin
    # Who the call is for and through which client, when the task acts under a
    # principal. The user is also the event's ``user_id`` (set by the audit
    # logger when no request bound one); what the user id alone cannot say is
    # that an agent acted *for* them, and which one.
    principal = current_principal()
    if principal is not None and principal.client_id:
        details["client_id"] = principal.client_id
    if principal is not None and principal.delegated:
        details["delegated"] = True
        if principal.user_id:
            details["on_behalf_of"] = principal.user_id
    if outcome is not None:
        details["outcome"] = outcome
    if duration_ms is not None:
        details["duration_ms"] = round(duration_ms, 3)
    if blocked is not None:
        details["reason"] = blocked
    if rule is not None:
        details["rule"] = rule
    if obligations:
        details.update(obligations)
    if extra:
        details.update(extra)
    return details


def _event(
    context: Mapping[str, Any],
    tool_name: str,
    category: str,
    args: Any | None,
    *,
    blocked: str | None = None,
    rule: str | None = None,
    obligations: Mapping[str, Any] | None = None,
    digests: GateDigest | None = None,
    outcome: CallOutcome | None = None,
    duration_ms: float | None = None,
    extra: Mapping[str, Any] | None = None,
    starting: bool = False,
) -> tuple[Any, dict[str, Any]]:
    """``(event type, keyword arguments)`` of the record."""
    from baselith.core.observability.audit import AuditEventType

    refused = blocked is not None
    event_type = AuditEventType.TOOL_START if starting else AuditEventType.TOOL_INVOKE
    return (
        AuditEventType.TOOL_BLOCKED if refused else event_type,
        {
            "resource": tool_name,
            "action": category,
            "tenant_id": context.get("tenant_id"),
            "details": _details(
                context,
                args,
                blocked=blocked,
                rule=rule,
                obligations=obligations,
                digests=digests,
                outcome=outcome,
                duration_ms=duration_ms,
                extra=extra,
            ),
            # A bare gate passes no outcome: its record says "allowed".
            "success": not refused and outcome in (None, "success"),
        },
    )


async def emit_tool_audit(
    context: Mapping[str, Any],
    tool_name: str,
    category: str,
    args: Any | None,
    **record: Any,
) -> None:
    """Write the record of one call; never breaks the tool path.

    Args:
        context: The gate context the call was decided on.
        tool_name: The tool.
        category: Its autonomy category.
        args: The final arguments; hashed, never stored.
        **record: ``blocked`` and ``rule`` of a refusal, the hooks'
            ``obligations``, the shared ``digests``, ``outcome`` and
            ``duration_ms`` once the call ended, ``extra`` details, and
            ``starting`` for the record written before the call.
    """
    try:
        from baselith.core.observability.audit import get_audit_logger

        event_type, fields = _event(context, tool_name, category, args, **record)
        await get_audit_logger().log(event_type, **fields)
    except Exception:  # pragma: no cover - observability must not break tools
        logger.debug("tool_audit_emit_failed", exc_info=True)


def emit_tool_audit_detached(
    context: Mapping[str, Any],
    tool_name: str,
    category: str,
    args: Any | None,
    **record: Any,
) -> None:
    """:func:`emit_tool_audit` without awaiting, for a task being cancelled.

    An ``await`` in a cancelled task may be cancelled again before the sink
    wrote anything, and the interrupted call is the one worth a record.
    """
    try:
        from baselith.core.observability.audit import audit_emit

        event_type, fields = _event(context, tool_name, category, args, **record)
        audit_emit(event_type, **fields)
    except Exception:  # pragma: no cover - observability must not break tools
        logger.debug("tool_audit_emit_failed", exc_info=True)
