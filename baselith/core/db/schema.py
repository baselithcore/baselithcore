"""
Database Schema Management.

Handles table creation, schema migrations, and index optimization for PostgreSQL.
"""

from __future__ import annotations

import contextlib
import time
from collections.abc import Iterator
from typing import TYPE_CHECKING, Any, Final

from baselith.core.config import get_storage_config
from baselith.core.observability.logging import get_logger

if TYPE_CHECKING:
    from alembic.config import Config

logger = get_logger(__name__)

_storage_config = get_storage_config()

POSTGRES_ENABLED = _storage_config.postgres_enabled

# Fixed 64-bit key for the migration advisory lock. Any process that reaches
# ``ensure_schema`` must hold this session-level lock before running Alembic, so
# that under multi-worker boot (``WEB_CONCURRENCY>1``) only ONE process migrates
# at a time. The losers wait until the leader finishes, then run ``upgrade head``
# as a no-op (already at head). Without this, N workers race the same DDL and a
# loser can crash-loop on ``lock_timeout`` (see baselith/core/db/migrations/env.py). The constant
# is arbitrary but must stay stable across releases so old and new workers
# contend on the same lock during a rolling deploy.
_MIGRATION_ADVISORY_LOCK_KEY: Final[int] = 0x6273_6C74_6D67_7274  # "bsltmgrt"

# A waiter asks for the lock again at this interval, for at most this long: the
# time the updater also allows a migration. Past it the waiter fails instead of
# migrating next to a leader that is still at work.
_MIGRATION_LOCK_POLL_SECONDS: Final[float] = 0.5
_MIGRATION_LOCK_WAIT_SECONDS: Final[float] = 1800.0

_EXTRA_COLUMNS: Final[tuple[tuple[str, str], ...]] = (
    ("conversation_id", "TEXT"),
    ("sources", "TEXT"),
    ("comment", "TEXT"),
)


def _acquire_migration_lock(conn: Any) -> bool:
    """Poll for the migration lock; ``False`` when the wait ran out.

    Polling, not ``pg_advisory_lock``: a session blocked inside that call holds
    a snapshot, ``CREATE INDEX CONCURRENTLY`` waits for every older snapshot,
    and so the leader would wait for the very process that waits for it until
    its ``lock_timeout`` killed the migration.
    """
    deadline = time.monotonic() + _MIGRATION_LOCK_WAIT_SECONDS
    announced = False
    while True:
        row = conn.execute(
            "SELECT pg_try_advisory_lock(%s)", (_MIGRATION_ADVISORY_LOCK_KEY,)
        ).fetchone()
        if row[0]:
            return True
        if time.monotonic() >= deadline:
            return False
        if not announced:
            logger.info("migration_lock_wait", reason="another process is migrating")
            announced = True
        time.sleep(_MIGRATION_LOCK_POLL_SECONDS)


@contextlib.contextmanager
def _migration_leader_lock() -> Iterator[None]:
    """Serialize Alembic upgrades across processes via a Postgres advisory lock.

    Holds a session-level advisory lock on a dedicated sync connection for the
    duration of the migration. Concurrent workers wait until the leader
    releases it, so exactly one process runs the DDL. If the
    lock cannot be taken (e.g. Postgres unreachable), it degrades to running the
    upgrade unlocked rather than blocking startup — the single-worker/no-lock
    behaviour is unchanged for deployments that never had contention.

    Raises:
        TimeoutError: Another process still held the lock when the wait ended.
    """
    import psycopg

    conn: Any = None
    locked = False
    try:
        conn = psycopg.connect(_storage_config.conninfo, autocommit=True)
        locked = _acquire_migration_lock(conn)
    except Exception as exc:  # pragma: no cover - infra-dependent
        logger.warning(
            "migration_advisory_lock_unavailable", error=str(exc), degraded="unlocked"
        )
        if conn is not None:
            with contextlib.suppress(Exception):
                conn.close()
            conn = None
    if conn is not None and not locked:
        conn.close()
        raise TimeoutError(
            "another process has held the migration lock for "
            f"{_MIGRATION_LOCK_WAIT_SECONDS:.0f}s; nothing was migrated here"
        )
    try:
        yield
    finally:
        if conn is not None:
            with contextlib.suppress(Exception):
                conn.execute(
                    "SELECT pg_advisory_unlock(%s)",
                    (_MIGRATION_ADVISORY_LOCK_KEY,),
                )
                conn.close()


def _newer_release_migrated(alembic_cfg: Config) -> bool:
    """Whether the upgrade failed only because the database is ahead of us.

    Called after Alembic refused, so the normal start pays nothing for it. Logs
    which of the two cases it found: a schema from a later release, or a
    revision nobody can place.
    """
    import psycopg
    from alembic.script import ScriptDirectory

    from baselith.core.db.migration_config import is_newer_revision

    script = ScriptDirectory.from_config(alembic_cfg)
    head = script.get_current_head() or ""
    with psycopg.connect(_storage_config.conninfo, autocommit=True) as conn:
        rows = conn.execute("SELECT version_num FROM alembic_version").fetchall()
    found = [str(row[0]) for row in rows]
    known = {revision.revision for revision in script.walk_revisions()}
    if known.issuperset(found):
        return False  # Alembic refused for another reason
    if len(found) == 1 and is_newer_revision(found[0], head):
        logger.warning(
            "database_schema_newer_than_package",
            database_revision=found[0],
            package_head=head,
            action="no migration applied; starting on the newer schema",
        )
        return True
    logger.error(
        "database_schema_revision_unknown",
        database_revision=found,
        package_head=head,
        action="refused: not a later release's revision, check alembic_version",
    )
    return False


