"""The migration helpers that keep a backfill and an index build from locking a table.

Nothing here talks to PostgreSQL (the suite mocks psycopg): a fake ``op`` and a
fake connection record what the helpers send and in what order. The behaviour
against a real server is covered by ``tests/integration/test_migration_upgrade.py``
and ``tests/integration/test_checkpoint_history_rls.py``.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from itertools import pairwise
from typing import Any

import pytest

from baselith.core.db import migration_ops


class _Result:
    def __init__(self, rows: list[tuple[Any, ...]], rowcount: int = 0) -> None:
        self._rows = rows
        self.rowcount = rowcount

    def first(self) -> tuple[Any, ...] | None:
        return self._rows[0] if self._rows else None


class _Bind:
    """A connection over a sorted list of keys that tracks what an UPDATE saw."""

    def __init__(self, keys: list[str], invalid_index: bool = False) -> None:
        self.keys = sorted(keys)
        self.invalid_index = invalid_index
        self.updates: list[tuple[str, dict[str, Any]]] = []
        self.events: list[str] = []

    def execute(self, clause: Any, params: dict[str, Any] | None = None) -> _Result:
        sql = " ".join(str(clause).split())
        params = params or {}
        if sql.startswith("SELECT 1 FROM pg_index"):
            return _Result([(1,)] if self.invalid_index else [])
        if sql.startswith("SELECT run_id FROM"):
            after = params.get("after")
            tail = [k for k in self.keys if after is None or k > after]
            skip = params["skip"]
            return _Result([(tail[skip],)] if len(tail) > skip else [])
        assert sql.startswith("UPDATE"), sql
        self.updates.append((sql, params))
        after, upto = params.get("win_after"), params.get("win_upto")
        hit = [
            k
            for k in self.keys
            if (after is None or k > after) and (upto is None or k <= upto)
        ]
        return _Result([], rowcount=len(hit))


class _Context:
    def __init__(self, op: _Op, as_sql: bool) -> None:
        self._op = op
        self.as_sql = as_sql

    @contextmanager
    def autocommit_block(self) -> Iterator[None]:
        self._op.events.append("begin-autocommit")
        yield
        self._op.events.append("end-autocommit")


class _Op:
    def __init__(self, bind: _Bind, *, as_sql: bool = False) -> None:
        self.bind = bind
        self.as_sql = as_sql
        self.statements: list[str] = []
        self.events: list[str] = []

    def get_context(self) -> _Context:
        return _Context(self, self.as_sql)

    def get_bind(self) -> _Bind:
        return self.bind

    def execute(self, statement: str) -> None:
        text = " ".join(str(statement).split())
        self.statements.append(text)
        self.events.append(text)


@pytest.fixture
def install(monkeypatch: pytest.MonkeyPatch) -> Any:
    def _install(bind: _Bind, *, as_sql: bool = False) -> _Op:
        fake = _Op(bind, as_sql=as_sql)
        monkeypatch.setattr(migration_ops, "op", fake)
        return fake

    return _install


STATEMENT = "UPDATE t AS h SET x = 1 WHERE {window} AND h.x IS DISTINCT FROM 1"


def _keys(n: int, per_key: int = 1) -> list[str]:
    return [f"run-{i:05d}" for i in range(n) for _ in range(per_key)]


def test_backfill_covers_every_row_exactly_once_in_bounded_batches(install) -> None:
    keys = _keys(10)
    bind = _Bind(keys)
    install(bind)

    written = migration_ops.backfill_in_batches(
        "t", "run_id", (STATEMENT,), alias="h", batch_rows=3
    )

    assert written == 10
    # 10 rows, 3 per batch: three bounded windows, then the open-ended last one.
    assert len(bind.updates) == 4
    assert all("h.run_id" in sql for sql, _ in bind.updates)
    windows = [(p.get("win_after"), p.get("win_upto")) for _, p in bind.updates]
    assert windows[0][0] is None and windows[-1][1] is None
    # Contiguous: each batch starts where the previous one ended.
    for (_, previous_end), (next_start, _) in pairwise(windows):
        assert previous_end == next_start


def test_a_key_shared_by_several_rows_is_never_split_across_batches(install) -> None:
    bind = _Bind(_keys(4, per_key=3))  # 12 rows, three versions per run
    install(bind)

    migration_ops.backfill_in_batches("t", "run_id", (STATEMENT,), batch_rows=2)

    boundaries = [p["win_upto"] for _, p in bind.updates if "win_upto" in p]
    # Ranges are closed on the right, so a boundary key is entirely in one batch.
    assert len(boundaries) == len(set(boundaries))


def test_a_table_smaller_than_one_batch_is_one_unbounded_update(install) -> None:
    bind = _Bind(_keys(2))
    install(bind)

    assert migration_ops.backfill_in_batches("t", "run_id", (STATEMENT,)) == 2
    assert [p for _, p in bind.updates] == [{}]
    assert "WHERE TRUE" in bind.updates[0][0]


def test_an_empty_table_still_runs_the_statements_once(install) -> None:
    bind = _Bind([])
    install(bind)

    assert migration_ops.backfill_in_batches("t", "run_id", (STATEMENT,)) == 0
    assert len(bind.updates) == 1


def test_every_statement_runs_for_every_window_in_order(install) -> None:
    bind = _Bind(_keys(7))
    install(bind)
    second = "UPDATE u AS h SET y = 1 WHERE {window}"

    migration_ops.backfill_in_batches(
        "t", "run_id", (STATEMENT, second), alias="h", batch_rows=3
    )

    kinds = [sql.split()[1] for sql, _ in bind.updates]
    assert kinds == ["t", "u"] * 3


def test_the_batch_size_must_be_positive(install) -> None:
    install(_Bind([]))
    with pytest.raises(ValueError, match="batch_rows"):
        migration_ops.backfill_in_batches("t", "run_id", (STATEMENT,), batch_rows=0)


def test_offline_mode_emits_the_plain_statements(install) -> None:
    fake = install(_Bind([]), as_sql=True)

    migration_ops.backfill_in_batches("t", "run_id", (STATEMENT,), alias="h")

    assert fake.statements == [
        "UPDATE t AS h SET x = 1 WHERE TRUE AND h.x IS DISTINCT FROM 1"
    ]


def test_the_index_is_built_concurrently_and_idempotently(install) -> None:
    fake = install(_Bind([]))

    migration_ops.create_index_concurrently(
        "ix_a", "tbl", "tenant_id, run_id", where="status IN ('x')"
    )

    assert fake.statements == [
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_a ON tbl (tenant_id, run_id) "
        "WHERE status IN ('x')"
    ]


def test_an_invalid_leftover_index_is_dropped_before_the_rebuild(install) -> None:
    fake = install(_Bind([], invalid_index=True))

    migration_ops.create_index_concurrently("ix_a", "tbl", "c")

    assert fake.statements == [
        "DROP INDEX CONCURRENTLY IF EXISTS ix_a",
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_a ON tbl (c)",
    ]


def test_offline_the_index_is_created_without_probing_for_a_leftover(install) -> None:
    fake = install(_Bind([], invalid_index=True), as_sql=True)

    migration_ops.create_index_concurrently("ix_a", "tbl", "c")

    assert len(fake.statements) == 1 and fake.statements[0].startswith("CREATE INDEX")


def test_autocommit_wraps_the_block_in_alembics_autocommit_context(install) -> None:
    fake = install(_Bind([]))

    with migration_ops.autocommit():
        fake.execute("X")

    assert fake.events == ["begin-autocommit", "X", "end-autocommit"]
