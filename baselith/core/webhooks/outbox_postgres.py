"""Postgres-backed :class:`~baselith.core.webhooks.outbox.OutboxStore`.

Schema ownership: ``webhook_outbox`` is created by
``baselith/core/db/migrations/versions/016_webhook_outbox.py`` and by nothing
else; this module runs no DDL. Rows are tenant-scoped under the same
row-level-security policy as the other webhook tables.

Claiming uses ``FOR UPDATE SKIP LOCKED`` plus a lease, so any number of relays
(every API replica) drain the same table without delivering a row twice at the
same time. Every "is it due / is the lease over" test runs on the database
clock, so clock skew between replicas cannot hand a live lease to a second
relay.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

from psycopg.rows import dict_row

from baselith.core.db.batched_delete import delete_in_batches
from baselith.core.db.connection import get_async_cursor, system_tenant_scope
from baselith.core.webhooks.outbox import OutboxEntry, OutboxState

__all__ = ["PostgresOutbox"]

# Every clock read below is the database's own, in epoch seconds, spelled out
# in each statement: the SQL is static text, never assembled from parts. A value
# that is *written* reads ``clock_timestamp()``; a value a ``WHERE`` *compares
# against* reads ``now()``. Both are the database clock, a statement apart at
# most, but ``clock_timestamp()`` is volatile: the planner must call it again
# for every row, so a comparison against it can never use an index and the
# claim becomes a scan of the whole queue whenever nothing is due.
_INSERT = """
INSERT INTO webhook_outbox
    (id, tenant_id, event_type, payload, status, attempts, next_attempt_at, created_at)
VALUES (%s, %s, %s, %s::jsonb, 'pending', 0,
        EXTRACT(EPOCH FROM clock_timestamp()), %s)
ON CONFLICT (id) DO NOTHING
"""

_CLAIM = """
WITH due AS (
    SELECT id FROM webhook_outbox
    WHERE status = 'pending'
      AND next_attempt_at <= EXTRACT(EPOCH FROM now())::float8
      AND (locked_until IS NULL
           OR locked_until <= EXTRACT(EPOCH FROM now())::float8)
    ORDER BY next_attempt_at
    LIMIT %s
    FOR UPDATE SKIP LOCKED
)
UPDATE webhook_outbox AS o
SET locked_until = EXTRACT(EPOCH FROM clock_timestamp()) + %s,
    attempts = o.attempts + 1
FROM due
WHERE o.id = due.id
RETURNING o.id, o.tenant_id, o.event_type, o.payload, o.attempts, o.created_at,
          o.last_error
"""

_FAIL = """
UPDATE webhook_outbox
SET locked_until = NULL, last_error = %s,
    next_attempt_at = EXTRACT(EPOCH FROM clock_timestamp()) + %s
WHERE id = %s
"""

# Retention (``RETENTION_WEBHOOK_OUTBOX_DAYS``): dead-lettered entries only. A
# delivered entry is deleted on delivery and a ``pending`` one is work still to
# do, so neither can match. One bounded batch per statement (the batch size is the
# final ``LIMIT %s``), on the database clock like every other time test here.
_PURGE_DEAD = """
DELETE FROM webhook_outbox WHERE id IN (
    SELECT id FROM webhook_outbox
    WHERE status = 'dead'
      AND created_at < EXTRACT(EPOCH FROM now())::float8 - %s
      AND NOT (tenant_id || chr(31) = ANY(%s))
    LIMIT %s
)
"""

# One literal per state: with ``status = %s`` the server may plan without the value
# and then cannot use the partial index that covers it (``ix_webhook_outbox_due``,
# ``ix_webhook_outbox_dead``), so the gauge would read the whole table.
_COUNT = {
    OutboxState.PENDING: (
        "SELECT COUNT(*) FROM webhook_outbox WHERE status = 'pending'"
    ),
    OutboxState.DEAD: "SELECT COUNT(*) FROM webhook_outbox WHERE status = 'dead'",
}


class PostgresOutbox:
    """Durable outbox rows in ``webhook_outbox``."""

    async def enqueue(self, entry: OutboxEntry, cur: Any | None = None) -> None:
        params = (
            entry.id,
            entry.tenant_id,
            entry.event_type,
            json.dumps(entry.data),
            entry.created_at,
        )
        if cur is not None:
            # The caller's transaction: nothing is committed here.
            await cur.execute(_INSERT, params)
            return
        from baselith.core.context import reset_tenant_context, set_tenant_context

        # The row's tenant decides the RLS check, not whichever tenant the
        # calling task happens to have bound.
        token = set_tenant_context(entry.tenant_id)
        try:
            async with get_async_cursor() as own:
                await own.execute(_INSERT, params)
        finally:
            reset_tenant_context(token)

    async def claim(self, limit: int, lease_seconds: float) -> list[OutboxEntry]:
        async with get_async_cursor(row_factory=dict_row) as cur:
            await cur.execute(_CLAIM, (max(limit, 0), lease_seconds))
            rows = await cur.fetchall()
        return [
            OutboxEntry(
                id=row["id"],
                tenant_id=row["tenant_id"],
                event_type=row["event_type"],
                data=(row["payload"] or {}),
                created_at=row["created_at"],
                attempts=row["attempts"],
                last_error=row["last_error"],
            )
            for row in rows
        ]

    async def complete(self, entry_id: str) -> None:
        async with get_async_cursor() as cur:
            await cur.execute("DELETE FROM webhook_outbox WHERE id = %s", (entry_id,))

    async def fail(self, entry_id: str, error: str, retry_in: float) -> None:
        async with get_async_cursor() as cur:
            await cur.execute(_FAIL, (error[:1000], max(retry_in, 0.0), entry_id))

    async def bury(self, entry_id: str, error: str) -> None:
        async with get_async_cursor() as cur:
            await cur.execute(
                "UPDATE webhook_outbox SET status = 'dead', locked_until = NULL, "
                "last_error = %s WHERE id = %s",
                (error[:1000], entry_id),
            )

    async def count(self, state: OutboxState = OutboxState.PENDING) -> int:
        async with get_async_cursor() as cur:
            await cur.execute(_COUNT[state])
            row = await cur.fetchone()
        return int(row[0]) if row else 0

    async def purge_dead(
        self, older_than_seconds: float, *, held: Sequence[str] = ()
    ) -> int:
        """Delete dead-lettered entries created more than ``older_than_seconds`` ago.

        Bounded batches (``RETENTION_DELETE_BATCH_ROWS``), one commit each, as
        the ``system`` maintenance identity: retention spans tenants.

        The rows of a tenant named in ``held`` (the keys under a destruction hold,
        :func:`~baselith.core.privacy.holds.held_keys`) are kept: none says whom
        it is about.

        Returns:
            The number of entries deleted.
        """
        with system_tenant_scope():
            return await delete_in_batches(
                _PURGE_DEAD,
                (older_than_seconds, list(held)),
                cursor_factory=get_async_cursor,
            )
