"""PostgreSQL store for user memories.

``user_memories`` holds one row per fact and ``user_memory_settings`` the
switches: the row with an empty ``user_id`` is the tenant's, the others are the
users'. Both tables are created by migration ``020_user_memories`` and by
nothing else, and carry the tenant row-level-security policy. Every statement
names the tenant as well, so isolation does not rest on the policy alone.

The switches are read by the same statement that reads or writes the memories:
one round trip per request, and nothing cached that could outlive a "no".
"""

from __future__ import annotations

import time
from collections.abc import AsyncIterator, Collection, Sequence
from contextlib import asynccontextmanager
from typing import Any

from baselith.core.context import get_current_tenant_id
from baselith.core.db.batched_delete import delete_in_batches
from baselith.core.db.connection import get_async_cursor
from baselith.core.services.user_memory.store import content_key
from baselith.core.services.user_memory.types import (
    CUTOFF_KEPT_SECONDS,
    MemoryStatus,
    UserMemory,
)

__all__ = ["PostgresUserMemoryStore"]

_STATUS = """
SELECT COALESCE(bool_or(enabled) FILTER (WHERE user_id = ''), false),
       COALESCE(bool_or(NOT enabled) FILTER (WHERE user_id <> ''), false),
       COALESCE(bool_or(restricted) FILTER (WHERE user_id <> ''), false)
FROM user_memory_settings
WHERE tenant_id = %s AND user_id IN ('', %s)
"""

_SET = """
INSERT INTO user_memory_settings (tenant_id, user_id, enabled, updated_by, updated_at)
VALUES (%s, %s, %s, %s, EXTRACT(EPOCH FROM clock_timestamp()))
ON CONFLICT (tenant_id, user_id) DO UPDATE SET
    enabled = EXCLUDED.enabled,
    updated_by = EXCLUDED.updated_by,
    updated_at = EXCLUDED.updated_at
"""

_RESTRICT = """
INSERT INTO user_memory_settings (tenant_id, user_id, enabled, restricted, updated_at)
VALUES (%s, %s, true, %s, EXTRACT(EPOCH FROM clock_timestamp()))
ON CONFLICT (tenant_id, user_id) DO UPDATE SET
    restricted = EXCLUDED.restricted,
    updated_at = EXCLUDED.updated_at
"""

_LIST = """
SELECT id, topic, content, created_at, updated_at, conversation_id
FROM user_memories
WHERE tenant_id = %s AND user_id = %s AND updated_at >= %s
ORDER BY updated_at DESC, id DESC
"""

_RECALL = """
SELECT m.id, m.topic, m.content, m.created_at, m.updated_at, m.conversation_id
FROM user_memories AS m
WHERE m.tenant_id = %s AND m.user_id = %s AND m.updated_at >= %s
  AND EXISTS (SELECT 1 FROM user_memory_settings AS s
              WHERE s.tenant_id = m.tenant_id AND s.user_id = '' AND s.enabled)
  AND NOT EXISTS (SELECT 1 FROM user_memory_settings AS s
                  WHERE s.tenant_id = m.tenant_id AND s.user_id = m.user_id
                    AND (NOT s.enabled OR s.restricted))
ORDER BY m.updated_at DESC, m.id DESC
LIMIT %s
"""

# Everything that writes for one user takes this lock first, so a deletion and a
# switch never overlap a message being saved: they see its rows, or it sees them.
_LOCK_USER = """
SELECT pg_advisory_xact_lock(hashtextextended('user_memory' || chr(31) || %s, 0))
"""

_SWITCHES = """
SELECT user_id, enabled AND NOT restricted, cleared_at FROM user_memory_settings
WHERE tenant_id = %s AND user_id IN ('', %s)
"""

# "Delete all" also reaches the message being read at that moment: what was said
# before this instant is not saved afterwards.
_MARK_CLEARED = """
INSERT INTO user_memory_settings
    (tenant_id, user_id, enabled, updated_by, updated_at, cleared_at)
VALUES (%s, %s, true, %s, EXTRACT(EPOCH FROM clock_timestamp()), %s)
ON CONFLICT (tenant_id, user_id) DO UPDATE SET cleared_at = EXCLUDED.cleared_at
"""

