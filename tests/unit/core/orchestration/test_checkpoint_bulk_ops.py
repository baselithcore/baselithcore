"""Bulk reads and the retention purge of the Postgres checkpoint store, with a fake cursor.

The suite mocks psycopg, so these tests pin what is sent (one statement for many
runs, the system identity for the sweep, bounded batches) and how rows are read
back. That the statements are valid for the real schema is proven in
``tests/integration/test_runtime_retention_sql.py``.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from baselith.core.context import reset_tenant_context, set_tenant_context
from baselith.core.orchestration import checkpoint_postgres as store_module
from baselith.core.orchestration.checkpoint import Checkpoint
from baselith.core.orchestration.checkpoint_approvals import list_pending_approvals
from baselith.core.orchestration.checkpoint_postgres import PostgresCheckpointStore
from baselith.core.orchestration.checkpoint_postgres_sql import (
    _LOAD_MANY,
    _RUN_STATES,
)
from baselith.core.privacy import run_state as run_state_module
from baselith.core.privacy.run_state import RunStateDataProvider

pytestmark = [pytest.mark.unit]


def _cursor(rows: list[Any] | None = None) -> MagicMock:
    cursor = MagicMock()
    cursor.execute = AsyncMock()
    cursor.fetchall = AsyncMock(return_value=rows or [])
    cursor.rowcount = 0
    return cursor


def _factory(cursor: MagicMock):
    @asynccontextmanager
    async def _ctx(*_a: Any, **_k: Any):
        yield cursor

    return _ctx


@pytest.fixture(autouse=True)
def _tenant():
    token = set_tenant_context("acme")
    yield
    reset_tenant_context(token)


async def test_load_many_is_one_statement_and_keys_by_run_id() -> None:
    rows = [
        {
            "data": {"run_id": "a", "status": "running"},
            "version": 3,
            "owner": None,
            "lease_remaining": None,
        },
        {
            "data": '{"run_id": "b", "status": "completed"}',
            "version": 1,
            "owner": "w",
            "lease_remaining": 12.0,
        },
    ]
    cursor = _cursor(rows)
    with patch.object(store_module, "get_async_cursor", _factory(cursor)):
        loaded = await PostgresCheckpointStore().load_many(["a", "b", "gone"])

    assert cursor.execute.await_count == 1
    sql, params = cursor.execute.call_args.args
    assert sql == _LOAD_MANY and params == (["a", "b", "gone"],)
    assert set(loaded) == {"a", "b"}  # the run that does not exist is absent
    assert loaded["a"].version == 3 and loaded["b"].owner == "w"


async def test_load_many_of_nothing_asks_nothing() -> None:
    cursor = _cursor()
    with patch.object(store_module, "get_async_cursor", _factory(cursor)):
        assert await PostgresCheckpointStore().load_many([]) == {}
    cursor.execute.assert_not_awaited()


async def test_run_states_projects_a_page_in_one_statement() -> None:
    cursor = _cursor(
        [
            {
                "run_id": "a",
                "tenant_id": "acme",
                "status": "running",
                "owner": "w1",
                "lease_remaining": 25.0,
                "doc_updated_at": 100.0,
                "loop_progress": 150.0,
                "yielded": None,
            },
            {
                "run_id": "b",
                "tenant_id": None,
                "status": "running",
                "owner": None,
                "lease_remaining": None,
                "doc_updated_at": None,
                "loop_progress": None,
                "yielded": True,
            },
        ]
    )
    with patch.object(store_module, "get_async_cursor", _factory(cursor)):
        states = await PostgresCheckpointStore().run_states(["a", "b"])

    assert cursor.execute.await_count == 1
    assert cursor.execute.call_args.args == (_RUN_STATES, (["a", "b"],))
    assert states["a"].lease_live() and states["a"].last_progress_at == 150.0
    assert states["b"].lease_expires_at is None and states["b"].yielded
    assert states["a"].checkpoint is None  # a projection, not a document


async def test_the_projection_statement_ships_no_document() -> None:
    sql = " ".join(_RUN_STATES.split())
    assert "SELECT c.run_id, c.tenant_id, c.status, c.owner" in sql
    assert "c.data," not in sql and "SELECT c.data" not in sql
    assert "run_id = ANY(%s)" in sql
    # The document is read once per row (jsonb_to_record), not once per field.
    assert sql.count("jsonb_to_record(c.data)") == 1


async def test_purge_terminal_runs_in_bounded_batches_as_the_system_tenant() -> None:
    seen: list[str | None] = []
    cursors: list[MagicMock] = []
    counts = iter([5000, 5000, 7])

    @asynccontextmanager
    async def _ctx(*_a: Any, **_k: Any):
        cursor = _cursor()
        cursor.rowcount = next(counts)
        cursors.append(cursor)
        from baselith.core.context import get_current_tenant_id

        seen.append(get_current_tenant_id())
        yield cursor

    with patch.object(store_module, "get_async_cursor", _ctx):
        removed = await PostgresCheckpointStore().purge_terminal(30 * 86400.0)

    assert removed == 10_007
    assert len(cursors) == 3
    for cursor in cursors:
        _, params = cursor.execute.call_args.args
        assert params == (30 * 86400.0, [], [], 5000)
    assert set(seen) == {"system"}


# --------------------------------------------------------------------------- #
# Callers that read many runs
# --------------------------------------------------------------------------- #


def _paused(run_id: str) -> Checkpoint:
    return Checkpoint(
        run_id=run_id,
        status="awaiting_approval",
        tenant_id="acme",
        pending_approval={"tool_name": "wipe", "category": "destructive"},
    )


class _BulkStore:
    """A store with ``load_many`` that refuses single loads."""

    def __init__(self, runs: list[Checkpoint]) -> None:
        self.runs = {r.run_id: r for r in runs}
        self.bulk_calls: list[list[str]] = []

    async def list_runs(self, *, tenant_id=None, status=None, limit=50):
        return [{"run_id": run_id} for run_id in self.runs]

    async def load(self, run_id):  # pragma: no cover - must not be reached
        raise AssertionError("the listing must not load runs one by one")

    async def load_many(self, run_ids):
        self.bulk_calls.append(list(run_ids))
        return {r: self.runs[r] for r in run_ids if r in self.runs}


async def test_the_approvals_listing_loads_a_batch_in_one_query() -> None:
    store = _BulkStore([_paused(f"r{i}") for i in range(120)])

    pending = await list_pending_approvals(store, tenant_id="acme", limit=500)

    assert len(pending) == 120
    # 120 runs, batches of 50: three statements instead of 120 loads.
    assert [len(call) for call in store.bulk_calls] == [50, 50, 20]


async def test_a_corrupt_run_does_not_hide_the_others_in_a_batch() -> None:
    bad = _paused("bad")
    bad.pending_approval = {"tool_name": ["not", "a", "string"], "category": "x"}
    store = _BulkStore([_paused("ok"), bad])

    pending = await list_pending_approvals(store, tenant_id="acme")

    assert [p.run_id for p in pending] == ["ok"]


def _use_store(monkeypatch: pytest.MonkeyPatch, store: Any) -> None:
    monkeypatch.setattr(run_state_module, "_checkpoint_store", lambda: store)
    monkeypatch.setattr(run_state_module, "_ledger_in_use", lambda: False)


async def test_the_subject_export_reads_runs_with_load_many(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runs = [Checkpoint(run_id=f"r{i}", tenant_id="acme", query="q") for i in range(250)]
    calls: list[int] = []

    class _Store(_BulkStore):
        async def find_subject_runs(self, subject_id, tenant_id):
            return list(self.runs)

        async def erase_runs(self, run_ids, tenant_id):  # pragma: no cover
            return 0

        async def load_many(self, run_ids):
            calls.append(len(run_ids))
            return await super().load_many(run_ids)

    _use_store(monkeypatch, _Store(runs))

    exported = await RunStateDataProvider().export("someone")

    assert len(exported["runs"]) == 250 and not exported["truncated"]
    assert calls == [100, 100, 50]


async def test_retention_through_privacy_purges_terminal_runs_and_ledger(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    purged: list[float] = []

    class _Store:
        async def purge_terminal(self, seconds: float) -> int:
            purged.append(seconds)
            return 4

        find_subject_runs = erase_runs = None

    ledger = SimpleNamespace(purge_completed_before=AsyncMock(return_value=2))
    monkeypatch.setattr(run_state_module, "_checkpoint_store", lambda: _Store())
    monkeypatch.setattr(run_state_module, "_ledger_in_use", lambda: True)
    monkeypatch.setattr(
        "baselith.core.orchestration.ledger_factory.get_tool_ledger", lambda: ledger
    )

    removed = await RunStateDataProvider().purge_expired(86_400)

    assert removed == 6 and purged == [86_400.0]
    ledger.purge_completed_before.assert_awaited_once_with(86_400.0)


async def test_retention_is_a_no_op_for_a_store_that_cannot_purge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _use_store(monkeypatch, object())

    assert await RunStateDataProvider().purge_expired(60) == 0


def test_the_provider_is_a_retention_provider() -> None:
    from baselith.core.privacy.provider import RetentionProvider

    assert isinstance(RunStateDataProvider(), RetentionProvider)
