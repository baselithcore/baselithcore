"""Integration test: the Postgres user-memory store against a real server.

Runs only with the real-database opt-in::

    docker compose up -d postgres
    BASELITH_TEST_REAL_DB=1 python -m pytest tests/integration/test_user_memory_store_postgres.py

The tables are created by running ``upgrade()`` of migration 020 itself, so a
column renamed there and not in the store fails here.
"""

from __future__ import annotations

import asyncio
import importlib.util
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from baselith.core.services.user_memory.types import MemoryStatus
from tests.integration.test_tool_ledger_postgres import (
    _conninfo,
    _pg_available,
    _real_cursor_factory,
    _real_db_enabled,
)
from tests.unit.core.services.user_memory.store_contract import (
    UserMemoryStoreContract,
    bound_tenant,  # noqa: F401
    memory,
    texts,
)

pytestmark = [pytest.mark.integration]

MODULE = "baselith.core.services.user_memory.store_postgres"
MIGRATION = (
    Path(__file__).resolve().parents[2]
    / "baselith/core/db/migrations/versions/020_user_memories.py"
)


class _Op:
    def __init__(self, cur: Any) -> None:
        self._cur = cur

    def execute(self, sql: str) -> None:
        self._cur.execute(sql)


@pytest.fixture
def schema() -> Iterator[None]:
    if not _real_db_enabled():
        pytest.skip("set BASELITH_TEST_REAL_DB=1 to run against a real Postgres")
    if not _pg_available():
        pytest.skip("PostgreSQL not reachable (docker compose up -d postgres)")

    import psycopg

    spec = importlib.util.spec_from_file_location("mig_020", MIGRATION)
    assert spec is not None and spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    with psycopg.connect(_conninfo(), autocommit=True) as conn, conn.cursor() as cur:
        migration.op = _Op(cur)
        migration.upgrade()
    yield
    with psycopg.connect(_conninfo(), autocommit=True) as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM user_memories WHERE tenant_id LIKE 'itest-%'")
        cur.execute("DELETE FROM user_memory_settings WHERE tenant_id LIKE 'itest-%'")


class TestPostgresStore(UserMemoryStoreContract):
    @pytest.fixture
    def store(self, monkeypatch, schema) -> Any:
        from baselith.core.services.user_memory.store_postgres import (
            PostgresUserMemoryStore,
        )

        monkeypatch.setattr(f"{MODULE}.get_async_cursor", _real_cursor_factory())
        return PostgresUserMemoryStore()

    @pytest.fixture
    async def acme(self, bound_tenant, store) -> str:  # noqa: F811
        await store.set_tenant_enabled(True, by="admin")
        return bound_tenant

    async def test_two_replicas_learning_the_same_fact_store_it_once(self, store, acme):
        await asyncio.gather(
            *(store.save("ann", [memory("Same fact.")], keep=5) for _ in range(8))
        )
        assert texts(await store.list_for("ann", since=0.0)) == ["Same fact."]

    @pytest.mark.parametrize("deletion", ["clear", "erase"])
    async def test_a_deletion_waits_for_the_save_it_races_with(
        self, store, acme, deletion
    ):
        """Whatever the interleaving, nothing said before a deletion survives it."""
        for _ in range(10):
            said = time.time()
            facts = [memory(f"f{i}", at=said) for i in range(20)]
            await asyncio.gather(
                store.save("ann", facts), getattr(store, deletion)("ann")
            )
            assert await store.list_for("ann", since=0.0) == []

    async def test_no_user_id_reaches_the_tenants_own_switch(self, store, acme):
        for write in (
            store.set_paused("", True),
            store.set_restricted("", True),
            store.clear(""),
            store.erase(""),
        ):
            with pytest.raises(ValueError, match="empty user id"):
                await write
        assert await store.status("ann") == MemoryStatus(True)
