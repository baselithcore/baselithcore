"""Subject erasure reaches the durable run state, not only interactions.

``DELETE /privacy/subjects/{id}`` used to remove ``interactions`` / ``feedback``
and the consent log and report success, while a run the subject started kept its
query, every tool result and its answer in ``agent_checkpoints``, a full copy per
version in ``agent_checkpoint_history`` and one row per tool call in
``tool_invocations``. The provider here finds a subject's runs by the identity a
checkpoint records (the bound principal's ``user_id`` and a ``user_id`` the
caller's context carried), removes the ledger rows first so a failure leaves the
runs findable for a retry, then the runs themselves.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest

from baselith.core.context import reset_tenant_context, set_tenant_context
from baselith.core.orchestration.checkpoint import Checkpoint, InMemoryCheckpointStore
from baselith.core.orchestration.checkpoint_erasure import (
    document_subjects,
    subject_run_ids,
)
from baselith.core.orchestration.checkpoint_sqlite import SQLiteCheckpointStore
from baselith.core.privacy import DataProvider
from baselith.core.privacy import run_state as run_state_module
from baselith.core.privacy.run_state import RunStateDataProvider


def _run(
    run_id: str,
    *,
    tenant: str | None = "acme",
    principal_user: str | None = None,
    context_user: str | None = None,
    query: str = "q",
) -> Checkpoint:
    inputs: dict[str, Any] = {}
    if context_user is not None:
        inputs["user_id"] = context_user
    if principal_user is not None:
        inputs["_principal"] = {"user_id": principal_user, "tenant_id": tenant}
    return Checkpoint(run_id=run_id, tenant_id=tenant, query=query, inputs=inputs)


@pytest.fixture(autouse=True)
def _tenant():
    token = set_tenant_context("acme")
    yield
    reset_tenant_context(token)


def _use_store(monkeypatch, store: Any) -> None:
    monkeypatch.setattr(run_state_module, "_checkpoint_store", lambda: store)
    monkeypatch.setattr(run_state_module, "_ledger_in_use", lambda: False)


# --------------------------------------------------------------------------- #
# Which runs belong to a subject
# --------------------------------------------------------------------------- #


def test_the_principal_and_a_context_user_both_name_a_subject() -> None:
    assert document_subjects({"inputs": {"_principal": {"user_id": "u1"}}}) == {"u1"}
    assert document_subjects({"inputs": {"user_id": "u2"}}) == {"u2"}
    both = {"inputs": {"user_id": "u2", "_principal": {"user_id": "u1"}}}
    assert document_subjects(both) == {"u1", "u2"}


def test_a_run_nobody_authenticated_for_names_no_subject() -> None:
    assert document_subjects({"inputs": {}}) == set()
    assert document_subjects({"inputs": {"_principal": {"user_id": None}}}) == set()
    assert document_subjects({}) == set()
    assert document_subjects({"inputs": {"user_id": 7}}) == set()


def test_subject_run_ids_filters_by_tenant_and_subject() -> None:
    docs = {
        "a": _run("a", principal_user="u1").to_dict(),
        "b": _run("b", principal_user="u2").to_dict(),
        "c": _run("c", tenant="globex", principal_user="u1").to_dict(),
        "d": _run("d", tenant=None, context_user="u1").to_dict(),
    }
    assert subject_run_ids(docs.values(), "u1", "acme") == ["a"]
    assert subject_run_ids(docs.values(), "u1", "default") == ["d"]


# --------------------------------------------------------------------------- #
# Backends
# --------------------------------------------------------------------------- #


async def test_in_memory_store_erases_only_the_subjects_runs_in_the_tenant(
    monkeypatch,
) -> None:
    store = InMemoryCheckpointStore(history_enabled=True)
    for cp in (
        _run("mine-1", principal_user="u1"),
        _run("mine-2", context_user="u1"),
        _run("theirs", principal_user="u2"),
        _run("other-tenant", tenant="globex", principal_user="u1"),
        _run("anonymous"),
    ):
        await store.save(cp)
    _use_store(monkeypatch, store)

    removed = await RunStateDataProvider().erase("u1")

    assert removed == 2
    assert await store.load("mine-1") is None and await store.load("mine-2") is None
    assert await store.list_snapshots("mine-1") == []
    for survivor in ("theirs", "other-tenant", "anonymous"):
        assert await store.load(survivor) is not None


async def test_sqlite_store_erases_runs_and_their_history(
    monkeypatch, tmp_path
) -> None:
    store = SQLiteCheckpointStore(tmp_path / "runs.db", history_enabled=True)
    try:
        for cp in (
            _run("mine", principal_user="u1"),
            _run("theirs", principal_user="u2"),
            _run("other-tenant", tenant="globex", principal_user="u1"),
            _run("no-tenant", tenant=None, principal_user="u1"),
        ):
            await store.save(cp)
        _use_store(monkeypatch, store)

        removed = await RunStateDataProvider().erase("u1")

        assert removed == 1
        assert await store.load("mine") is None
        assert await store.list_snapshots("mine") == []
        for survivor in ("theirs", "other-tenant", "no-tenant"):
            assert await store.load(survivor) is not None
        # Erasure is idempotent.
        assert await RunStateDataProvider().erase("u1") == 0
    finally:
        store.close()


async def test_sqlite_store_serves_the_default_tenant_when_none_is_stored(
    monkeypatch, tmp_path
) -> None:
    store = SQLiteCheckpointStore(tmp_path / "runs.db")
    try:
        await store.save(_run("old", tenant=None, principal_user="u1"))
        _use_store(monkeypatch, store)
        token = set_tenant_context("default")
        try:
            assert await RunStateDataProvider().erase("u1") == 1
        finally:
            reset_tenant_context(token)
    finally:
        store.close()


class _Transaction:
    """``connection.transaction()``: the erasure's two deletes share one."""

    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _Connection:
    def transaction(self) -> _Transaction:
        return _Transaction()


