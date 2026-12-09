"""The checkpoint history table is tenant-scoped like the live checkpoint table.

``agent_checkpoint_history`` keeps a full copy of the run state per version. It
had no ``tenant_id`` column, so no row-level-security policy could cover it and
the tenant purge (which finds its tables by that column) never reached it.
These tests pin the seam: the SQL the store sends, and the migration that adds
the column, with the connection faked (the suite mocks psycopg).
"""

from __future__ import annotations

import importlib.util
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from baselith.core.orchestration.checkpoint import Checkpoint
from baselith.core.orchestration.checkpoint_postgres import PostgresCheckpointStore
from baselith.core.orchestration.checkpoint_postgres_sql import (
    _HISTORY_INSERT,
    _HISTORY_SNAPSHOT_FROM_LIVE,
)

VERSIONS = (
    Path(__file__).resolve().parents[4]
    / "baselith"
    / "core"
    / "db"
    / "migrations"
    / "versions"
)


def _store(cursor: MagicMock, **kwargs):
    @asynccontextmanager
    async def _ctx(*args, **kw):
        yield cursor

    patcher = patch(
        "baselith.core.orchestration.checkpoint_postgres.get_async_cursor", _ctx
    )
    return PostgresCheckpointStore(**kwargs), patcher


def _cursor() -> MagicMock:
    cursor = MagicMock()
    cursor.execute = AsyncMock()
    cursor.rowcount = 1
    return cursor


def test_history_insert_names_the_tenant_column() -> None:
    assert "tenant_id" in _HISTORY_INSERT


def test_snapshot_copy_takes_the_tenant_from_the_live_row() -> None:
    assert "tenant_id" in _HISTORY_SNAPSHOT_FROM_LIVE


async def test_full_save_writes_the_run_tenant_into_the_snapshot() -> None:
    cursor = _cursor()
    store, patcher = _store(cursor, history_enabled=True)
    with patcher:
        await store.save(Checkpoint(run_id="r1", tenant_id="acme"))
    insert = next(
        c
        for c in cursor.execute.call_args_list
        if "INSERT INTO agent_checkpoint_history" in c.args[0]
    )
    assert "acme" in insert.args[1]


async def test_a_run_without_a_tenant_lands_in_the_default_one() -> None:
    cursor = _cursor()
    store, patcher = _store(cursor, history_enabled=True)
    with patcher:
        await store.save(Checkpoint(run_id="r1", tenant_id=None))
    insert = next(
        c
        for c in cursor.execute.call_args_list
        if "INSERT INTO agent_checkpoint_history" in c.args[0]
    )
    assert "default" in insert.args[1]


def test_runtime_history_ddl_declares_the_column() -> None:
    from baselith.core.orchestration import checkpoint_postgres

    assert "tenant_id" in checkpoint_postgres._HISTORY_DDL


def _migration():
    spec = importlib.util.spec_from_file_location(
        "mig_017", VERSIONS / "017_checkpoint_history_tenant.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _OfflineOp:
    """A recording ``op`` in Alembic's offline mode (the helpers emit plain SQL)."""

    def __init__(self) -> None:
        self.seen: list[str] = []

    def execute(self, sql: object) -> None:
        self.seen.append(" ".join(str(sql).split()))

    def get_context(self) -> MagicMock:
        context = MagicMock(as_sql=True)
        context.autocommit_block.return_value.__enter__ = lambda *_: self.seen.append(
            "-- autocommit begin"
        )
        context.autocommit_block.return_value.__exit__ = lambda *_: self.seen.append(
            "-- autocommit end"
        )
        return context


def _statements(direction: str, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    from baselith.core.db import migration_ops

    module = _migration()
    fake = _OfflineOp()
    monkeypatch.setattr(module, "op", fake)
    monkeypatch.setattr(migration_ops, "op", fake)
    getattr(module, direction)()
    return fake.seen


def test_migration_adds_the_column_backfills_it_and_creates_the_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sql = _statements("upgrade", monkeypatch)
    joined = "\n".join(sql)
    assert (
        "ALTER TABLE agent_checkpoint_history ADD COLUMN IF NOT EXISTS tenant_id "
        "TEXT NOT NULL DEFAULT 'default'" in joined
    )
    # Parent checkpoint first, then the snapshot's own document for orphans.
    assert "FROM agent_checkpoints AS c" in joined
    assert "h.data ->> 'tenant_id'" in joined
    assert "ENABLE ROW LEVEL SECURITY" in joined
    policy = next(s for s in sql if s.startswith("CREATE POLICY"))
    assert "ON agent_checkpoint_history" in policy
    assert "WITH CHECK" in policy and "'system'" in policy


def test_migration_backfill_only_writes_rows_that_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    updates = [s for s in _statements("upgrade", monkeypatch) if s.startswith("UPDATE")]
    assert len(updates) == 2
    assert all("IS DISTINCT FROM" in s for s in updates)


def test_migration_does_not_hold_the_column_lock_through_the_backfill(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The ALTER commits before any backfill or index build starts.

    A migration is one transaction and ``ALTER TABLE`` keeps its ACCESS EXCLUSIVE
    lock to the end of it. The column must be added *outside* the autocommit
    block (committed when the block opens), and the backfill and the concurrent
    index build must be *inside* it.
    """
    sql = _statements("upgrade", monkeypatch)
    begin = sql.index("-- autocommit begin")
    end = sql.index("-- autocommit end")
    alter = next(i for i, s in enumerate(sql) if "ADD COLUMN" in s)
    assert alter < begin
    inside = sql[begin:end]
    assert sum(s.startswith("UPDATE") for s in inside) == 2
    index = next(s for s in inside if s.startswith("CREATE INDEX"))
    assert index.startswith("CREATE INDEX CONCURRENTLY IF NOT EXISTS")
    assert "ix_checkpoint_history_tenant" in index
    # Row-level security is switched on only after the data is right.
    assert min(i for i, s in enumerate(sql) if "ENABLE ROW LEVEL" in s) > end
    # And nothing before the block builds the index non-concurrently.
    assert not any(s.startswith("CREATE INDEX") for s in sql[:begin])


def test_the_table_is_declared_protected() -> None:
    from baselith.core.db.ddl import RLS_PROTECTED_TABLES

    assert "agent_checkpoint_history" in RLS_PROTECTED_TABLES
    assert "agent_checkpoint_history" in _migration().TENANT_SCOPED_TABLES
