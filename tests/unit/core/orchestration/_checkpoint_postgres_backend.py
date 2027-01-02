"""The PostgreSQL leg of the checkpoint store contract test.

A throwaway schema holding the table as migration 007 created it, with every
later migration that added a column applied on top. Skips without the
real-database opt-in, or fails under ``BASELITH_TEST_INTEGRATION_STRICT=1``.
"""

from __future__ import annotations

import contextlib
import importlib.util
import os
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

__all__ = ["postgres_backend"]

VERSIONS = (
    Path(__file__).resolve().parents[4]
    / "baselith"
    / "core"
    / "db"
    / "migrations"
    / "versions"
)

#: Every migration that added a column the store reads, in order.
COLUMN_MIGRATIONS = (
    "014_checkpoint_leases.py",
    "023_checkpoint_resume_attempts.py",
)

#: The table exactly as migration 007 created it, before those columns.
_ORIGINAL_TABLE = """
CREATE TABLE agent_checkpoints (
    run_id      TEXT PRIMARY KEY,
    tenant_id   TEXT NOT NULL DEFAULT 'default',
    status      TEXT NOT NULL DEFAULT 'running',
    data        JSONB NOT NULL,
    version     INTEGER NOT NULL DEFAULT 0,
    updated_at  TIMESTAMPTZ DEFAULT NOW()
)
"""


class _Op:
    def __init__(self, cur: Any) -> None:
        self._cur = cur

    def execute(self, sql: str) -> None:
        self._cur.execute(sql)


def _apply_migration(path: Path, cur: Any) -> None:
    spec = importlib.util.spec_from_file_location(path.stem, path)
    assert spec is not None and spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    migration.op = _Op(cur)
    migration.upgrade()


def _skip_unless_strict(reason: str) -> None:
    """Skip — or fail, in the integration job, where Postgres must be there."""
    strict = os.environ.get("BASELITH_TEST_INTEGRATION_STRICT", "").strip().lower()
    if strict in {"1", "true", "yes"}:
        pytest.fail(f"skipped under BASELITH_TEST_INTEGRATION_STRICT=1: {reason}")
    pytest.skip(reason)


@contextlib.contextmanager
def postgres_backend(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[], Any]]:
    """The Postgres store on a throwaway schema, dropped at the end."""
    from tests.integration.test_tool_ledger_postgres import (
        _conninfo,
        _pg_available,
        _real_db_enabled,
    )

    if not _real_db_enabled():
        _skip_unless_strict(
            "set BASELITH_TEST_REAL_DB=1 to run against a real Postgres"
        )
    if not _pg_available():
        _skip_unless_strict("PostgreSQL not reachable (docker compose up -d postgres)")

    import psycopg

    from baselith.core.orchestration.checkpoint_postgres import _HISTORY_DDL

    schema = f"itest_ckpt_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(_conninfo(), autocommit=True) as conn, conn.cursor() as cur:
        cur.execute(f"CREATE SCHEMA {schema}")
        cur.execute(f"SET search_path TO {schema}")
        cur.execute(_ORIGINAL_TABLE)
        for name in COLUMN_MIGRATIONS:
            _apply_migration(VERSIONS / name, cur)
        cur.execute(_HISTORY_DDL)

    @contextlib.asynccontextmanager
    async def _cursor(
        *, row_factory: Any = None, read_only: bool = False
    ) -> AsyncIterator[Any]:
        conn = await psycopg.AsyncConnection.connect(_conninfo(), autocommit=True)
        try:
            await conn.execute(f"SET search_path TO {schema}")
            kwargs = {"row_factory": row_factory} if row_factory is not None else {}
            async with conn.cursor(**kwargs) as cur:
                yield cur
        finally:
            await conn.close()

    from baselith.core.orchestration.checkpoint_postgres import (
        PostgresCheckpointStore,
    )

    monkeypatch.setattr(
        "baselith.core.orchestration.checkpoint_postgres.get_async_cursor", _cursor
    )
    try:
        yield PostgresCheckpointStore
    finally:
        with (
            psycopg.connect(_conninfo(), autocommit=True) as conn,
            conn.cursor() as cur,
        ):
            cur.execute(f"DROP SCHEMA {schema} CASCADE")