def upgrade_head() -> None:
    """Apply every pending packaged migration, holding the leader lock.

    The Alembic configuration is built from the installed package, not the
    working directory: a wheel install has no ``alembic.ini`` or
    ``migrations/`` next to the process. The cross-process advisory lock is
    held across the whole upgrade, so a multi-worker boot — or
    ``baselith db migrate`` run while the app is starting — cannot race the
    same DDL.

    A database already migrated by a later release (the code was rolled back)
    is left as it is, with a warning: there is nothing here to apply to it.

    Raises:
        MigrationsNotFoundError: The installation lacks the migration scripts.
        CommandError: Alembic refused, including for a database stamped with a
            revision that is neither packaged nor a later release's.
        TimeoutError: Another process kept the migration lock too long.
    """
    from alembic import command
    from alembic.util import CommandError

    from baselith.core.db.migration_config import build_alembic_config

    alembic_cfg = build_alembic_config()
    with _migration_leader_lock():
        try:
            command.upgrade(alembic_cfg, "head")
        except CommandError:
            if not _newer_release_migrated(alembic_cfg):
                raise


async def ensure_schema() -> None:
    """
    Ensures that the database schema is up-to-date by running Alembic migrations.
    This runs synchronously in an executor because Alembic's core is synchronous.
    """
    import asyncio

    loop = asyncio.get_running_loop()
    await loop.run_in_executor(None, upgrade_head)


async def init_db() -> None:
    """
    Initializes the database ensuring that the schema is updated via Alembic.

    With ``DB_MIGRATIONS_ON_STARTUP=false`` the Alembic upgrade is skipped:
    deployments running migrations as a pre-deploy Job (Helm hook /
    initContainer) must not repeat them in every pod's lifespan.

    Runs inside :func:`baselith.core.db.connection.system_tenant_scope`: schema work
    happens at boot, outside any request, so there is no tenant to inherit.
    With ``DB_RLS_ENABLED`` the session binding refuses to invent one rather
    than silently binding ``default`` — another tenant's rows — so migrations
    have to name themselves as system work.
    """
    from baselith.core.db.connection import system_tenant_scope

    if not POSTGRES_ENABLED:
        return

    if not _storage_config.db_migrations_on_startup:
        logger.info(
            "startup_migrations_skipped",
            reason="DB_MIGRATIONS_ON_STARTUP=false (pre-deploy migration job mode)",
        )
        return

    with system_tenant_scope():
        await ensure_schema()


def should_run_core_schema_init(
    required_resources: set[str], *, postgres_enabled: bool
) -> bool:
    """Whether the app lifespan must initialize core's schema itself.

    The startup path initializes Postgres eagerly only when a *plugin* declares
    it as a required resource. But ``chat_feedback``, ``interactions``,
    ``feedback`` and ``tenants`` belong to **core**, not to a plugin: on a
    deployment whose enabled plugins list Postgres as merely *optional*, the
    Alembic upgrade never ran, the app still reported healthy, and the first
    core write failed with ``relation "chat_feedback" does not exist``.

    Args:
        required_resources: Resources the loaded plugins declare as required.
        postgres_enabled: The ``POSTGRES_ENABLED`` setting.

    Returns:
        ``True`` when nothing else will have created the schema.
    """
    if not postgres_enabled:
        return False
    return "postgres" not in required_resources


async def init_core_schema_best_effort() -> bool:
    """Run :func:`init_db` for core's own tables, surviving an unreachable DB.

    Deliberately non-fatal. Before this existed, "Postgres enabled but no plugin
    requires it, and the database is down" was a degraded boot; making the
    fallback fatal would turn it into a crash loop. The failure is logged at
    ``error`` — the schema being absent is exactly what an operator needs to see
    when the first write starts returning 500s.

    When the boot reachability probe (:mod:`baselith.core.db.reachability`) already
    saw the database down, Alembic is not attempted: its connect carries no
    timeout of its own, so a black-holed host would stall boot here.

    Returns:
        Whether the initialization completed.
    """
    from baselith.core.db.reachability import postgres_known_unreachable

    if postgres_known_unreachable():
        logger.error(
            "core_schema_init_skipped",
            extra={"reason": "PostgreSQL unreachable at the startup probe"},
        )
        return False
    try:
        await init_db()
    except Exception as exc:
        logger.error(
            "core_schema_init_failed",
            extra={"error": str(exc)},
            exc_info=True,
        )
        return False
    return True
