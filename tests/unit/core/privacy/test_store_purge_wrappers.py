"""The retention entry points of the A2A, outbox and webhook stores, with a fake cursor.

The statements themselves are executed against the real schema in
``tests/integration/test_runtime_retention_sql.py``; these pin what each wrapper
hands to ``delete_in_batches``: the right statement, the cutoff, the maintenance
identity and the batch bound.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import patch

import pytest

from baselith.core.context import get_current_tenant_id

pytestmark = [pytest.mark.unit]


class _Cursor:
    def __init__(
        self, rowcounts: list[int], seen: list[tuple[str, tuple[Any, ...], str]]
    ):
        self._rowcounts = rowcounts
        self._seen = seen
        self.rowcount = 0

    async def execute(self, sql: str, params: tuple[Any, ...]) -> None:
        self._seen.append((" ".join(sql.split()), params, get_current_tenant_id()))
        self.rowcount = self._rowcounts.pop(0)


def _fake(rowcounts: list[int]):
    seen: list[tuple[str, tuple[Any, ...], str]] = []

    @asynccontextmanager
    async def _ctx(*_a: Any, **_k: Any):
        yield _Cursor(rowcounts, seen)

    return _ctx, seen


async def test_a2a_purge_terminal_uses_the_system_identity_and_a_cutoff() -> None:
    from baselith.core.a2a.task_store_postgres import PostgresTaskStore

    ctx, seen = _fake([5000, 3])
    with patch("baselith.core.a2a.task_store_postgres.get_async_cursor", ctx):
        removed = await PostgresTaskStore().purge_terminal(86_400.0, now=1_000_000.0)

    assert removed == 5003
    assert [tenant for _, _, tenant in seen] == ["system", "system"]
    sql, params, _ = seen[0]
    assert "DELETE FROM a2a_tasks" in sql and "'completed', 'canceled', 'failed'" in sql
    assert params == (1_000_000.0 - 86_400.0, [], 5000)


async def test_outbox_purge_dead_deletes_only_dead_entries_as_the_system_tenant() -> (
    None
):
    from baselith.core.webhooks.outbox_postgres import PostgresOutbox

    ctx, seen = _fake([2])
    with patch("baselith.core.webhooks.outbox_postgres.get_async_cursor", ctx):
        removed = await PostgresOutbox().purge_dead(7 * 86_400.0)

    assert removed == 2
    sql, params, tenant = seen[0]
    assert "status = 'dead'" in sql and tenant == "system"
    assert params == (7 * 86_400.0, [], 5000)


async def test_delivery_purge_keeps_unfinished_deliveries_only_when_asked() -> None:
    from baselith.core.webhooks.store_postgres import PostgresWebhookStore

    ctx, seen = _fake([0, 0])
    with patch("baselith.core.webhooks.store_postgres.get_async_cursor", ctx):
        store = PostgresWebhookStore()
        await store.purge_deliveries_before(10.0)
        await store.purge_deliveries_before(10.0, finished_only=True)

    everything, finished = seen[0][0], seen[1][0]
    assert "status IN" not in everything
    assert "status IN ('success', 'failed')" in finished
    assert seen[0][1] == seen[1][1] == (10.0, [], 5000)
