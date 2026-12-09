"""The platform-credential rule for deployment-wide admin surfaces.

Some stores hold one set of records for the whole deployment: the retention
sweep deletes expired rows of every tenant, and the compliance registers (AI
systems, FRIA, RoPA, post-market plans, the audit chain) have no tenant column
at all. A scope on a credential bound to *another* tenant must not reach them:
that holder would read and change the operator's own records. Such surfaces are
limited to credentials of the platform tenant.

The rule itself is core's (:mod:`baselith.core.auth.platform`, with the platform
tenant configurable through ``PLATFORM_TENANT_ID``); this module keeps the names
the routers here have always used.
"""

from __future__ import annotations

from baselith.core.auth.types import AuthUser
from baselith.core.config.platform_tenant import DEFAULT_PLATFORM_TENANT_ID
from baselith.core.middleware.platform_guard import require_platform_user

#: The platform tenant of a deployment that never set ``PLATFORM_TENANT_ID``.
#: The live value is :func:`baselith.core.auth.platform.platform_tenant_id`.
PLATFORM_TENANT = DEFAULT_PLATFORM_TENANT_ID


def require_platform_credential(user: AuthUser, what: str) -> None:
    """Refuse a credential bound to a tenant other than the platform's.

    Args:
        user: The authenticated caller, scopes already enforced.
        what: The surface, as the refusal names it ("the retention sweep").

    Raises:
        HTTPException: 403 when ``user`` belongs to another tenant.
    """
    require_platform_user(user, what)


__all__ = ["PLATFORM_TENANT", "require_platform_credential"]
