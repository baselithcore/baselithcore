"""A checkout cancelled while it binds its tenant never serves the next one wrong.

In the session scope the pool remembers on each connection which tenant it bound
last, so that an unchanged tenant costs no round trip. Cancelling a request while
``set_config`` runs can move the server to the new tenant before the caller learns
of it. The connection then goes back to the pool, and the next request must not
trust what was remembered: under row-level security it would read the rows of the
tenant whose request was cancelled.

A real server and the framework's own pool, one connection wide, so every request
inherits the connection the cancelled one left. The role is unprivileged, because
a superuser and a table owner are exempt from the policy. Everything lives in a
throwaway database::

    BASELITH_TEST_REAL_DB=1 python -m pytest tests/integration/test_rls_interrupted_binding.py

The configured user must be allowed to ``CREATE DATABASE`` and ``CREATE ROLE``.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import Iterator
from typing import Any

import pytest

from baselith.core.config import get_storage_config
from baselith.core.context import reset_tenant_context, set_tenant_context
from baselith.core.db import connection
from tests.integration.test_rls_tenant_isolation import _shipped_predicate

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.environ.get("BASELITH_TEST_REAL_DB", "").strip().lower()
        not in {"1", "true", "yes"},
        reason="set BASELITH_TEST_REAL_DB=1 to run against a real Postgres",
    ),
]

ROUNDS = 1200


def _conninfo(dbname: str | None = None, credentials: str | None = None) -> str:
    config = get_storage_config()
    who = credentials or f"{config.db_user}:{config.db_password.get_secret_value()}"
    where = f"{config.db_host}:{config.db_port}/{dbname or config.db_name}"
    return f"postgresql://{who}@{where}"


@pytest.fixture
def one_connection_pool(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The framework pool on a throwaway database, as an unprivileged role."""
    import psycopg

    name = f"bl_rls_{uuid.uuid4().hex[:12]}"  # the database and the role
    try:
        admin = psycopg.connect(_conninfo(), autocommit=True, connect_timeout=3)
    except psycopg.OperationalError as exc:
        pytest.skip(f"PostgreSQL not reachable: {exc}")
    with admin:
        admin.execute(f"CREATE DATABASE {name}")
        admin.execute(
            f"CREATE ROLE {name} LOGIN PASSWORD 'x' "
            "NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE"
        )
        try:
            with psycopg.connect(_conninfo(name), autocommit=True) as owner:
                owner.execute("CREATE TABLE notes (tenant_id TEXT NOT NULL)")
                owner.execute("INSERT INTO notes VALUES ('t1'), ('t2')")
                owner.execute("ALTER TABLE notes ENABLE ROW LEVEL SECURITY")
                owner.execute(
                    f"CREATE POLICY tenant_isolation ON notes USING {_shipped_predicate()}"
                )
                owner.execute(f"GRANT SELECT ON notes TO {name}")
            for attribute, value in {
                "DB_CONNINFO": _conninfo(name, f"{name}:x"),
                "DB_POOL_MIN_SIZE": 1,
                "DB_POOL_MAX_SIZE": 1,
                "DB_RLS_ENABLED": True,
                "DB_RLS_TENANT_SCOPE": "session",
                "_ASYNC_POOL": None,
                "_ASYNC_POOL_OPENED": False,
            }.items():
                monkeypatch.setattr(connection, attribute, value)
            yield
        finally:
            admin.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
            admin.execute(f"DROP ROLE IF EXISTS {name}")


async def _read(tenant: str) -> tuple[list[str], int]:
    """Every row the policy lets ``tenant`` see, and the backend that served it."""
    token = set_tenant_context(tenant)
    try:
        async with connection.get_async_cursor() as cur:
            await cur.execute("SELECT tenant_id, pg_backend_pid() FROM notes")
            rows = await cur.fetchall()
    finally:
        reset_tenant_context(token)
    return [row[0] for row in rows], rows[0][1] if rows else 0


async def test_a_cancelled_checkout_never_leaves_its_tenant_to_the_next(
    one_connection_pool: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    binding = asyncio.Event()  # set while a tenant is being bound
    bind = connection._async_apply_tenant

    async def _observed(conn: Any) -> None:
        binding.set()
        await bind(conn)
        binding.clear()

    monkeypatch.setattr(connection, "_async_apply_tenant", _observed)
    interrupted = 0
    backends: set[int] = set()
    wrong: list[tuple[int, list[str]]] = []
    try:
        await _read("t1")
        for turn in range(ROUNDS):
            other = asyncio.create_task(_read("t2"))
            await binding.wait()
            if turn % 2:
                await asyncio.sleep(0)  # half of them one step further in
            interrupted += binding.is_set()
            other.cancel()
            await asyncio.gather(other, return_exceptions=True)
            binding.clear()
            seen, backend = await _read("t1")
            backends.add(backend)
            if seen != ["t1"]:
                wrong.append((turn, seen))
    finally:
        await connection.close_async_pool()

    assert not wrong, f"{len(wrong)} of {ROUNDS} reads as t1 went wrong: {wrong[:3]}"
    # And it was put to the test: cancelled while binding, on a reused connection.
    assert interrupted > 1000
    assert len(backends) < 10
