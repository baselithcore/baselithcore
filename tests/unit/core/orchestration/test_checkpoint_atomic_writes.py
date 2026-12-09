"""A checkpoint write that touches several tables commits them together.

The pool hands out autocommit connections, so ``save`` with history on used to
commit the live row, then the snapshot, then the trim, each alone: a crash between
them left a row with no snapshot, and ``save_step`` copied "the row it just wrote"
after the row lock was already gone. With a transaction around the statements they
commit as one. A single-statement write must not pay for one.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import patch

import pytest

from baselith.core.orchestration.checkpoint import Checkpoint
from baselith.core.orchestration.checkpoint_errors import CheckpointConflictError
from baselith.core.orchestration.checkpoint_postgres import PostgresCheckpointStore

pytestmark = [pytest.mark.unit]


class _Transaction:
    def __init__(self, log: list[str]) -> None:
        self._log = log

    async def __aenter__(self) -> None:
        self._log.append("BEGIN")

    async def __aexit__(self, exc_type: Any, *_: Any) -> bool:
        self._log.append("ROLLBACK" if exc_type else "COMMIT")
        return False


class _Connection:
    def __init__(self, log: list[str]) -> None:
        self._log = log

    def transaction(self) -> _Transaction:
        return _Transaction(self._log)


class _Cursor:
    def __init__(self, log: list[str], rowcount: int = 1) -> None:
        self.log = log
        self.rowcount = rowcount
        self.connection = _Connection(log)

    async def execute(self, sql: str, params: Any = None) -> None:
        head = " ".join(sql.split())[:40]
        self.log.append(head)


def _store(log: list[str], rowcount: int = 1, **kwargs: Any):
    @asynccontextmanager
    async def _ctx(*_a: Any, **_k: Any):
        yield _Cursor(log, rowcount)

    store = PostgresCheckpointStore(**kwargs)
    return store, patch(
        "baselith.core.orchestration.checkpoint_postgres.get_async_cursor", _ctx
    )


async def test_save_with_history_commits_the_row_and_its_snapshot_together() -> None:
    log: list[str] = []
    store, patcher = _store(log, history_enabled=True, history_limit=5)
    with patcher:
        await store.save(Checkpoint(run_id="r1"))

    assert log[0] == "BEGIN" and log[-1] == "COMMIT"
    statements = log[1:-1]
    assert len(statements) == 3  # upsert, snapshot, trim
    assert "agent_checkpoint_history" in " ".join(statements)


async def test_save_without_history_is_still_one_bare_statement() -> None:
    log: list[str] = []
    store, patcher = _store(log, history_enabled=False)
    with patcher:
        await store.save(Checkpoint(run_id="r1"))

    assert "BEGIN" not in log and len(log) == 1


async def test_a_lost_compare_and_swap_rolls_the_transaction_back() -> None:
    log: list[str] = []
    store, patcher = _store(log, rowcount=0, history_enabled=True)
    with patcher, pytest.raises(CheckpointConflictError):
        await store.save(Checkpoint(run_id="r1"))

    assert log[0] == "BEGIN" and log[-1] == "ROLLBACK"
    assert not any("agent_checkpoint_history" in line for line in log)


async def test_save_step_copies_the_snapshot_inside_the_row_lock() -> None:
    log: list[str] = []
    store, patcher = _store(log, history_enabled=True)
    with patcher:
        await store.save_step(Checkpoint(run_id="r1"), "k", {"result": 1}, {"t": 1})

    assert log[0] == "BEGIN" and log[-1] == "COMMIT"
    assert log.index("COMMIT") > max(
        i for i, line in enumerate(log) if "agent_checkpoint_history" in line
    )


async def test_delete_removes_the_run_and_its_history_together() -> None:
    log: list[str] = []
    store, patcher = _store(log, history_enabled=True)
    with patcher:
        await store.delete("r1")

    assert log[0] == "BEGIN" and log[-1] == "COMMIT" and len(log) == 4


async def test_erasing_runs_is_one_checkout_and_one_transaction() -> None:
    from baselith.core.orchestration import checkpoint_erasure

    log: list[str] = []
    checkouts = 0

    @asynccontextmanager
    async def _ctx(*_a: Any, **_k: Any):
        nonlocal checkouts
        checkouts += 1
        yield _Cursor(log, rowcount=2)

    with patch("baselith.core.db.connection.get_async_cursor", _ctx):
        removed = await checkpoint_erasure.pg_erase_runs(["a", "b"], "acme")

    assert removed == 4 and checkouts == 1
    assert log[0] == "BEGIN" and log[-1] == "COMMIT"
