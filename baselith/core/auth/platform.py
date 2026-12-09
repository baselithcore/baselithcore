"""The platform-credential rule for deployment-wide surfaces.

Some surfaces act on the whole deployment rather than on one tenant: plugin
management, the plugin update router, the Backstage export, indexing, the status
page, the compliance registers and the retention sweep. A credential's *role*
says what it may do, not where: an admin token bound to tenant ``acme`` is the
administrator of ``acme``, and must not drive those surfaces.

They are therefore limited to credentials of the **platform tenant**
(``PLATFORM_TENANT_ID``, ``default`` unless an operator names another). The
predicate lives here, in core, so the framework's own routers and the plugins
that ship with it apply the same rule; the HTTP side (the refusal, and the
dependencies that combine it with the role gate) is in
:mod:`baselith.core.middleware.platform_guard`.

What this does not do: it does not narrow a tenant admin's own tenant. Routes
that are tenant-scoped stay open to the tenant's admins.
"""

from __future__ import annotations

from typing import Any

from baselith.core.config.platform_tenant import get_platform_config


def platform_tenant_id() -> str:
    """The tenant whose credentials hold platform power in this deployment."""
    return get_platform_config().platform_tenant_id


def is_platform_user(user: Any) -> bool:
    """Whether ``user`` is bound to the platform tenant.

    Strict on purpose: an identity with no tenant, a reserved tenant (``system``
    can never be the platform tenant: the setting refuses it) or another
    tenant's is not a platform credential.

    Args:
        user: The authenticated principal (anything with a ``tenant_id``).

    Returns:
        ``True`` only when ``user.tenant_id`` equals the platform tenant id.
    """
    if user is None:
        return False
    return getattr(user, "tenant_id", None) == platform_tenant_id()


def refusal_detail(what: str) -> str:
    """The 403 body for a refused credential.

    It names the surface and never a tenant: the platform tenant's id and the
    caller's own are deployment detail a refused caller has no need of.

    Args:
        what: The surface, as the refusal names it ("the retention sweep").
    """
    return f"{what} spans every tenant; it is limited to platform-level credentials"


__all__ = ["is_platform_user", "platform_tenant_id", "refusal_detail"]