_UPSERT = """
INSERT INTO user_memories
    (id, tenant_id, user_id, topic, content, content_key, conversation_id,
     created_at, updated_at)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
ON CONFLICT (tenant_id, user_id, content_key) DO UPDATE SET
    topic = EXCLUDED.topic,
    content = EXCLUDED.content,
    conversation_id = EXCLUDED.conversation_id,
    updated_at = EXCLUDED.updated_at
"""

_REMOVE = """
DELETE FROM user_memories
WHERE tenant_id = %s AND user_id = %s AND id = ANY(%s)
"""

_TRIM = """
DELETE FROM user_memories
WHERE tenant_id = %s AND user_id = %s AND id IN (
    SELECT id FROM user_memories
    WHERE tenant_id = %s AND user_id = %s
    ORDER BY updated_at DESC, id DESC
    OFFSET %s
)
"""

_CLEAR = "DELETE FROM user_memories WHERE tenant_id = %s AND user_id = %s"

# What an erasure leaves of a user's row when nothing is being learned: the pause
# if there is one, else no row. The two statements cover the two cases.
_DROP_UNPAUSED = """
DELETE FROM user_memory_settings
WHERE tenant_id = %s AND user_id = %s AND enabled
"""
_KEEP_ONLY_PAUSE = """
UPDATE user_memory_settings
SET restricted = false, updated_by = NULL, cleared_at = NULL,
    updated_at = EXTRACT(EPOCH FROM clock_timestamp())
WHERE tenant_id = %s AND user_id = %s
"""

# While memories are learned an erasure also leaves the moment it happened:
# deleting the row would let a message being read at that moment be saved after
# it. ``enabled`` is not touched on a row that exists: a person who said no and
# then asks for deletion has not said yes.
_ERASE_SWITCHES = """
INSERT INTO user_memory_settings
    (tenant_id, user_id, enabled, updated_at, cleared_at)
VALUES (%s, %s, true, EXTRACT(EPOCH FROM clock_timestamp()), %s)
ON CONFLICT (tenant_id, user_id) DO UPDATE SET
    restricted = false,
    updated_by = NULL,
    updated_at = EXCLUDED.updated_at,
    cleared_at = EXCLUDED.cleared_at
"""

# A user's row that says what no row says. The conditions are on the row itself,
# so one switched meanwhile is checked again and kept.
_DROP_IDLE_SETTINGS = """
DELETE FROM user_memory_settings
WHERE user_id <> '' AND enabled AND NOT restricted
  AND COALESCE(cleared_at, 0) < %s
"""

# One bounded batch per statement; the batch size is the final ``LIMIT %s``.
_PURGE = """
DELETE FROM user_memories WHERE id IN (
    SELECT id FROM user_memories
    WHERE updated_at < EXTRACT(EPOCH FROM now())::float8 - %s
      AND NOT (tenant_id || chr(31) || user_id = ANY(%s))
    LIMIT %s
)
"""


def _memory(row: Any) -> UserMemory:
    return UserMemory(
        id=row[0],
        topic=row[1],
        content=row[2],
        created_at=float(row[3]),
        updated_at=float(row[4]),
        conversation_id=row[5],
    )


@asynccontextmanager
async def _locked(tenant: str, user_id: str) -> AsyncIterator[Any]:
    """A cursor in one transaction that holds the user's write lock.

    Refuses an empty ``user_id``: in the settings that row is the tenant's switch.

    The pool is autocommit: without the transaction each statement would stand
    alone and the lock would be released at once.
    """
    if not user_id:
        raise ValueError("an empty user id would name the tenant's own switch")
    async with get_async_cursor() as cur, cur.connection.transaction():
        await cur.execute(_LOCK_USER, (f"{tenant}\x1f{user_id}",))
        yield cur


