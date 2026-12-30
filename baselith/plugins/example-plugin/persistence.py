"""
Persistence layer for the Example Plugin.

This module demonstrates how a plugin stores rows of its own: a table created at
deploy time, reached through the framework's shared connection pool and isolated
per tenant twice, by the queries and by the database.

A plugin does not open a pool. The shared one is sized for the whole process, and
it tells PostgreSQL which tenant each connection works for; on a private pool the
row-level-security policy below would hide every row from its own tenant.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from psycopg.types.json import Jsonb

from baselith.core.config import get_storage_config
from baselith.core.context import resolve_plugin_tenant_key
from baselith.core.db.connection import get_async_cursor
from baselith.core.db.rls_policy import row_tenant_scope, tenant_isolation_ddl
from baselith.core.observability.logging import get_logger

logger = get_logger(__name__)

#: The manifest ``name``: the key a per-plugin tenancy override is stored under.
PLUGIN_NAME = "example-plugin"

#: Every table with a ``tenant_id``. A new one goes here too, or it gets no policy.
TENANT_TABLES = ("example_items",)

#: Idempotent, and additive only: a rollback of the plugin does not undo it. The
#: ``ALTER`` upgrades a table created before the column existed; its rows go to
#: the ``default`` tenant.
SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS example_items (
        id SERIAL PRIMARY KEY,
        tenant_id TEXT NOT NULL DEFAULT 'default',
        name TEXT NOT NULL,
        created_at TIMESTAMPTZ DEFAULT NOW(),
        data JSONB
    )
    """,
    "ALTER TABLE example_items "
    "ADD COLUMN IF NOT EXISTS tenant_id TEXT NOT NULL DEFAULT 'default'",
    "CREATE INDEX IF NOT EXISTS idx_example_items_tenant ON example_items (tenant_id)",
    tenant_isolation_ddl(TENANT_TABLES),
)


async def ensure_schema() -> None:
    """Create the example tables; a failure reaches ``baselith plugin schema-init``."""
    if not get_storage_config().postgres_enabled:
        logger.warning("PostgreSQL disabled, the example tables are not created.")
        return

    # The pool is autocommit: the transaction makes the statements all or nothing.
    async with get_async_cursor() as cur, cur.connection.transaction():
        for statement in SCHEMA:
            await cur.execute(statement)
    logger.info("Example Plugin: Schema ensured")


@asynccontextmanager
async def _tenant_cursor() -> AsyncIterator[tuple[Any, str]]:
    """A cursor bound to the caller's tenant, and the key their rows carry.

    With the plugin's tenancy set to ``personal`` the key is the user's, not the
    tenant's; ``row_tenant_scope`` tells the database so.
    """
    tenant = resolve_plugin_tenant_key(PLUGIN_NAME)
    with row_tenant_scope(tenant):
        async with get_async_cursor() as cur:
            yield cur, tenant


class ExampleDAO:
    """Data Access Object for example items."""

    @staticmethod
    async def create_item(name: str, data: dict[str, Any]) -> int:
        """Create a new item for the current tenant."""
        async with _tenant_cursor() as (cur, tenant):
            await cur.execute(
                "INSERT INTO example_items (tenant_id, name, data) "
                "VALUES (%s, %s, %s) RETURNING id",
                # psycopg does not adapt a plain dict: ``Jsonb`` says how.
                (tenant, name, Jsonb(data)),
            )
            row = await cur.fetchone()
            return row[0] if row else -1

    @staticmethod
    async def get_items() -> list[Any]:
        """Get the items of the current tenant."""
        async with _tenant_cursor() as (cur, tenant):
            await cur.execute(
                "SELECT id, name, data FROM example_items WHERE tenant_id = %s",
                (tenant,),
            )
            return await cur.fetchall()
