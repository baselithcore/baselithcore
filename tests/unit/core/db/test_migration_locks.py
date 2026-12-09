"""The revisions that keep a backfill and an index build from locking a table.

Revision 017 backfills ``agent_checkpoint_history`` in key ranges and builds an
index concurrently; 018 builds two partial indexes concurrently. Both carry their
helpers inside the file (a revision is history: it imports nothing from the
package, and loads with Alembic and SQLAlchemy alone).

Nothing here talks to PostgreSQL (the suite mocks psycopg): a fake ``op`` and a
fake connection record what the helpers send and in what order. The behaviour
against a real server is covered by ``tests/integration/test_migration_upgrade.py``
and ``tests/integration/test_checkpoint_history_rls.py``.
"""

from __future__ import annotations

import ast
import importlib.util
from itertools import pairwise
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

VERSIONS = (
    Path(__file__).resolve().parents[4]
    / "baselith"
    / "core"
    / "db"
    / "migrations"
    / "versions"
)


def _load(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(f"locks_{name}", VERSIONS / name)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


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
    def __init__(self, as_sql: bool) -> None:
        self.as_sql = as_sql


class _Op:
    def __init__(self, bind: _Bind, *, as_sql: bool = False) -> None:
        self.bind = bind
        self.as_sql = as_sql
        self.statements: list[str] = []

    def get_context(self) -> _Context:
        return _Context(self.as_sql)

    def get_bind(self) -> _Bind:
        return self.bind

    def execute(self, statement: str) -> None:
        self.statements.append(" ".join(str(statement).split()))


@pytest.fixture
def history(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Revision 017 with a recording ``op``; returns ``(module, install)``."""
    module = _load("017_checkpoint_history_tenant.py")

    def install(bind: _Bind, *, as_sql: bool = False) -> _Op:
        fake = _Op(bind, as_sql=as_sql)
        monkeypatch.setattr(module, "op", fake)
        return fake

    return module, install


@pytest.fixture
def live(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Revision 018 with a recording ``op``; returns ``(module, install)``."""
    module = _load("018_live_run_partial_indexes.py")

    def install(bind: _Bind, *, as_sql: bool = False) -> _Op:
        fake = _Op(bind, as_sql=as_sql)
        monkeypatch.setattr(module, "op", fake)
        return fake

    return module, install


def _keys(n: int, per_key: int = 1) -> list[str]:
    return [f"run-{i:05d}" for i in range(n) for _ in range(per_key)]


def test_backfill_covers_every_row_exactly_once_in_bounded_batches(history) -> None:
    module, install = history
    bind = _Bind(_keys(10))
    install(bind)

    written = module._backfill_in_batches(batch_rows=3)

    # Two statements per window, 10 rows: each statement writes each row once.
    assert written == 2 * 10
    # 10 rows, 3 per batch: three bounded windows, then the open-ended last one.
    assert len(bind.updates) == 2 * 4
    assert all("h.run_id" in sql for sql, _ in bind.updates)
    windows = [(p.get("win_after"), p.get("win_upto")) for _, p in bind.updates[::2]]
    assert windows[0][0] is None and windows[-1][1] is None
    # Contiguous: each batch starts where the previous one ended.
    for (_, previous_end), (next_start, _) in pairwise(windows):
        assert previous_end == next_start


def test_a_key_shared_by_several_rows_is_never_split_across_batches(history) -> None:
    module, install = history
    bind = _Bind(_keys(4, per_key=3))  # 12 rows, three versions per run
    install(bind)

    module._backfill_in_batches(batch_rows=2)

    boundaries = [p["win_upto"] for _, p in bind.updates[::2] if "win_upto" in p]
    # Ranges are closed on the right, so a boundary key is entirely in one batch.
    assert len(boundaries) == len(set(boundaries))


def test_a_table_smaller_than_one_batch_is_one_unbounded_pass(history) -> None:
    module, install = history
    bind = _Bind(_keys(2))
    install(bind)

    assert module._backfill_in_batches() == 2 * 2
    assert [p for _, p in bind.updates] == [{}, {}]
    assert all("WHERE TRUE" in sql for sql, _ in bind.updates)


def test_an_empty_table_still_runs_the_statements_once(history) -> None:
    module, install = history
    bind = _Bind([])
    install(bind)

    assert module._backfill_in_batches() == 0
    assert len(bind.updates) == 2


def test_both_statements_run_for_every_window_in_order(history) -> None:
    module, install = history
    bind = _Bind(_keys(7))
    install(bind)

    module._backfill_in_batches(batch_rows=3)

    # Parent checkpoint first, then the snapshot's own document, per window.
    kinds = ["document" if "NOT EXISTS" in sql else "parent" for sql, _ in bind.updates]
    assert kinds == ["parent", "document"] * 3


def test_the_batch_size_must_be_positive(history) -> None:
    module, install = history
    install(_Bind([]))
    with pytest.raises(ValueError, match="batch_rows"):
        module._backfill_in_batches(batch_rows=0)


def test_offline_mode_emits_the_plain_statements(history) -> None:
    module, install = history
    fake = install(_Bind([]), as_sql=True)

    module._backfill_in_batches()

    assert len(fake.statements) == 2
    assert all(" WHERE TRUE AND " in sql for sql in fake.statements)
    assert not any("{window}" in sql for sql in fake.statements)


def test_the_history_index_is_built_concurrently_and_idempotently(history) -> None:
    module, install = history
    fake = install(_Bind([]))

    module._create_history_index()

    assert fake.statements == [
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_checkpoint_history_tenant "
        "ON agent_checkpoint_history (tenant_id, run_id)"
    ]


def test_an_invalid_leftover_history_index_is_dropped_before_the_rebuild(
    history,
) -> None:
    module, install = history
    fake = install(_Bind([], invalid_index=True))

    module._create_history_index()

    assert fake.statements[0] == (
        "DROP INDEX CONCURRENTLY IF EXISTS ix_checkpoint_history_tenant"
    )
    assert fake.statements[1].startswith("CREATE INDEX CONCURRENTLY IF NOT EXISTS")


def test_offline_the_history_index_is_created_without_probing(history) -> None:
    module, install = history
    fake = install(_Bind([], invalid_index=True), as_sql=True)

    module._create_history_index()

    assert len(fake.statements) == 1 and fake.statements[0].startswith("CREATE INDEX")


def test_the_live_indexes_are_partial_concurrent_and_idempotent(live) -> None:
    module, install = live
    fake = install(_Bind([]))

    module._create_index_concurrently(
        "ix_a", "tbl", "tenant_id", "status IN ('running')"
    )

    assert fake.statements == [
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_a ON tbl (tenant_id) "
        "WHERE status IN ('running')"
    ]


def test_an_invalid_leftover_live_index_is_dropped_before_the_rebuild(live) -> None:
    module, install = live
    fake = install(_Bind([], invalid_index=True))

    module._create_index_concurrently("ix_a", "tbl", "c", "x")

    assert fake.statements == [
        "DROP INDEX CONCURRENTLY IF EXISTS ix_a",
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_a ON tbl (c) WHERE x",
    ]


def test_offline_the_live_index_is_created_without_probing(live) -> None:
    module, install = live
    fake = install(_Bind([], invalid_index=True), as_sql=True)

    module._create_index_concurrently("ix_a", "tbl", "c", "x")

    assert len(fake.statements) == 1 and fake.statements[0].startswith("CREATE INDEX")


def _imported_roots(path: Path) -> set[str]:
    roots: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            roots.add(node.module.split(".")[0])
    return roots


@pytest.mark.parametrize(
    "path", sorted(VERSIONS.glob("[0-9]*.py")), ids=lambda p: p.stem
)
def test_a_revision_imports_nothing_from_the_package(path: Path) -> None:
    """Every revision loads with Alembic and SQLAlchemy alone.

    The distribution check loads the revision graph from an unpacked wheel with
    the package off the import path, and a revision that imported a helper from
    ``baselith`` would also change behaviour whenever that helper is refactored.
    """
    assert "baselith" not in _imported_roots(path)
