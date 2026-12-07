"""One recorder for every change the system makes to its own future behaviour.

A routing override, a prompt label moving to another version, a synthesised
skill taking effect: each changes what the system will do next, and each has to
answer the same four questions afterwards — what was it before, what is it now,
why, and who or what decided. This module gives those events one shape so the
trail reads the same whichever component produced it.

Recording is fire-and-forget by construction. It runs from synchronous code on
a request path (the model router picks a model while serving a call), so it
goes through :func:`~baselith.core.observability.audit.audit_emit`, which never
blocks and never raises, and every failure in building the record is contained
here: auditing must not change the decision it describes.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Final

from baselith.core.observability import audit as _audit
from baselith.core.observability.audit import AuditEvent, AuditEventType, audit_emit
from baselith.core.observability.logging import get_logger

logger = get_logger(__name__)

__all__ = ["SELF_MODIFY_EVENTS", "audit_self_modification"]

#: The members of :class:`AuditEventType` that describe a self-modification.
SELF_MODIFY_EVENTS: Final[frozenset[AuditEventType]] = frozenset(
    {
        AuditEventType.SELF_MODIFY_PROPOSE,
        AuditEventType.SELF_MODIFY_APPLY,
        AuditEventType.SELF_MODIFY_REJECT,
        AuditEventType.SELF_MODIFY_ROLLBACK,
    }
)

_UNATTRIBUTED: Final = "system:unattributed"


def _resolve_actor(actor: str | None) -> tuple[str | None, str]:
    """Return ``(user_id for the record, label for the details)``.

    A component that decides on its own states its actor, and that actor is
    also the record's ``user_id``: otherwise the audit layer would attribute the
    change to whichever user's request happened to be bound when it fired. With
    no stated actor the request's user is used (the audit layer fills it in),
    and outside any request the change is marked unattributed rather than
    attributed to nobody.
    """
    if actor is not None:
        return actor, actor
    from baselith.core.context import get_current_user_id

    current = get_current_user_id()
    if current:
        return None, f"user:{current}"
    return None, _UNATTRIBUTED


def audit_self_modification(
    event: AuditEventType,
    *,
    resource: str,
    action: str,
    before: object,
    after: object,
    reason: str,
    actor: str | None = None,
    details: Mapping[str, object] | None = None,
    success: bool = True,
) -> None:
    """Record one change of decision, with its before, after, reason and actor.

    Call it when a decision *changes*, never once per sample that fed it.

    Args:
        event: One of the four ``SELF_MODIFY_*`` event types.
        resource: What changed, namespaced (``"routing:summarization"``,
            ``"prompt:greet"``).
        action: The kind of change (``"routing.override"``,
            ``"prompt.promote"``).
        before: The value in force until now (``None`` when there was none).
        after: The value in force from now on.
        reason: Why, in a sentence a reviewer can read.
        actor: Who decided: ``"system:<component>"`` for a component acting on
            its own. ``None`` takes the user bound to the current request, or
            marks the change unattributed outside one.
        details: Extra fields for the record. They never replace ``before``,
            ``after``, ``reason`` or ``actor``.
        success: ``False`` for a rejection.

    Raises:
        ValueError: ``event`` is not a ``SELF_MODIFY_*`` member. That is a
            programming error and surfaces immediately; everything after that
            check is contained.
    """
    if event not in SELF_MODIFY_EVENTS:
        raise ValueError(
            f"{event!r} is not a self_modify.* event; "
            "use AuditEventType.SELF_MODIFY_{PROPOSE,APPLY,REJECT,ROLLBACK}"
        )
    try:
        user_id, label = _resolve_actor(actor)
        payload: dict[str, Any] = {
            **(details or {}),
            "before": before,
            "after": after,
            "reason": reason,
            "actor": label,
        }
        if actor is not None:
            # A component deciding on its own acts on process-wide state (one
            # scoreboard, one registry), not on behalf of the tenant whose
            # request happened to be in flight: the record carries no tenant,
            # as other system events do.
            audit_logger = _audit.get_audit_logger()
            if audit_logger.enabled:
                _audit.dispatch_event(
                    audit_logger,
                    AuditEvent(
                        event,
                        user_id=user_id,
                        resource=resource,
                        action=action,
                        details=payload,
                        success=success,
                    ),
                )
            return
        audit_emit(
            event,
            user_id=user_id,
            resource=resource,
            action=action,
            details=payload,
            success=success,
        )
    except Exception:  # silent-ok: audit never changes the decision
        logger.debug("self_modify_audit_failed", exc_info=True)