class _Cursor:
    def __init__(self, log: list[tuple[str, Any]], rowcounts: list[int]) -> None:
        self._log = log
        self._rowcounts = rowcounts
        self.rowcount = 0
        self._rows: list[Any] = []
        self.connection = _Connection()

    async def execute(self, sql: str, params: Any = None) -> None:
        self._log.append((" ".join(sql.split()), params))
        self.rowcount = self._rowcounts.pop(0) if self._rowcounts else 0
        self._rows = [("r1",), ("r2",)] if sql.lstrip().startswith("SELECT") else []

    async def fetchall(self) -> list[Any]:
        return self._rows


def _patch_postgres(monkeypatch, rowcounts: list[int]) -> list[tuple[str, Any]]:
    import baselith.core.db.connection as db_connection

    log: list[tuple[str, Any]] = []

    @asynccontextmanager
    async def _cursor(*_a: Any, **_k: Any):
        yield _Cursor(log, rowcounts)

    monkeypatch.setattr(db_connection, "get_async_cursor", _cursor)
    return log


async def test_postgres_store_scopes_every_statement_to_the_tenant(
    monkeypatch,
) -> None:
    from baselith.core.orchestration.checkpoint_postgres import PostgresCheckpointStore

    log = _patch_postgres(monkeypatch, [0, 3, 2])
    _use_store(monkeypatch, PostgresCheckpointStore())

    removed = await RunStateDataProvider().erase("u1")

    find, history, runs = log
    assert find[0].startswith("SELECT run_id FROM agent_checkpoints")
    assert find[1] == ("acme", "u1", "u1")
    assert "agent_checkpoint_history" in history[0] and history[1] == (["r1", "r2"],)
    assert runs[0].startswith("DELETE FROM agent_checkpoints WHERE tenant_id")
    assert runs[1] == ("acme", ["r1", "r2"])
    assert removed == 5  # history rows + checkpoint rows


# --------------------------------------------------------------------------- #
# The tool ledger
# --------------------------------------------------------------------------- #


async def test_the_ledger_rows_go_first_so_a_failure_leaves_the_runs_findable(
    monkeypatch,
) -> None:
    order: list[str] = []

    class _Store(InMemoryCheckpointStore):
        async def erase_runs(self, run_ids, tenant_id):  # type: ignore[no-untyped-def]
            order.append("runs")
            return await super().erase_runs(run_ids, tenant_id)

    store = _Store()
    await store.save(_run("mine", principal_user="u1"))
    monkeypatch.setattr(run_state_module, "_checkpoint_store", lambda: store)
    monkeypatch.setattr(run_state_module, "_ledger_in_use", lambda: True)

    async def _ledger(run_ids, tenant_id) -> int:  # type: ignore[no-untyped-def]
        order.append("ledger")
        assert run_ids == ["mine"] and tenant_id == "acme"
        return 4

    monkeypatch.setattr(run_state_module, "erase_ledger_rows", _ledger)

    assert await RunStateDataProvider().erase("u1") == 5
    assert order == ["ledger", "runs"]


