"""Retention and tenant purge beside a destruction hold, on a migrated PostgreSQL.

Runs only with ``BASELITH_TEST_REAL_DB=1`` (see ``test_runtime_retention_sql``).
The real entry points run against a throwaway database at head: what has to be
shown is which rows are left, and a mocked cursor cannot say that.

``anna`` of ``uni-a`` is under a hold. ``bruno`` is in the same tenant and is not;
``uni-b`` has an ``anna`` of its own and no hold. Every row is past the horizon.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from typing import Any

import pytest

from baselith.core.privacy import (
    DestructionHold,
    HoldQuery,
    HoldsUnavailableError,
    register_hold_source,
    unregister_hold_source,
)
from tests.integration.test_runtime_retention_sql import db  # noqa: F401

pytestmark = [pytest.mark.integration]

_DAY = 86_400
_HORIZON = 30 * _DAY
_OLD = "now() - interval '400 days'"
_USES_THE_POOL = (
    "baselith.core.privacy.postgres",
    "baselith.core.orchestration.checkpoint_postgres",
    "baselith.core.orchestration.idempotency_postgres",
    "baselith.core.a2a.task_store_postgres",
    "baselith.core.webhooks.outbox_postgres",
    "baselith.core.webhooks.store_postgres",
    "baselith.core.evaluation.online_store_postgres",
    "baselith.core.services.tenant.purge",
)


@pytest.fixture
async def database(db: Any, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:  # noqa: F811
    """The throwaway database, emptied, with every store connected to it."""
    import psycopg

    for table in (
        "feedback, interactions, chat_feedback, agent_checkpoint_history, "
        "agent_checkpoints, tool_invocations, a2a_tasks, webhook_outbox, "
        "webhook_deliveries, online_eval_results"
    ).split(", "):
        db.execute(f"DELETE FROM {table}")
    info = db.info
    conn = await psycopg.AsyncConnection.connect(
        host=info.host,
        port=info.port,
        user=info.user,
        password=info.password,
        dbname=info.dbname,
        autocommit=True,
    )

    @asynccontextmanager
    async def _cursor(**kwargs: Any) -> AsyncIterator[Any]:
        async with conn.cursor(**kwargs) as cursor:
            yield cursor

    for module in _USES_THE_POOL:
        monkeypatch.setattr(f"{module}.get_async_cursor", _cursor)
    yield db
    await conn.close()


@pytest.fixture
def hold() -> Iterator[None]:
    async def _source(query: HoldQuery) -> list[DestructionHold]:
        return [DestructionHold("h-1", "uni-a", "anna", "records.inspection")]

    register_hold_source("test", _source)
    yield
    unregister_hold_source("test")


@pytest.fixture
def unreadable_holds() -> Iterator[None]:
    async def _source(query: HoldQuery) -> list[DestructionHold]:
        raise ConnectionError("the register is down")

    register_hold_source("test", _source)
    yield
    unregister_hold_source("test")


def _interaction(conn: Any, tenant: str, user: str | None) -> None:
    key = uuid.uuid4()
    conn.execute(
        "INSERT INTO interactions (id, tenant_id, user_id, timestamp) "
        f"VALUES (%s, %s, %s, {_OLD})",
        (key, tenant, user),
    )
    conn.execute(
        "INSERT INTO feedback (id, tenant_id, interaction_id, score) "
        "VALUES (%s, %s, %s, 1)",
        (uuid.uuid4(), tenant, key),
    )


def _run(conn: Any, run_id: str, tenant: str, inputs: dict[str, Any]) -> None:
    conn.execute(
        "INSERT INTO agent_checkpoints (run_id, tenant_id, status, data, updated_at) "
        f"VALUES (%s, %s, 'completed', %s::jsonb, {_OLD})",
        (run_id, tenant, json.dumps({"inputs": inputs})),
    )
    conn.execute(
        "INSERT INTO agent_checkpoint_history (run_id, tenant_id, version, data) "
        "VALUES (%s, %s, 1, '{}'::jsonb)",
        (run_id, tenant),
    )
    _call(conn, run_id, tenant)


def _call(conn: Any, run_id: str, tenant: str) -> None:
    conn.execute(
        "INSERT INTO tool_invocations (key, run_id, tenant_id, tool, status, "
        f"created_at, updated_at) VALUES (%s, %s, %s, 't', 'completed', {_OLD}, {_OLD})",
        (f"call-{run_id}", run_id, tenant),
    )


def _seed_runs(conn: Any) -> None:
    _run(conn, "anna-signed-in", "uni-a", {"_principal": {"user_id": "anna"}})
    _run(conn, "anna-in-context", "uni-a", {"user_id": "anna"})
    # Started by a colleague, about the person held.
    _run(
        conn,
        "anna-and-bruno",
        "uni-a",
        {"_principal": {"user_id": "bruno"}, "user_id": "anna"},
    )
    _run(conn, "nobody", "uni-a", {})
    _run(conn, "bruno", "uni-a", {"_principal": {"user_id": "bruno"}, "user_id": ""})
    _run(conn, "elsewhere", "uni-b", {"user_id": "anna"})
    _call(conn, "run-already-gone", "uni-a")
    _call(conn, "gone-elsewhere", "uni-b")


_HELD_RUNS = {"anna-signed-in", "anna-in-context", "anna-and-bruno", "nobody"}


def _seed_unnamed(conn: Any) -> None:
    """One finished row per tenant in each table that names no person."""
    for tenant in ("uni-a", "uni-b"):
        conn.execute(
            "INSERT INTO a2a_tasks (task_id, tenant_id, status, data, updated_at) "
            "VALUES (%s, %s, 'completed', '{}'::jsonb, 1)",
            (tenant, tenant),
        )
        conn.execute(
            "INSERT INTO webhook_outbox (id, tenant_id, event_type, status, "
            "next_attempt_at, created_at) VALUES (%s, %s, 't', 'dead', 0, 1)",
            (tenant, tenant),
        )
        conn.execute(
            "INSERT INTO webhook_deliveries (id, tenant_id, endpoint_id, event_id, "
            "event_type, url, status, created_at) "
            "VALUES (%s, %s, 'e', 'ev', 't', 'https://x', 'success', 1)",
            (tenant, tenant),
        )
        conn.execute(
            "INSERT INTO online_eval_results (id, tenant_id, intent, source, score, "
            "quality, created_at) VALUES (%s, %s, 'qa', 'checks', 1.0, 'good', 1)",
            (tenant, tenant),
        )


_UNNAMED = ("a2a_tasks", "webhook_outbox", "webhook_deliveries", "online_eval_results")


def _values(conn: Any, column: str, table: str) -> set[Any]:
    return {r[0] for r in conn.execute(f"SELECT {column} FROM {table}").fetchall()}


def _rows(conn: Any, table: str) -> int:
    return int(conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0])


async def _sweep_runtime(monkeypatch: pytest.MonkeyPatch) -> Any:
    from baselith.core.a2a.task_store_postgres import PostgresTaskStore
    from baselith.core.config.retention import RetentionConfig
    from baselith.core.orchestration.checkpoint_postgres import PostgresCheckpointStore
    from baselith.core.orchestration.idempotency_postgres import PostgresToolLedger
    from baselith.core.privacy import runtime_retention as module
    from baselith.core.webhooks.outbox_postgres import PostgresOutbox
    from baselith.core.webhooks.store_postgres import PostgresWebhookStore

    for resolver, store in {
        "_checkpoint_store": PostgresCheckpointStore,
        "_tool_ledger": PostgresToolLedger,
        "_webhook_store": PostgresWebhookStore,
        "_outbox": PostgresOutbox,
        "_a2a_store": PostgresTaskStore,
    }.items():
        monkeypatch.setattr(module, resolver, store)
    monkeypatch.setattr(module, "_user_memory_days", lambda: 0)
    config = RetentionConfig(
        RETENTION_CHECKPOINT_DAYS=30,
        RETENTION_TOOL_LEDGER_DAYS=30,
        RETENTION_WEBHOOK_DELIVERY_DAYS=30,
        RETENTION_A2A_TASK_DAYS=30,
        RETENTION_WEBHOOK_OUTBOX_DAYS=30,
    )
    return await module.sweep_runtime_retention(config)


async def test_the_conversations_of_a_held_person_outlive_the_horizon(
    database: Any, hold: None
) -> None:
    from baselith.core.privacy import PostgresDataProvider

    for tenant, user in [
        ("uni-a", "anna"),
        ("uni-a", None),
        ("uni-a", "bruno"),
        ("uni-b", "anna"),
        ("uni-b", None),
    ]:
        _interaction(database, tenant, user)
    for tenant in ("uni-a", "uni-b", None):
        database.execute(
            "INSERT INTO chat_feedback (tenant_id, query, answer, feedback, timestamp) "
            f"VALUES (%s, 'q', 'a', 'positive', {_OLD})",
            (tenant,),
        )

    removed = await PostgresDataProvider().purge_expired(_HORIZON)

    left = database.execute("SELECT tenant_id, user_id FROM interactions").fetchall()
    assert set(left) == {("uni-a", "anna"), ("uni-a", None)}
    assert _rows(database, "feedback") == 2
    assert _values(database, "tenant_id", "chat_feedback") == {"uni-a"}
    assert removed == 3 + 3 + 2


async def test_the_runs_of_a_held_person_outlive_the_privacy_horizon(
    database: Any, hold: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from baselith.core.orchestration import ledger_factory
    from baselith.core.orchestration.checkpoint_postgres import PostgresCheckpointStore
    from baselith.core.orchestration.idempotency_postgres import PostgresToolLedger
    from baselith.core.privacy import run_state

    monkeypatch.setattr(run_state, "_checkpoint_store", PostgresCheckpointStore)
    monkeypatch.setattr(run_state, "_ledger_in_use", lambda: True)
    monkeypatch.setattr(ledger_factory, "get_tool_ledger", PostgresToolLedger)
    _seed_runs(database)

    removed = await run_state.RunStateDataProvider().purge_expired(_HORIZON)

    assert _values(database, "run_id", "agent_checkpoints") == _HELD_RUNS
    assert _values(database, "run_id", "agent_checkpoint_history") == _HELD_RUNS
    # The call whose run is gone could be anybody's in that tenant.
    assert _values(database, "run_id", "tool_invocations") == (
        _HELD_RUNS | {"run-already-gone"}
    )
    assert removed == 2 + 3


async def test_the_runtime_sweep_keeps_what_a_hold_covers(
    database: Any, hold: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from baselith.core.evaluation.online_store import purge_expired
    from baselith.core.evaluation.online_store_postgres import PostgresOnlineEvalStore

    _seed_runs(database)
    _seed_unnamed(database)

    report = await _sweep_runtime(monkeypatch)
    await purge_expired(PostgresOnlineEvalStore(), 30)

    assert report.complete
    assert _values(database, "run_id", "agent_checkpoints") == _HELD_RUNS
    assert _values(database, "run_id", "tool_invocations") == (
        _HELD_RUNS | {"run-already-gone"}
    )
    for table in _UNNAMED:
        assert _values(database, "tenant_id", table) == {"uni-a"}, table


async def test_everything_goes_once_the_hold_is_released(
    database: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from baselith.core.privacy import PostgresDataProvider

    _interaction(database, "uni-a", "anna")
    _seed_runs(database)
    _seed_unnamed(database)

    await PostgresDataProvider().purge_expired(_HORIZON)
    assert (await _sweep_runtime(monkeypatch)).complete

    for table in ("interactions", "agent_checkpoints", "tool_invocations", "a2a_tasks"):
        assert _rows(database, table) == 0, table


async def test_holds_that_cannot_be_read_stop_every_sweep(
    database: Any, unreadable_holds: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from baselith.core.evaluation.online_store import purge_expired
    from baselith.core.evaluation.online_store_postgres import PostgresOnlineEvalStore
    from baselith.core.privacy import PostgresDataProvider

    _interaction(database, "uni-b", "bruno")
    _seed_runs(database)
    _seed_unnamed(database)

    with pytest.raises(HoldsUnavailableError):
        await PostgresDataProvider().purge_expired(_HORIZON)
    report = await _sweep_runtime(monkeypatch)
    assert await purge_expired(PostgresOnlineEvalStore(), 30) == 0

    assert set(report.failed.values()) == {"HoldsUnavailableError"}
    assert len(report.failed) == 5 and not report.purged
    assert _rows(database, "interactions") == 1
    assert _rows(database, "agent_checkpoints") == 6
    assert _rows(database, "tool_invocations") == 8
    for table in _UNNAMED:
        assert _rows(database, table) == 2, table


async def test_a_tenant_with_a_hold_is_not_purged(database: Any, hold: None) -> None:
    from baselith.core.services.tenant import TenantPurgeHeldError, purge_tenant_data

    for tenant in ("uni-a", "uni-b"):
        _interaction(database, tenant, "bruno")

    with pytest.raises(TenantPurgeHeldError, match="h-1") as refused:
        await purge_tenant_data("uni-a", include_stores=False)

    assert refused.value.purged == {}
    assert {"interactions", "feedback"} <= set(refused.value.pending)
    assert _rows(database, "interactions") == _rows(database, "feedback") == 2

    # The neighbour has none.
    assert (await purge_tenant_data("uni-b", include_stores=False))["interactions"] == 1
    assert _values(database, "tenant_id", "interactions") == {"uni-a"}


async def test_a_tenant_is_not_purged_while_holds_cannot_be_read(
    database: Any, unreadable_holds: None
) -> None:
    from baselith.core.services.tenant import TenantPurgeHeldError, purge_tenant_data

    _interaction(database, "uni-b", "bruno")

    with pytest.raises(TenantPurgeHeldError, match="could not be read"):
        await purge_tenant_data("uni-b", include_stores=False)

    assert _rows(database, "interactions") == _rows(database, "feedback") == 1
