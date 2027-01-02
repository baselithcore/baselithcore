"""Operator-side approval decisions for runs paused ``awaiting_approval``.

The durable human-in-the-loop flow has two halves. The agent side lives in
:mod:`baselith.core.orchestration.checkpoint` (``CheckpointManager.await_approval`` /
``approval_decision``); this is the operator side: recording *who* decided,
*how they were authenticated*, and leaving an audit trail behind.

An approval is the moment a human takes responsibility for a side effect the
policy refused to let the agent take alone. A decision attributed to a free
string ("gio"), with no record of how that identity was established and no
audit event, cannot answer the only questions that matter afterwards — who
approved it, and were they really who they claimed. Hence
:class:`ApprovalPrincipal` and the ``approval.decision`` audit event.

Split from ``checkpoint.py`` for the module size cap;
:func:`record_approval_decision` is re-exported there, which remains the
public import path. :func:`list_pending_approvals` is the read half: the runs
a reviewer still has to decide, for any surface that lists them.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

from baselith.core.observability.logging import get_logger

if TYPE_CHECKING:
    from baselith.core.orchestration.checkpoint import CheckpointStore

logger = get_logger(__name__)

__all__ = [
    "DECISION_ALREADY_DECIDED",
    "DECISION_MISMATCH",
    "DECISION_NO_PENDING",
    "MAX_PENDING_APPROVALS",
    "PROGRAMMATIC",
    "ApprovalPrincipal",
    "PendingApproval",
    "list_pending_approvals",
    "record_approval_decision",
]

#: Auth method recorded when a programmatic caller supplied only a name (a
#: workflow engine, a test, a CLI running as the operator). It is not a claim
#: that the reviewer was unauthenticated — only that *this* call carried no
#: attestation of how they were, which is exactly what an auditor needs to
#: distinguish from a verified identity. An HTTP surface must never use it:
#: there, the identity comes from the authenticated request.
PROGRAMMATIC = "programmatic"

#: Why :func:`record_approval_decision` recorded nothing, as appended to its
#: ``reason_out``: the run is unknown or has no pending request...
DECISION_NO_PENDING: Final = "no_pending"
#: ...the pending request is not the one the caller bound the decision to...
DECISION_MISMATCH: Final = "mismatch"
#: ...or it is already decided and the caller refused to overwrite it.
DECISION_ALREADY_DECIDED: Final = "already_decided"
#: Compare-and-set attempts of a bound decision before a conflict propagates.
_DECISION_ATTEMPTS: Final = 3


@dataclass(frozen=True)
class ApprovalPrincipal:
    """Who approved (or denied) a paused run, and how they authenticated.

    Attributes:
        id: Stable identifier of the reviewer (user id, service account,
            operator handle). Never blank.
        auth_method: How that identity was established — e.g. ``oidc``,
            ``mtls``, ``api_key``, ``http_basic_admin``. ``programmatic`` when
            an in-process caller supplied a bare name with no attestation.
    """

    id: str
    auth_method: str = PROGRAMMATIC

    def __post_init__(self) -> None:
        if not self.id or not self.id.strip():
            raise ValueError("ApprovalPrincipal.id must be a non-empty identifier")
        if not self.auth_method or not self.auth_method.strip():
            raise ValueError("ApprovalPrincipal.auth_method must be non-empty")

    def to_dict(self) -> dict[str, str]:
        """Serialize to the shape persisted on the checkpoint."""
        return {"id": self.id, "auth_method": self.auth_method}

    @classmethod
    def from_value(cls, value: ApprovalPrincipal | str | None) -> ApprovalPrincipal:
        """Coerce an ``approver`` argument into a principal.

        A principal passes through. A bare string becomes a ``programmatic``
        principal, so in-process callers (a workflow engine, a CLI running as
        the operator) keep working and the audit trail says plainly how much
        the identity was worth.

        ``None`` **raises**. An approval is the moment a human takes
        responsibility for something the policy refused to let the agent do
        alone; recording one against nobody is worse than not recording it,
        because it looks like an answer to "who approved this?" while being
        the absence of one.

        Args:
            value: A principal, a bare reviewer name, or ``None``.

        Returns:
            The resolved :class:`ApprovalPrincipal`.

        Raises:
            ValueError: ``value`` names no reviewer at all.
        """
        if isinstance(value, cls):
            return value
        if isinstance(value, str) and value.strip():
            return cls(id=value.strip(), auth_method=PROGRAMMATIC)
        raise ValueError(
            "an approval decision requires an approver: pass an "
            "ApprovalPrincipal built from the authenticated identity, or a "
            "reviewer id for a programmatic caller"
        )


async def _emit_decision_audit(
    run_id: str,
    tenant_id: str | None,
    approved: bool,
    principal: ApprovalPrincipal,
    pending: dict[str, Any],
    reason: str | None,
    label: str | None,
) -> None:
    """Record the decision on the audit trail; never fails the decision."""
    try:
        from baselith.core.observability.audit import AuditEventType, get_audit_logger

        details: dict[str, Any] = {
            "approver_id": principal.id,
            "run_id": run_id,
            "auth_method": principal.auth_method,
            "approved": approved,
            "tool_name": pending.get("tool_name"),
            "category": pending.get("category"),
        }
        if pending.get("args_digest"):
            # Which call was approved, not just which tool: the digest of the
            # arguments the request was bound to (never the arguments).
            details["args_digest"] = pending["args_digest"]
        if reason:
            details["reason"] = reason
        if label:
            # A display name the requester chose. Recorded next to — never
            # instead of — the authenticated id, so it can never be mistaken
            # for the identity.
            details["approver_label"] = label
        await get_audit_logger().log(
            AuditEventType.APPROVAL_DECISION,
            user_id=principal.id,
            resource=run_id,
            action="approve" if approved else "deny",
            tenant_id=tenant_id,
            details=details,
            success=True,
        )
    except Exception:  # pragma: no cover - observability must not lose a decision
        logger.warning("approval_decision_audit_failed run=%s", run_id, exc_info=True)


def _refusal(
    pending: Any,
    *,
    expected_tool: str | None,
    expected_digest: str | None,
    allow_overwrite: bool,
) -> str | None:
    """Why a decision may not be written on ``pending``, or None when it may."""
    if not isinstance(pending, dict) or not pending:
        return DECISION_NO_PENDING
    if expected_tool is not None and pending.get("tool_name") != expected_tool:
        return DECISION_MISMATCH
    # A request bound by name only carries no digest: it matches no digest.
    if expected_digest is not None and pending.get("args_digest") != expected_digest:
        return DECISION_MISMATCH
    if not allow_overwrite and pending.get("decision") is not None:
        return DECISION_ALREADY_DECIDED
    return None


async def record_approval_decision(
    store: CheckpointStore,
    run_id: str,
    approved: bool,
    *,
    approver: ApprovalPrincipal | str | None = None,
    reason: str | None = None,
    approver_label: str | None = None,
    expected_tool: str | None = None,
    expected_digest: str | None = None,
    allow_overwrite: bool = True,
    reason_out: list[str] | None = None,
) -> bool:
    """Record a reviewer's decision on a run paused ``awaiting_approval``.

    The operator-facing half of the durable human-in-the-loop flow: persist
    the decision, then re-run ``process(run_id=..., resume=True)`` — the
    approval gate consumes the decision and the run continues (approved) or
    aborts with a denial (denied).

    Args:
        store: The shared checkpoint store.
        run_id: The paused run.
        approved: The reviewer's verdict.
        approver: The deciding principal. An HTTP surface must build an
            :class:`ApprovalPrincipal` from the *authenticated* identity, so
            the audit trail records how the reviewer was authenticated; a bare
            string is accepted for in-process callers and recorded as
            ``programmatic``.
        reason: Optional free-text justification, recorded and audited.
        approver_label: Optional display name the requester supplied. Recorded
            beside the principal, never as it — a client-chosen string is not
            an identity.
        expected_tool: Bind the decision to the request the reviewer saw:
            nothing is recorded unless the pending request is for this tool.
        expected_digest: Likewise for the request's ``args_digest``. A request
            bound by name only (no digest) never matches a digest.
        allow_overwrite: ``False`` refuses a slot that already holds a
            decision (a double click, a second reviewer), instead of
            replacing it.
        reason_out: When given, a list that receives one of
            :data:`DECISION_NO_PENDING`, :data:`DECISION_MISMATCH` or
            :data:`DECISION_ALREADY_DECIDED` when nothing was recorded (it is
            left untouched on success): the way to tell the cases apart
            without a second, racy read.

    The defaults keep the historical behaviour (any pending request, an
    existing decision replaced). With a binding or ``allow_overwrite=False``
    the check and the write are one compare-and-set: ``store.save`` refuses a
    write whose ``version`` is no longer the stored one (every shipped store:
    in-memory, SQLite, Postgres's ``UPDATE ... WHERE version = %s``), and a
    refused write is re-read and re-checked, so of two concurrent decisions on
    the same request exactly one is recorded.

    Returns:
        True when the decision was recorded; False when the run is unknown,
        has no pending approval, the pending request does not match the
        binding, or a decision exists and ``allow_overwrite`` is False.

    Raises:
        ValueError: ``approver`` names no reviewer (see
            :meth:`ApprovalPrincipal.from_value`).
        CheckpointConflictError: The store kept moving under the write (only
            after repeated attempts of a bound decision; at once, as before,
            for an unbound one).
    """
    from baselith.core.orchestration.checkpoint_errors import CheckpointConflictError

    # Resolve the principal BEFORE touching the store: an unattributable
    # decision must fail loudly, not half-write.
    principal = ApprovalPrincipal.from_value(approver)
    bound = (
        expected_tool is not None or expected_digest is not None or not allow_overwrite
    )
    for attempt in range(_DECISION_ATTEMPTS if bound else 1):
        checkpoint = await store.load(run_id)
        refusal = _refusal(
            checkpoint.pending_approval if checkpoint is not None else None,
            expected_tool=expected_tool,
            expected_digest=expected_digest,
            allow_overwrite=allow_overwrite,
        )
        if refusal is not None or checkpoint is None:
            if reason_out is not None:
                reason_out.append(refusal or DECISION_NO_PENDING)
            return False
        try:
            await _write_decision(
                store, checkpoint, approved, principal, reason, approver_label
            )
        except CheckpointConflictError:
            if not bound or attempt + 1 >= _DECISION_ATTEMPTS:
                raise
            continue
        return True
    return False  # pragma: no cover - the loop returns or raises


async def _write_decision(
    store: CheckpointStore,
    checkpoint: Any,
    approved: bool,
    principal: ApprovalPrincipal,
    reason: str | None,
    approver_label: str | None,
) -> None:
    """Persist the decision on ``checkpoint`` (CAS on its version), then audit."""
    run_id = checkpoint.run_id
    checkpoint.pending_approval["decision"] = {
        "approved": approved,
        # ``approver`` stays the plain id: the persisted shape predates the
        # principal and is read by the approvals API and stored checkpoints.
        "approver": principal.id,
        "approver_auth_method": principal.auth_method,
        "approver_label": approver_label,
        "reason": reason,
        "at": time.time(),
    }
    await store.save(checkpoint)
    await _emit_decision_audit(
        run_id,
        checkpoint.tenant_id,
        approved,
        principal,
        checkpoint.pending_approval,
        reason,
        approver_label,
    )


#: Most pending approvals one :func:`list_pending_approvals` call returns, and
#: the window of most recent paused runs it reads them from.
MAX_PENDING_APPROVALS: Final = 500
#: Checkpoints loaded concurrently while filling a listing.
_LOAD_BATCH: Final = 50


@dataclass(frozen=True)
class PendingApproval:
    """One durable approval request nobody has decided yet.

    Deliberately carries no ``query``: that is the person's prompt, which a
    reviewer of a tool call does not need and a listing must not spread. The
    reviewer reads the call (tool, category, redacted ``args_preview``) and,
    when they need more, the run itself through the run explorer.

    Attributes:
        run_id: The paused run (what a decision is recorded against).
        tenant_id: The run's tenant.
        tool_name: The tool waiting for the decision.
        category: Its autonomy category.
        scope: The gate's scope within the run (``""`` at the top level).
        requested_at: When the request was made, as the store recorded it
            (a Unix timestamp; the checkpoint's ``updated_at`` for a request
            that predates the field).
        args_digest: SHA-256 of the canonical arguments the request is bound
            to, or None for a request bound by name only.
        args_preview: The redacted, bounded argument preview, if recorded.
        intent: The run's routed intent, if any.
    """

    run_id: str
    tenant_id: str | None
    tool_name: str
    category: str
    scope: str
    requested_at: float | str
    args_digest: str | None
    args_preview: str | None
    intent: str | None


def _optional_text(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _pending_from(run_id: str, checkpoint: Any) -> PendingApproval | None:
    """The undecided request on ``checkpoint``, or None (skipped)."""
    from baselith.core.orchestration.checkpoint import STATUS_AWAITING_APPROVAL

    if checkpoint is None or checkpoint.status != STATUS_AWAITING_APPROVAL:
        return None
    pending = checkpoint.pending_approval
    if not isinstance(pending, dict) or pending.get("decision") is not None:
        return None
    tool_name, category = pending.get("tool_name"), pending.get("category")
    if not isinstance(tool_name, str) or not tool_name:
        return None
    if not isinstance(category, str):
        return None
    requested_at = pending.get("requested_at")
    if not isinstance(requested_at, int | float | str) or isinstance(
        requested_at, bool
    ):
        requested_at = checkpoint.updated_at
    scope = pending.get("scope")
    return PendingApproval(
        run_id=run_id,
        tenant_id=_optional_text(checkpoint.tenant_id),
        tool_name=tool_name,
        category=category,
        scope=scope if isinstance(scope, str) else "",
        requested_at=requested_at,
        args_digest=_optional_text(pending.get("args_digest")),
        args_preview=_optional_text(pending.get("args_preview")),
        intent=_optional_text(checkpoint.intent),
    )


def _shape_pending(run_id: str, checkpoint: Any) -> PendingApproval | None:
    """Shape one loaded run; a corrupt row is skipped, never raised."""
    try:
        return _pending_from(run_id, checkpoint)
    except Exception:  # silent-ok: one corrupt row must not hide the others
        logger.debug("pending_approval_row_skipped run=%s", run_id, exc_info=True)
        return None


async def _collect_pending(
    store: CheckpointStore, tenant_id: str | None, limit: int
) -> list[PendingApproval]:
    from baselith.core.orchestration.checkpoint import STATUS_AWAITING_APPROVAL
    from baselith.core.orchestration.checkpoint_history import list_runs
    from baselith.core.orchestration.checkpoint_projection import load_checkpoints

    rows = await list_runs(
        store,
        tenant_id=tenant_id,
        status=STATUS_AWAITING_APPROVAL,
        limit=MAX_PENDING_APPROVALS,
    )
    run_ids = [
        run_id
        for row in rows
        if isinstance(row, dict) and isinstance(run_id := row.get("run_id"), str)
        if run_id
    ]
    found: list[PendingApproval] = []
    for start in range(0, len(run_ids), _LOAD_BATCH):
        batch = run_ids[start : start + _LOAD_BATCH]
        # One ``run_id = ANY(...)`` statement per batch on a store that has
        # ``load_many``; the 50-way gather of ``load`` calls this replaced queued
        # on a pool of ~20 connections and still ran 50 statements.
        loaded = await load_checkpoints(store, batch)
        shaped = (_shape_pending(run_id, loaded.get(run_id)) for run_id in batch)
        found.extend(entry for entry in shaped if entry is not None)
        if len(found) >= limit:
            break
    return found[:limit]


async def list_pending_approvals(
    store: CheckpointStore, *, tenant_id: str | None = None, limit: int = 100
) -> list[PendingApproval]:
    """The durable approval requests still waiting for a reviewer.

    Newest first (the order of the store's run listing), read from the
    :data:`MAX_PENDING_APPROVALS` most recent runs paused
    ``awaiting_approval``. A run whose slot already holds a decision (recorded
    but not yet consumed by a resume) is skipped, and so is a row that fails to
    load or holds a malformed request (debug-logged): one corrupt checkpoint
    never hides the others.

    The person's prompt (``Checkpoint.query``) is never part of an entry; see
    :class:`PendingApproval`.

    Tenancy: with ``tenant_id=None`` the listing is cross-tenant by
    construction, so the reads run under
    :func:`~baselith.core.db.connection.system_tenant_scope` (the precedent is
    the crash-recovery sweep): under ``DB_RLS_ENABLED`` an unbound or
    tenant-bound caller would otherwise see nothing or one tenant. Only a
    caller entitled to every tenant (an operator surface, a system plugin)
    may ask for that. With a ``tenant_id`` the caller's own binding is kept,
    so a request-bound caller sees its tenant and nothing more.

    Args:
        store: Any checkpoint store (in-memory, SQLite, Postgres or one that
            implements only the base protocol).
        tenant_id: Restrict to one tenant; ``None`` lists every tenant.
        limit: Most entries returned, capped at :data:`MAX_PENDING_APPROVALS`;
            ``0`` or less returns nothing.

    Returns:
        The pending requests, at most ``limit`` of them.
    """
    bounded = min(int(limit), MAX_PENDING_APPROVALS)
    if bounded <= 0:
        return []
    if tenant_id is not None:
        return await _collect_pending(store, tenant_id, bounded)
    from baselith.core.db.connection import system_tenant_scope

    with system_tenant_scope():
        return await _collect_pending(store, None, bounded)
