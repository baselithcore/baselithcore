"""Cancel a run, wherever it is, for an operator or for the user who started it.

``POST /runs/{run_id}/cancel`` (operator) and ``POST /agent/runs/{run_id}/cancel``
(the user who started the run) are one decision over the run's checkpoint and
this process's registry (:mod:`baselith.core.orchestration.run_control`):

========================================  ====================================
The run is …                              What happens
========================================  ====================================
unknown                                   :class:`RunNotFoundError`
``completed`` / ``failed``                nothing (``already_finished``)
``awaiting_approval``                     failed as ``cancelled``, its pending
                                          request dropped (``cancelled``)
``not_started`` (a fork)                  failed as ``cancelled``: it can no
                                          longer be mistaken for one to resume
``running``, lease expired or unowned     failed as ``cancelled``, so the
(an orphan the sweep has not met yet)     recovery sweep never resumes it
``running``, registered in this process   its task is cancelled
                                          (``cancel_requested``, ``local``)
``running``, on another replica           a control message over the Redis
                                          bridge (``cancel_requested``,
                                          ``broadcast``), or
                                          :class:`RunExecutingElsewhereError`
                                          when the bridge is off
========================================  ====================================

A cancelled run is persisted ``failed`` with ``error="cancelled"`` — the
convention a disconnect already used — and its subscribers get the terminal
``error: cancelled`` event. There is deliberately no ``cancelled`` checkpoint
status: it would touch every store, the recovery sweep and every SDK enum.

With ``owner`` set, a run that identity did not start is refused as
:class:`RunNotOwnedError`, a :class:`RunNotFoundError`: the caller learns nothing
about it. The check is made on every read of the checkpoint, before anything
else is looked at.

Every request is audited (:attr:`AuditEventType.RUN_CANCEL`) with the
authenticated principal; the audit trail never carries the run's query or
answer.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from baselith.core.observability.logging import get_logger
from baselith.core.orchestration.checkpoint_errors import CheckpointConflictError
from baselith.core.orchestration.checkpoint_principal import run_started_by
from baselith.core.orchestration.run_control import MAX_REASON_LENGTH, get_run_control

if TYPE_CHECKING:
    from baselith.core.auth.principal import AgentPrincipal

logger = get_logger(__name__)

#: What a cancelled run records as its failure.
CANCELLED_ERROR = "cancelled"

#: Reads a cancel retries when the checkpoint moves under its write.
_ATTEMPTS = 3

CancelStatus = Literal["cancelled", "cancel_requested", "already_finished"]
CancelDelivery = Literal["local", "broadcast"]


class RunNotFoundError(LookupError):
    """No checkpoint exists for the run."""


class RunNotOwnedError(RunNotFoundError):
    """The run exists, but the caller is not who started it."""


class RunExecutingElsewhereError(RuntimeError):
    """The run is live on another replica and there is no way to reach it."""


@dataclass(frozen=True)
class CancelResult:
    """How a cancel request was handled.

    Attributes:
        run_id: The run.
        status: ``cancelled`` (the run is over now), ``cancel_requested`` (the
            executing task was told to stop; the terminal event follows) or
            ``already_finished`` (nothing to do).
        delivered: For ``cancel_requested``, ``local`` (this process runs it)
            or ``broadcast`` (published for the replica that does).
    """

    run_id: str
    status: CancelStatus
    delivered: CancelDelivery | None = None


async def cancel_run(
    store: Any,
    run_id: str,
    *,
    principal: str,
    reason: str | None = None,
    auth_method: str = "http_basic_admin",
    owner: AgentPrincipal | None = None,
) -> CancelResult:
    """Cancel ``run_id`` (see the module table for what each state does).

    Args:
        store: The shared checkpoint store.
        run_id: The run to cancel.
        principal: The authenticated identity asking, recorded in the audit
            trail.
        reason: Optional free text (kept to :data:`MAX_REASON_LENGTH`
            characters; log and audit trail only).
        auth_method: How ``principal`` authenticated.
        owner: Restrict the cancel to a run this identity started. ``None``
            (an operator) may cancel any run.

    Raises:
        RunNotFoundError: No checkpoint exists for ``run_id``, or ``owner`` did
            not start it (:class:`RunNotOwnedError`).
        RunExecutingElsewhereError: The run is live on another replica and the
            cross-replica control channel is off.
        CheckpointConflictError: The checkpoint kept changing under the write.
    """
    reason = reason[:MAX_REASON_LENGTH] if reason else None
    details: dict[str, Any] = {"auth_method": auth_method}
    if reason:
        details["reason"] = reason
    if owner is not None and owner.client_id:
        details["client_id"] = owner.client_id
    tenant_id: str | None = None
    result: CancelResult | None = None
    try:
        for attempt in range(_ATTEMPTS):
            checkpoint = await store.load(run_id)
            if checkpoint is None:
                raise RunNotFoundError(run_id)
            # Before the tenant and the status are noted: a refused request is
            # audited under the caller's tenant and says nothing about the run.
            if owner is not None and not run_started_by(checkpoint, owner):
                raise RunNotOwnedError(run_id)
            tenant_id = checkpoint.tenant_id
            details["previous_status"] = checkpoint.status
            try:
                result = await _decide(store, checkpoint, reason)
            except CheckpointConflictError:
                if attempt + 1 >= _ATTEMPTS:
                    raise
                continue
            break
    except Exception as exc:
        details["outcome"] = type(exc).__name__
        await _audit(run_id, tenant_id, principal, details, success=False)
        raise
    assert result is not None  # the loop returns, or raises, on its last pass
    details["outcome"] = result.status
    if result.delivered:
        details["delivered"] = result.delivered
    await _audit(run_id, tenant_id, principal, details, success=True)
    return result


async def _decide(store: Any, checkpoint: Any, reason: str | None) -> CancelResult:
    """The decision table for one read of the checkpoint."""
    from baselith.core.orchestration.checkpoint import (
        STATUS_COMPLETED,
        STATUS_FAILED,
        STATUS_RUNNING,
    )
    from baselith.core.orchestration.checkpoint_lease import lease_is_live

    run_id: str = checkpoint.run_id
    if checkpoint.status in (STATUS_COMPLETED, STATUS_FAILED):
        return CancelResult(run_id, "already_finished")
    control = get_run_control()
    live_here = control.is_local(run_id)
    if checkpoint.status == STATUS_RUNNING and (live_here or lease_is_live(checkpoint)):
        if live_here:
            if control.request_cancel(run_id, reason) == "finished":
                return CancelResult(run_id, "already_finished")
            return CancelResult(run_id, "cancel_requested", "local")
        if await _broadcast(run_id, reason):
            return CancelResult(run_id, "cancel_requested", "broadcast")
        raise RunExecutingElsewhereError(run_id)
    # Paused for approval, a fork never started, or ``running`` unleased: no
    # executor will ever write this run again, so end it in the store.
    await _fail_cancelled(store, checkpoint)
    return CancelResult(run_id, "cancelled")


async def _broadcast(run_id: str, reason: str | None) -> bool:
    """Ask the replica that executes ``run_id`` to cancel it (bridge on only)."""
    from baselith.core.orchestration.run_events_bridge import get_active_bridge

    bridge = get_active_bridge()
    return bridge is not None and await bridge.publish_cancel(run_id, reason)


async def _fail_cancelled(store: Any, checkpoint: Any) -> None:
    """Persist the run as cancelled (compare-and-set) and tell its subscribers."""
    from baselith.core.api.events import EventType
    from baselith.core.orchestration.checkpoint import STATUS_FAILED
    from baselith.core.orchestration.run_events import publish_run_event

    checkpoint.status = STATUS_FAILED
    checkpoint.error = CANCELLED_ERROR
    # A late reviewer decision must find nothing to land on.
    checkpoint.pending_approval = None
    await store.save(checkpoint)
    publish_run_event(checkpoint.run_id, EventType.ERROR, {"error": CANCELLED_ERROR})


async def _audit(
    run_id: str,
    tenant_id: str | None,
    principal: str,
    details: dict[str, Any],
    *,
    success: bool,
) -> None:
    """Record the request on the audit trail; never fails the cancel."""
    try:
        from baselith.core.observability.audit import AuditEventType, get_audit_logger

        await get_audit_logger().log(
            AuditEventType.RUN_CANCEL,
            user_id=principal,
            resource=run_id,
            action="cancel",
            tenant_id=tenant_id,
            details=details,
            success=success,
        )
    except Exception:  # pragma: no cover - observability must not lose a cancel
        logger.warning("run_cancel_audit_failed run=%s", run_id, exc_info=True)


__all__ = [
    "CANCELLED_ERROR",
    "CancelResult",
    "RunExecutingElsewhereError",
    "RunNotFoundError",
    "RunNotOwnedError",
    "cancel_run",
]
