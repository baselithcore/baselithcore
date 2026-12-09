"""Reads that tolerate replica lag are routed to the read replica; nothing else is.

``get_async_read_connection`` existed and nothing called it, so ``DB_REPLICA_URL``
bought nothing. ``get_async_cursor(read_only=True)`` is the one-word way to opt a
read in, and these tests pin who has: the operator listings and dashboards, never
a write, a claim, an erasure's lookup or an approval.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest

from baselith.core.db import connection as conn

pytestmark = [pytest.mark.unit]

ROOT = Path(conn.__file__).resolve().parents[1]  # baselith/core


class _Cursor:
    pass


class _Connection:
    def __init__(self, role: str, log: list[str]) -> None:
        self._role = role
        self._log = log

    @asynccontextmanager
    async def cursor(self, **_kw: Any):
        self._log.append(self._role)
        yield _Cursor()


@pytest.fixture
def pools(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    log: list[str] = []

    @asynccontextmanager
    async def primary():
        yield _Connection("primary", log)

    @asynccontextmanager
    async def replica():
        yield _Connection("replica", log)

    monkeypatch.setattr(conn, "get_async_connection", primary)
    monkeypatch.setattr(conn, "get_async_read_connection", replica)
    return log


async def test_a_plain_cursor_is_always_the_primary(pools: list[str]) -> None:
    async with conn.get_async_cursor():
        pass
    assert pools == ["primary"]


async def test_a_read_only_cursor_asks_for_the_replica_pool(pools: list[str]) -> None:
    async with conn.get_async_cursor(read_only=True):
        pass
    assert pools == ["replica"]


async def test_the_read_accessor_is_the_primary_when_no_replica_is_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No ``DB_REPLICA_URL``: ``read_only=True`` changes nothing at all."""
    monkeypatch.setattr(conn, "DB_REPLICA_CONNINFO", None)
    used: list[str] = []

    @asynccontextmanager
    async def primary():
        used.append("primary")
        yield _Connection("primary", used)

    monkeypatch.setattr(conn, "get_async_connection", primary)
    async with conn.get_async_cursor(read_only=True):
        pass
    assert used[0] == "primary"


def _sources_using_the_replica() -> set[str]:
    found: set[str] = set()
    for path in ROOT.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        if "read_only=True" in text or "get_async_read_connection()" in text:
            found.add(str(path.relative_to(ROOT)))
    return found


def test_only_lag_tolerant_reads_use_the_replica() -> None:
    """A new replica read is a decision; this list is where it is recorded."""
    assert _sources_using_the_replica() == {
        "db/connection.py",  # the accessors themselves
        "db/feedback.py",  # analytics aggregations
        "evaluation/online_store_postgres.py",  # online-eval dashboard listing
        "orchestration/checkpoint_postgres.py",  # list_runs (operator run listing)
        "privacy/postgres.py",  # subject-access export
        "webhooks/store_postgres.py",  # delivery listing
    }


@pytest.mark.parametrize(
    "module",
    [
        "orchestration/checkpoint_approvals.py",
        "orchestration/checkpoint_erasure.py",
        "orchestration/checkpoint_postgres_ops.py",
        "orchestration/recovery.py",
        "orchestration/idempotency_postgres.py",
        "webhooks/outbox_postgres.py",
        "a2a/task_store_postgres.py",
    ],
)
def test_decisions_claims_and_erasure_never_read_a_replica(module: str) -> None:
    text = (ROOT / module).read_text(encoding="utf-8")
    assert "read_only" not in text and "read_connection" not in text
