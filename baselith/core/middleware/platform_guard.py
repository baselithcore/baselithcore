"""Dependencies that limit a route to the platform tenant's credentials.

``require_admin`` and ``require_admin_or_job`` check a credential's **role**.
That is the right question for a route whose effect stays inside the caller's
tenant, and the wrong one for a route that acts on the whole deployment (plugin
management, the plugin update router, the Backstage export, indexing, the status
page): an admin token bound to tenant ``acme`` carries ``roles: ["admin"]`` and
passed them all.

:func:`platform_admin` and :func:`platform_admin_or_job` run the role gate first
(as a sub-dependency, so an application's ``dependency_overrides`` of
``require_admin`` still govern the route) and then require the credential to
belong to the platform tenant (:mod:`baselith.core.auth.platform`). A refusal is
a ``403`` that names the surface and never a tenant; it is metered
(``security_events_total{reason="platform_only"}``), logged, and written to the
audit trail through the same bounded budget the other ``403`` rows use.

A request the framework's gate did not authenticate carries no principal to
judge. That only happens when an application replaced the role gate through
``dependency_overrides`` (the documented way to test a protected route), and
then the replacement is the authority: the check is skipped for that request.
Without such an override a missing principal is refused.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any, NoReturn

from fastapi import Depends, HTTPException, Request, status

from baselith.core.auth.platform import is_platform_user, refusal_detail
from baselith.core.middleware._audit_budget import forbidden_source
from baselith.core.middleware._security_metrics import SECURITY_EVENTS
from baselith.core.middleware.security import (
    get_security_manager,
    require_admin,
    require_admin_or_job,
)
from baselith.core.observability.audit import AuditEventType, get_audit_logger
from baselith.core.observability.logging import get_logger
from baselith.core.utils.logsafe import sanitize_log_value

logger = get_logger(__name__)

#: How a refusal names a surface that did not say what it is.
DEFAULT_SURFACE = "the deployment control plane"

_Gate = Callable[..., Awaitable[str]]


def require_platform_user(user: Any, what: str) -> None:
    """Refuse a credential bound to a tenant other than the platform's.

    The synchronous form, for a handler that already holds the principal (a
    route that enforces scopes itself). The dependencies below are the form for
    a route gated by role. It counts and logs the refusal; the audit-trail row
    belongs to the dependencies, which have the request to attribute it to.

    Args:
        user: The authenticated caller.
        what: The surface, as the refusal names it ("the retention sweep").

    Raises:
        HTTPException: 403 when ``user`` is not a platform credential.
    """
    if not is_platform_user(user):
        SECURITY_EVENTS.labels(reason="platform_only").inc()
        logger.warning(
            "AUDIT | AUTH | platform_only | user=%s tenant=%s surface=%s",
            sanitize_log_value(str(getattr(user, "user_id", None))),
            sanitize_log_value(str(getattr(user, "tenant_id", None))),
            what,
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail=refusal_detail(what)
        )


def _auth_header(request: Request) -> str | None:
    """The credential header that authenticated the request, as ``enforce_auth`` sees it."""
    header: str | None = request.headers.get("authorization")
    if not header:
        api_key = (request.headers.get("x-api-key") or "").strip()
        header = f"ApiKey {api_key}" if api_key else None
    return header


async def _refuse(request: Request, user: Any, what: str) -> NoReturn:
    """Meter, log and audit a refused principal, then answer ``403``.

    Raises:
        HTTPException: Always.
    """
    SECURITY_EVENTS.labels(reason="platform_only").inc()
    client_ip = request.client.host if request.client else "unknown"
    path = request.url.path
    user_id = getattr(user, "user_id", None)
    tenant_id = getattr(user, "tenant_id", None)
    logger.warning(
        "AUDIT | AUTH | platform_only | user=%s tenant=%s ip=%s path=%s",
        sanitize_log_value(str(user_id)),
        sanitize_log_value(str(tenant_id)),
        client_ip,
        path,
    )
    audit = get_audit_logger()
    if user is not None and audit.enabled:
        manager = get_security_manager()
        source, label = forbidden_source(user, _auth_header(request))
        if await manager._audit_budget.admit(
            manager.rate_limiter,
            manager.config,
            kind="forbidden",
            source=source,
            label=label,
            path=path,
            ip_address=client_ip,
            user_id=user_id,
        ):
            await audit.log(
                AuditEventType.AUTH_FAILED,
                user_id=user_id,
                tenant_id=tenant_id,
                resource=path,
                action="platform_only",
                success=False,
                ip_address=client_ip,
                details={"surface": what},
            )
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN, detail=refusal_detail(what)
    )


def _gate_replaced(request: Request, gate: _Gate) -> bool:
    """Whether the application replaced ``gate`` through ``dependency_overrides``."""
    overrides = getattr(request.app, "dependency_overrides", None) or {}
    return gate in overrides


def _platform_dependency(gate: _Gate, what: str) -> _Gate:
    """Build a dependency: ``gate``, then the platform-tenant requirement."""

    async def _dependency(request: Request, role: str = Depends(gate)) -> str:
        user = getattr(request.state, "user", None)
        if user is None:
            if _gate_replaced(request, gate):
                return role
            await _refuse(request, None, what)
        if not is_platform_user(user):
            await _refuse(request, user, what)
        return role

    return _dependency


def platform_admin(what: str = DEFAULT_SURFACE) -> _Gate:
    """A dependency: an admin credential of the platform tenant.

    Args:
        what: The surface, as a refusal names it ("plugin management").

    Returns:
        A FastAPI dependency returning the matched role.
    """
    return _platform_dependency(require_admin, what)


def platform_admin_or_job(what: str = DEFAULT_SURFACE) -> _Gate:
    """A dependency: an admin or job credential of the platform tenant.

    Args:
        what: The surface, as a refusal names it ("indexing").

    Returns:
        A FastAPI dependency returning the matched role.
    """
    return _platform_dependency(require_admin_or_job, what)


#: Ready-made dependencies for a route with nothing more specific to say.
require_platform_admin = platform_admin()
require_platform_admin_or_job = platform_admin_or_job()

__all__ = [
    "DEFAULT_SURFACE",
    "platform_admin",
    "platform_admin_or_job",
    "require_platform_admin",
    "require_platform_admin_or_job",
    "require_platform_user",
]
