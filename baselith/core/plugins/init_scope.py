"""The plugin and tenant identity a plugin's ``initialize()`` runs under.

Activating a plugin is boot work, not a request: it registers permissions,
opens stores, reads its own settings and starts background loops — none of it
on behalf of a tenant. With row-level security on (``DB_RLS_ENABLED=true``)
that matters, because :func:`baselith.core.db.connection._current_tenant_for_session`
refuses to invent a tenant, so every such database call raised
``TenantContextError``: a plugin whose store opens a connection at activation
failed outright, others silently fell back to in-memory state, and a
scheduler started from ``initialize()`` failed every tick.

So activation runs inside :func:`baselith.core.db.connection.system_tenant_scope`, the
identity migration 010 grants cross-tenant maintenance. ``asyncio`` tasks copy
the context they are created in, so a background loop a plugin starts from
``initialize()`` keeps that identity — the same rows it saw before RLS existed,
which is what a cross-tenant scheduler is. The same holds when an admin enables
a plugin from a request: activation is still not that admin's tenant's work,
and a loop pinned to it would see only one tenant for its whole life.

With RLS off nothing changes: no tenant is bound, exactly as before, so no
cache key or store namespace moves.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager, nullcontext

__all__ = ["plugin_init_scope"]


@contextmanager
def plugin_init_scope(plugin_name: str | None = None) -> Iterator[None]:
    """Bind the plugin being activated, and the system tenant when RLS is on.

    Args:
        plugin_name: The plugin's manifest ``name``. Bound so that what
            ``initialize()`` reads, and every task it starts, is held to the
            permissions the plugin declared, like its routes are.
    """
    from baselith.core.context import plugin_scope
    from baselith.core.db import connection

    tenant = (
        connection.system_tenant_scope() if connection.DB_RLS_ENABLED else nullcontext()
    )
    with plugin_scope(plugin_name), tenant:
        yield
