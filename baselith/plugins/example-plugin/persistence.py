"""
Persistence layer for the Example Plugin.

This module demonstrates how to manage database connections and schemas
within a plugin using the core configuration.
"""

from contextlib import asynccontextmanager
from typing import AsyncIterator
from urllib.parse import quote_plus

from psycopg import AsyncConnection
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from baselith.core.config import get_storage_config
from baselith.core.context import resolve_plugin_tenant_key
from baselith.core.observability.logging import get_logger

logger = get_logger(__name__)

#: The manifest ``name``: the key a per-plugin tenancy override is stored under.
PLUGIN_NAME = "example-plugin"

# Reusing core storage config but targeting a custom database or existing one
# For this example, we'll use the default core DB but create a separate table.
_storage_config = get_storage_config()

_POOL: AsyncConnectionPool | None = None


def get_conninfo() -> str:
    """Build connection string reusing core credentials."""
    user = quote_plus(_storage_config.db_user or "")
    _pw = (
        _storage_config.db_password.get_secret_value()
        if _storage_config.db_password
        else ""
    )
    password = quote_plus(_pw) if _pw else ""
    password_fragment = f":{password}" if password else ""
    host = _storage_config.db_host or "localhost"
    port = _storage_config.db_port or 5432
    dbname = _storage_config.db_name  # Using core DB for example simplicity

    return f"postgresql://{user}{password_fragment}@{host}:{port}/{dbname}"


async def init_pool():
    """Initialize the database connection pool."""
    global _POOL
    if _POOL is None:
        try:
            if _storage_config.postgres_enabled:
                _POOL = AsyncConnectionPool(
                    conninfo=get_conninfo(),
                    min_size=1,
                    max_size=5,
                    timeout=30.0,
                    kwargs={"autocommit": True},
                    open=False,
                )
                await _POOL.open()
                logger.info("Example Plugin: DB pool initialized")
            else:
                logger.warning("PostgreSQL disabled, persistence will not work.")
        except Exception as e:
            logger.error(f"Failed to initialize example pool: {e}")
            raise


async def close_pool():
    """Close the database connection pool."""
    global _POOL
    if _POOL is not None:
        await _POOL.close()
        _POOL = None
        logger.info("Example Plugin: DB pool closed")


@asynccontextmanager
async def get_connection() -> AsyncIterator[AsyncConnection[object]]:
    """Yields a connection from the pool."""
    if _POOL is None:
        await init_pool()

    if _POOL is None:
        raise RuntimeError("Failed to initialize database pool")

    async with _POOL.connection() as conn:
        yield conn


async def ensure_schema():
    """Create the example tables; a failure reaches ``baselith plugin schema-init``.

    ``tenant_id`` scopes every row to the tenant of the authenticated caller. The
    ``ALTER`` upgrades a table created before the column existed; its rows go to
    the ``default`` tenant.
    """
    if not _storage_config.postgres_enabled:
        return

    async with get_connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute("""
                CREATE TABLE IF NOT EXISTS example_items (
                    id SERIAL PRIMARY KEY,
                    tenant_id TEXT NOT NULL DEFAULT 'default',
                    name TEXT NOT NULL,
                    created_at TIMESTAMPTZ DEFAULT NOW(),
                    data JSONB
                );
            """)
            await cur.execute(
                "ALTER TABLE example_items "
                "ADD COLUMN IF NOT EXISTS tenant_id TEXT NOT NULL DEFAULT 'default';"
            )
            await cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_example_items_tenant "
                "ON example_items (tenant_id);"
            )
    logger.info("Example Plugin: Schema ensured")


class ExampleDAO:
    """Data Access Object for example items."""

    @staticmethod
    async def create_item(name: str, data: dict) -> int:
        """Create a new item for the current tenant."""
        async with get_connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "INSERT INTO example_items (tenant_id, name, data) "
                    "VALUES (%s, %s, %s) RETURNING id",
                    # psycopg does not adapt a plain dict: ``Jsonb`` says how.
                    (resolve_plugin_tenant_key(PLUGIN_NAME), name, Jsonb(data)),
                )
                row = await cur.fetchone()
                return row[0] if row else -1

    @staticmethod
    async def get_items() -> list:
        """Get the items of the current tenant."""
        async with get_connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "SELECT id, name, data FROM example_items WHERE tenant_id = %s",
                    (resolve_plugin_tenant_key(PLUGIN_NAME),),
                )
                return await cur.fetchall()
