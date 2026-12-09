import asyncio
import os
import re
from logging.config import fileConfig

from alembic import context
from sqlalchemy.engine import Connection

from baselith.core.config import get_storage_config
from baselith.core.observability.logging import ensure_configured

# Configure logging only — do NOT build the FastAPI app here.
#
# create_app() reconstructs the entire app (all middleware + plugins) AND wires
# the lifespan that calls ensure_schema() -> alembic `upgrade head`. Because these
# migrations are themselves invoked from that startup path
# (lifespan -> Postgres init -> ensure_schema -> command.upgrade -> this env.py),
# calling create_app() here re-entered app construction on every boot: workers
# never reached "startup complete" and span-looped (CPU storm with N workers, a
# ~20s restart loop with one). Config is loaded lazily by the pydantic settings
# getters (get_storage_config()), so migrations need no app object
# (target_metadata=None — migrations are hand-written SQL).
ensure_configured()

config = context.config

if config.config_file_name is not None:
    # ``disable_existing_loggers`` defaults to True, which would set
    # ``disabled = True`` on every logger that already exists in the process.
    # Alembic runs inside the app here (plugin load, CLI, tests), not in a
    # fresh interpreter, so the default silences the whole application's
    # logging for the rest of the process.
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = None


def get_url() -> str:
    storage_config = get_storage_config()
    return storage_config.conninfo


# Postgres interval literal: integer millis, or an integer + unit (us/ms/s/min/h/d).
# Values come from operator-controlled env, but we still validate strictly before
# interpolating into a `SET` (which cannot bind parameters) to keep injection out.
_PG_TIMEOUT_RE = re.compile(r"^\d+(us|ms|s|min|h|d)?$")


def _pg_timeout(env_name: str, default: str) -> str:
    raw = os.getenv(env_name, default).strip()
    if not _PG_TIMEOUT_RE.fullmatch(raw):
        raise ValueError(
            f"{env_name}={raw!r} is not a valid Postgres timeout "
            "(examples: '5s', '5000', '250ms', '0')"
        )
    return raw


def _apply_migration_timeouts(connection: Connection) -> None:
    """Bound the migration session so a blocked DDL cannot pile up app connections.

    ``lock_timeout`` fails fast if a heavy lock can't be acquired (the real
    outage guard during rolling deploys). ``statement_timeout`` defaults to ``0``
    (disabled) so legitimately long ``CREATE INDEX CONCURRENTLY`` builds are not
    aborted; set BASELITH_MIGRATION_STATEMENT_TIMEOUT to cap them if desired.
    """
    lock_timeout = _pg_timeout("BASELITH_MIGRATION_LOCK_TIMEOUT", "5s")
    statement_timeout = _pg_timeout("BASELITH_MIGRATION_STATEMENT_TIMEOUT", "0")
    connection.exec_driver_sql(f"SET lock_timeout = '{lock_timeout}'")
    connection.exec_driver_sql(f"SET statement_timeout = '{statement_timeout}'")


def do_run_migrations(connection: Connection) -> None:
    _apply_migration_timeouts(connection)
    # The two ``SET`` statements above auto-begin a transaction, and a
    # connection that is already in one makes Alembic treat it as *external*:
    # ``begin_transaction()`` then joins it instead of starting its own, and a
    # migration cannot use ``autocommit_block()`` (there is no transaction of
    # Alembic's to commit). Both ``SET`` are session-scoped, so ending the
    # transaction here keeps them and hands Alembic a clean connection. The
    # chain still runs in one transaction and commits when it ends; only a
    # migration that opts out through ``baselith.core.db.migration_ops`` commits
    # earlier, so that a backfill or a concurrent index build does not keep an
    # ``ACCESS EXCLUSIVE`` lock for its whole duration.
    connection.commit()

    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        dialect_name="postgresql",
    )

    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    """In this scenario we need to create an Engine
    and associate a connection with the context.
    """
    from sqlalchemy.ext.asyncio import create_async_engine

    url = get_url()
    # Ensure URL uses the async driver
    if url.startswith("postgresql://"):
        url = url.replace("postgresql://", "postgresql+psycopg_async://", 1)

    connectable = create_async_engine(url)

    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)
        # MUST commit explicitly. `AsyncConnection.connect()` opens an implicit
        # transaction, and alembic's `context.begin_transaction()` joins that
        # one instead of starting (and committing) its own. Without this the
        # block exits, SQLAlchemy rolls the connection back, and every
        # migration is silently discarded: `alembic upgrade head` prints each
        # "Running upgrade ..." line and exits 0 while `alembic_version` is
        # never created and no DDL lands.
        await connection.commit()

    await connectable.dispose()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode."""
    asyncio.run(run_async_migrations())


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode."""
    url = get_url()
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )

    with context.begin_transaction():
        context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
