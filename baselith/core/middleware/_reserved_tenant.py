"""Refusal of a verified principal that asserts a framework-reserved tenant.

Split from :mod:`baselith.core.middleware.security` (module size cap).
"""

from __future__ import annotations

from typing import Any, NoReturn

from fastapi import HTTPException, status

from baselith.core.middleware._security_metrics import SECURITY_EVENTS
from baselith.core.observability.logging import get_logger

logger = get_logger(__name__)

__all__ = ["refuse_reserved_tenant"]


def refuse_reserved_tenant(user: Any, client_ip: str, path: str) -> NoReturn:
    """Reject a verified principal that asserts a reserved tenant.

    403, matching :class:`baselith.core.middleware.tenant.TenantMiddleware`: the
    credential may be perfectly valid; what is refused is the identity it
    asserts. Audited as a security event rather than logged as a validation
    nit — a principal carrying a reserved claim means someone *issued* it.

    Args:
        user: The authenticated principal.
        client_ip: The caller's address, for the audit record and the log.
        path: The requested path.

    Raises:
        HTTPException: Always.
    """
    # Local: the audit module is only needed on a path that should never be taken.
    from baselith.core.observability.audit import AuditEventType, audit_emit

    SECURITY_EVENTS.labels(reason="reserved_tenant").inc()
    audit_emit(
        AuditEventType.AUTH_FAILED,
        user_id=getattr(user, "user_id", None),
        tenant_id=getattr(user, "tenant_id", None),
        resource=f"tenant:{getattr(user, 'tenant_id', None)}",
        action="reserved_tenant_rejected",
        success=False,
        ip_address=client_ip,
        details={
            "reason": "principal claimed a framework-reserved tenant id",
            "path": path,
        },
    )
    logger.warning(
        "AUDIT | AUTH | reserved_tenant | user=%s tenant=%s ip=%s path=%s",
        getattr(user, "user_id", None),
        getattr(user, "tenant_id", None),
        client_ip,
        path,
    )
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail=(
            "This credential asserts a reserved tenant identifier, which "
            "belongs to the framework's own maintenance context."
        ),
    )