class PostgresUserMemoryStore:
    """Durable, tenant-scoped user memories (see module docstring)."""

    async def status(self, user_id: str) -> MemoryStatus:
        async with get_async_cursor() as cur:
            await cur.execute(_STATUS, (get_current_tenant_id(), user_id))
            row = await cur.fetchone()
        return MemoryStatus(*map(bool, row)) if row else MemoryStatus()

    async def set_tenant_enabled(self, enabled: bool, *, by: str) -> None:
        async with get_async_cursor() as cur:
            await cur.execute(_SET, (get_current_tenant_id(), "", enabled, by))

    async def set_paused(self, user_id: str, paused: bool) -> None:
        tenant = get_current_tenant_id()
        async with _locked(tenant, user_id) as cur:
            await cur.execute(_SET, (tenant, user_id, not paused, user_id))

    async def set_restricted(self, user_id: str, restricted: bool) -> None:
        tenant = get_current_tenant_id()
        async with _locked(tenant, user_id) as cur:
            await cur.execute(_RESTRICT, (tenant, user_id, restricted))

    async def list_for(self, user_id: str, *, since: float) -> list[UserMemory]:
        async with get_async_cursor() as cur:
            await cur.execute(_LIST, (get_current_tenant_id(), user_id, since))
            return [_memory(row) for row in await cur.fetchall()]

    async def recall(
        self, user_id: str, *, since: float, limit: int
    ) -> list[UserMemory]:
        async with get_async_cursor() as cur:
            await cur.execute(_RECALL, (get_current_tenant_id(), user_id, since, limit))
            return [_memory(row) for row in await cur.fetchall()]

    async def save(
        self,
        user_id: str,
        memories: Sequence[UserMemory],
        *,
        remove: Collection[str] = (),
        keep: int | None = None,
    ) -> int:
        tenant = get_current_tenant_id()
        async with _locked(tenant, user_id) as cur:
            await cur.execute(_SWITCHES, (tenant, user_id))
            rows = {row[0]: row for row in await cur.fetchall()}
            own = rows.get(user_id)
            if "" not in rows or not rows[""][1] or (own is not None and not own[1]):
                return 0
            cleared_at = own[2] if own is not None else None
            if cleared_at is not None:
                memories = [m for m in memories if m.updated_at > cleared_at]
            if remove:
                await cur.execute(_REMOVE, (tenant, user_id, list(remove)))
            for memory in memories:
                await cur.execute(
                    _UPSERT,
                    (
                        memory.id,
                        tenant,
                        user_id,
                        memory.topic,
                        memory.content,
                        content_key(memory.content),
                        memory.conversation_id,
                        memory.created_at,
                        memory.updated_at,
                    ),
                )
            if keep is not None:
                await cur.execute(_TRIM, (tenant, user_id, tenant, user_id, keep))
        return len(memories)

    async def delete(self, user_id: str, memory_id: str) -> bool:
        async with get_async_cursor() as cur:
            await cur.execute(_REMOVE, (get_current_tenant_id(), user_id, [memory_id]))
            return bool(cur.rowcount)

    async def clear(self, user_id: str) -> int:
        tenant = get_current_tenant_id()
        async with _locked(tenant, user_id) as cur:
            await cur.execute(_CLEAR, (tenant, user_id))
            removed = max(int(cur.rowcount), 0)
            await cur.execute(_MARK_CLEARED, (tenant, user_id, user_id, time.time()))
        return removed

    async def erase(self, user_id: str, *, cutoff: bool = True) -> int:
        tenant = get_current_tenant_id()
        async with _locked(tenant, user_id) as cur:
            await cur.execute(_CLEAR, (tenant, user_id))
            removed = max(int(cur.rowcount), 0)
            if cutoff:
                await cur.execute(_ERASE_SWITCHES, (tenant, user_id, time.time()))
            else:
                await cur.execute(_DROP_UNPAUSED, (tenant, user_id))
                await cur.execute(_KEEP_ONLY_PAUSE, (tenant, user_id))
        return removed

    async def purge(
        self, older_than_seconds: float, *, held: Collection[tuple[str, str]] = ()
    ) -> int:
        from baselith.core.db.connection import system_tenant_scope

        keys = [f"{tenant}\x1f{user}" for tenant, user in held]
        with system_tenant_scope():
            async with get_async_cursor() as cur:
                await cur.execute(
                    _DROP_IDLE_SETTINGS, (time.time() - CUTOFF_KEPT_SECONDS,)
                )
            return await delete_in_batches(
                _PURGE, (older_than_seconds, keys), cursor_factory=get_async_cursor
            )