async def test_a_failing_ledger_leaves_the_runs_in_place(monkeypatch) -> None:
    store = InMemoryCheckpointStore()
    await store.save(_run("mine", principal_user="u1"))
    monkeypatch.setattr(run_state_module, "_checkpoint_store", lambda: store)
    monkeypatch.setattr(run_state_module, "_ledger_in_use", lambda: True)

    async def _boom(run_ids, tenant_id) -> int:  # type: ignore[no-untyped-def]
        raise RuntimeError("ledger down")

    monkeypatch.setattr(run_state_module, "erase_ledger_rows", _boom)

    with pytest.raises(RuntimeError):
        await RunStateDataProvider().erase("u1")
    assert await store.load("mine") is not None  # so a retry can find it again


async def test_the_ledger_statement_is_tenant_and_run_scoped(monkeypatch) -> None:
    from baselith.core.orchestration import checkpoint_erasure

    log = _patch_postgres(monkeypatch, [7])
    assert await checkpoint_erasure.erase_ledger_rows(["r1"], "acme") == 7
    sql, params = log[0]
    assert sql.startswith("DELETE FROM tool_invocations WHERE tenant_id")
    assert params == ("acme", ["r1"])


async def test_a_missing_ledger_table_is_zero_not_a_failure(monkeypatch) -> None:
    from baselith.core.orchestration import checkpoint_erasure

    class _Missing(Exception):
        sqlstate = "42P01"

    @asynccontextmanager
    async def _cursor(*_a: Any, **_k: Any):
        raise _Missing('relation "tool_invocations" does not exist')
        yield  # pragma: no cover

    import baselith.core.db.connection as db_connection

    monkeypatch.setattr(db_connection, "get_async_cursor", _cursor)
    assert await checkpoint_erasure.erase_ledger_rows(["r1"], "acme") == 0


# --------------------------------------------------------------------------- #
# Honesty about what it cannot do
# --------------------------------------------------------------------------- #


async def test_checkpointing_off_means_nothing_to_erase(monkeypatch) -> None:
    monkeypatch.setattr(run_state_module, "_checkpoint_store", lambda: None)
    assert await RunStateDataProvider().erase("u1") == 0


async def test_a_custom_store_that_cannot_erase_is_a_failure_not_a_zero(
    monkeypatch,
) -> None:
    class _Opaque:
        async def load(self, run_id: str) -> None:
            return None

    monkeypatch.setattr(run_state_module, "_checkpoint_store", lambda: _Opaque())
    with pytest.raises(NotImplementedError):
        await RunStateDataProvider().erase("u1")


def test_it_is_a_data_provider() -> None:
    provider = RunStateDataProvider()
    assert isinstance(provider, DataProvider)
    assert provider.name == "run_state"


async def test_export_lists_the_subjects_runs(monkeypatch) -> None:
    store = InMemoryCheckpointStore()
    await store.save(_run("mine", principal_user="u1", query="where is my parcel"))
    await store.save(_run("theirs", principal_user="u2"))
    _use_store(monkeypatch, store)

    bundle = await RunStateDataProvider().export("u1")

    assert [r["run_id"] for r in bundle["runs"]] == ["mine"]
    assert bundle["runs"][0]["query"] == "where is my parcel"
    assert bundle["truncated"] is False


def test_registration_replaces_by_name(monkeypatch) -> None:
    from baselith.core.privacy.service import _registry

    run_state_module.register_run_state_provider()
    run_state_module.register_run_state_provider()
    try:
        names = [p.name for p in _registry.all()]
        assert names.count("run_state") == 1
    finally:
        _registry.unregister("run_state")


def test_ledger_in_use_follows_the_storage_config(monkeypatch) -> None:
    import baselith.core.config as config_module

    monkeypatch.setattr(
        config_module,
        "get_storage_config",
        lambda: SimpleNamespace(postgres_enabled=False),
        raising=False,
    )
    assert run_state_module._ledger_in_use() is False
