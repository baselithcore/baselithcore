"""A tenant purge says which stores it could not reach.

The purge finds its tables by looking for a ``tenant_id`` column, so anything a
deployment keeps elsewhere (a SQLite checkpoint file, the consent log, the audit
trail, per-process caches) was untouched while the result showed only the tables
that were. The result is still the ``{table: rows}`` map callers use, and now
carries ``unreachable``: ``{store: why}`` for every store this deployment uses
that the purge does not read.
"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from baselith.core.services.tenant import purge as purge_module
from baselith.core.services.tenant import purge_stores
from baselith.core.services.tenant.purge import (
    TenantPurgeBlockedError,
    TenantPurgeResult,
    purge_tenant_data,
)


def _configure(
    monkeypatch,
    *,
    checkpoint_backend: str | None = "postgres",
    privacy: bool = False,
    audit_db: str | None = None,
    cache_backend: str = "redis",
) -> None:
    import baselith.core.config as config_module
    import baselith.core.config.audit as audit_config
    import baselith.core.config.privacy as privacy_config
    import baselith.core.orchestration.checkpoint_factory as factory

    monkeypatch.setattr(
        factory, "resolved_checkpoint_backend", lambda: checkpoint_backend
    )
    monkeypatch.setattr(
        privacy_config, "get_privacy_config", lambda: SimpleNamespace(enabled=privacy)
    )
    monkeypatch.setattr(
        audit_config,
        "get_audit_config",
        lambda: SimpleNamespace(enabled=audit_db is not None, db_path=audit_db),
    )
    monkeypatch.setattr(
        config_module,
        "get_storage_config",
        lambda: SimpleNamespace(cache_backend=cache_backend),
        raising=False,
    )


def test_a_postgres_only_deployment_has_nothing_unreached(monkeypatch) -> None:
    _configure(monkeypatch)
    assert purge_stores.unreachable_stores() == {}


def test_a_sqlite_checkpoint_file_is_named(monkeypatch) -> None:
    _configure(monkeypatch, checkpoint_backend="sqlite")
    report = purge_stores.unreachable_stores()
    assert set(report) == {"checkpoints_sqlite"}
    assert "ORCHESTRATOR_CHECKPOINT_SQLITE_PATH" in report["checkpoints_sqlite"]


def test_memory_checkpoints_and_local_caches_are_named(monkeypatch) -> None:
    _configure(monkeypatch, checkpoint_backend="memory", cache_backend="local")
    assert set(purge_stores.unreachable_stores()) == {
        "checkpoints_memory",
        "local_caches",
    }


def test_checkpointing_off_is_not_a_store_to_report(monkeypatch) -> None:
    _configure(monkeypatch, checkpoint_backend=None)
    assert purge_stores.unreachable_stores() == {}


def test_the_privacy_stores_are_named_when_privacy_is_on(monkeypatch) -> None:
    _configure(monkeypatch, privacy=True)
    report = purge_stores.unreachable_stores()
    assert set(report) == {"consent_log", "dsr_requests"}


def test_the_audit_trail_is_named_with_its_reason(monkeypatch) -> None:
    _configure(monkeypatch, audit_db="/var/lib/baselith/audit.db")
    report = purge_stores.unreachable_stores()
    assert set(report) == {"audit_trail"}
    assert "AUDIT_RETENTION_DAYS" in report["audit_trail"]
    assert "/var/lib" not in report["audit_trail"]  # no paths in a report


# --------------------------------------------------------------------------- #
# The purge itself
# --------------------------------------------------------------------------- #


def _database(tables: list[str], rowcount: int = 3):
    """A cursor that lists ``tables`` and reports ``rowcount`` for each delete."""
    statements: list[tuple[str, object]] = []
    cursor = MagicMock()

    async def _execute(sql, params=None):
        statements.append((" ".join(sql.split()), params))

    cursor.execute = _execute
    cursor.fetchall = AsyncMock(return_value=[(name,) for name in tables])
    cursor.fetchone = AsyncMock(return_value=None)
    cursor.rowcount = rowcount

    @asynccontextmanager
    async def factory(*_a, **_k):
        yield cursor

    return statements, patch.object(purge_module, "get_async_cursor", factory)


async def test_the_checkpoint_history_table_is_erased_with_the_tenant(
    monkeypatch,
) -> None:
    _configure(monkeypatch)
    statements, database = _database(["agent_checkpoint_history", "interactions"])
    with (
        database,
        patch.object(
            purge_stores,
            "purge_tenant_stores",
            AsyncMock(return_value=purge_stores.TenantStoresPurge()),
        ),
    ):
        result = await purge_tenant_data("t1")

    assert result == {"agent_checkpoint_history": 3, "interactions": 3}
    deletes = [sql for sql, _ in statements if sql.startswith("DELETE")]
    # One bounded batch per statement, selected by physical address.
    assert any(
        sql.startswith('DELETE FROM "agent_checkpoint_history" WHERE tenant_id = %s')
        and "LIMIT %s" in sql
        for sql in deletes
    )


async def test_the_result_is_still_the_plain_map_and_carries_what_was_missed(
    monkeypatch,
) -> None:
    _configure(monkeypatch, checkpoint_backend="sqlite", privacy=True)
    _, database = _database(["interactions"])
    with (
        database,
        patch.object(
            purge_stores,
            "purge_tenant_stores",
            AsyncMock(return_value=purge_stores.TenantStoresPurge()),
        ),
    ):
        result = await purge_tenant_data("t1")

    assert isinstance(result, TenantPurgeResult) and isinstance(result, dict)
    assert json.loads(json.dumps(result)) == {"interactions": 3}
    assert set(result.unreachable) == {
        "checkpoints_sqlite",
        "consent_log",
        "dsr_requests",
    }
    assert result.to_dict() == {
        "deleted": {"interactions": 3},
        "unreachable": dict(result.unreachable),
    }


async def test_a_blocked_purge_carries_the_unreached_stores_too(monkeypatch) -> None:
    _configure(monkeypatch, checkpoint_backend="sqlite")
    _, database = _database([])
    failed = purge_stores.TenantStoresPurge(errors={"vectorstore": "down"})
    with (
        database,
        patch.object(
            purge_stores, "purge_tenant_stores", AsyncMock(return_value=failed)
        ),
        pytest.raises(TenantPurgeBlockedError) as info,
    ):
        await purge_tenant_data("t1")
    assert "checkpoints_sqlite" in info.value.unreachable


async def test_include_stores_false_still_reports_what_it_never_reads(
    monkeypatch,
) -> None:
    _configure(monkeypatch, checkpoint_backend="memory")
    _, database = _database([])
    with database:
        result = await purge_tenant_data("t1", include_stores=False)
    assert "checkpoints_memory" in result.unreachable


async def test_a_report_that_cannot_be_made_never_stops_the_erasure(
    monkeypatch,
) -> None:
    def _boom() -> dict[str, str]:
        raise RuntimeError("settings unreadable")

    monkeypatch.setattr(purge_stores, "unreachable_stores", _boom)
    _, database = _database(["interactions"])
    with database:
        result = await purge_tenant_data("t1", include_stores=False)
    assert result == {"interactions": 3}
    assert list(result.unreachable) == ["unknown"]
