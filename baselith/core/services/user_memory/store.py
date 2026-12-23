"""Where user memories and the switches that govern them are kept.

:class:`UserMemoryStore` is the boundary. Every method acts inside the bound
tenant and, except the retention purge, for one user: no method takes a memory
id without its owner.
"""

from __future__ import annotations

import hashlib
import time
from collections.abc import Collection, Sequence
from dataclasses import replace
from typing import Protocol
from uuid import uuid4

from baselith.core.context import get_current_tenant_id
from baselith.core.services.user_memory.extraction import NewFact
from baselith.core.services.user_memory.sensitive import fold
from baselith.core.services.user_memory.types import (
    CUTOFF_KEPT_SECONDS,
    MemoryStatus,
    UserMemory,
)

__all__ = [
    "InMemoryUserMemoryStore",
    "UserMemoryStore",
    "build_store",
    "content_key",
    "new_memory",
]


def content_key(content: str) -> str:
    """The key two statements of the same fact share (case, accents, spacing)."""
    return hashlib.sha256(fold(content).rstrip(".!").encode()).hexdigest()


def new_memory(fact: NewFact, conversation_id: str | None, now: float) -> UserMemory:
    """The memory a new fact becomes."""
    return UserMemory(
        id=uuid4().hex,
        topic=fact.topic,
        content=fact.content,
        created_at=now,
        updated_at=now,
        conversation_id=conversation_id,
    )


class UserMemoryStore(Protocol):
    """Persistence boundary for user memories."""

    async def status(self, user_id: str) -> MemoryStatus:
        """Every switch, as it is for ``user_id``."""
        ...

    async def set_tenant_enabled(self, enabled: bool, *, by: str) -> None:
        """Switch the feature for the bound tenant."""
        ...

    async def set_paused(self, user_id: str, paused: bool) -> None:
        """Switch the feature for one user, as they asked."""
        ...

    async def set_restricted(self, user_id: str, restricted: bool) -> None:
        """Restrict the use of one user's memories, or lift it; not their pause."""
        ...

    async def list_for(self, user_id: str, *, since: float) -> list[UserMemory]:
        """Every memory stated after ``since``, latest first, whatever the switches."""
        ...

    async def recall(
        self, user_id: str, *, since: float, limit: int
    ) -> list[UserMemory]:
        """The latest memories, or none while any switch is off."""
        ...

    async def save(
        self,
        user_id: str,
        memories: Sequence[UserMemory],
        *,
        remove: Collection[str] = (),
        keep: int | None = None,
    ) -> int:
        """Remove ``remove`` and add ``memories``, together.

        Writes nothing while any switch is off: they are read by the write
        itself, so a pause that lands while a message is being read wins. A fact
        already stored is refreshed instead of repeated, and one stated before the
        user's last :meth:`clear` or :meth:`erase` is not stored. ``keep`` bounds the
        user's memories afterwards; ``None`` leaves the extra ones.

        Returns:
            How many facts were added or refreshed.
        """
        ...

    async def delete(self, user_id: str, memory_id: str) -> bool:
        """Delete one of the user's memories; ``False`` when it is not theirs."""
        ...

    async def clear(self, user_id: str) -> int:
        """Delete every memory of the user. Their pause, if any, stays.

        What they said before this moment and is still being read is not saved
        afterwards.
        """
        ...

    async def erase(self, user_id: str, *, cutoff: bool = True) -> int:
        """Delete the memories and lift a restriction; returns the memories.

        The user's pause stays: it is their refusal, and asking for deletion does
        not take it back. With ``cutoff``, as after :meth:`clear`, what was said
        before is not saved afterwards: the moment of the erasure stays until
        :meth:`purge` finds it useless. Without it only a pause stays, for when
        nothing is being learned.
        """
        ...

    async def purge(
        self, older_than_seconds: float, *, held: Collection[tuple[str, str]] = ()
    ) -> int:
        """Delete what was last stated before the horizon, in every tenant.

        Also drops the per-user records that no longer say anything: no switch
        set, and no recent deletion. ``held`` names the ``(tenant, user)`` pairs
        whose memories must not be touched.

        Returns:
            How many memories were deleted.
        """
        ...


class InMemoryUserMemoryStore:
    """The store of one process: development and tests."""

    def __init__(self) -> None:
        self._rows: dict[tuple[str, str], dict[str, UserMemory]] = {}
        self._enabled: set[str] = set()
        self._paused: set[tuple[str, str]] = set()
        self._restricted: set[tuple[str, str]] = set()
        self._cleared: dict[tuple[str, str], float] = {}

    @staticmethod
    def _owner(user_id: str) -> tuple[str, str]:
        return (get_current_tenant_id(), user_id)

    async def status(self, user_id: str) -> MemoryStatus:
        owner = self._owner(user_id)
        return MemoryStatus(
            owner[0] in self._enabled, owner in self._paused, owner in self._restricted
        )

    async def set_tenant_enabled(self, enabled: bool, *, by: str) -> None:
        tenant = get_current_tenant_id()
        (self._enabled.add if enabled else self._enabled.discard)(tenant)

    async def set_paused(self, user_id: str, paused: bool) -> None:
        owner = self._owner(user_id)
        (self._paused.add if paused else self._paused.discard)(owner)

    async def set_restricted(self, user_id: str, restricted: bool) -> None:
        owner = self._owner(user_id)
        (self._restricted.add if restricted else self._restricted.discard)(owner)

    async def list_for(self, user_id: str, *, since: float) -> list[UserMemory]:
        rows = self._rows.get(self._owner(user_id), {}).values()
        return sorted(
            (m for m in rows if m.updated_at >= since),
            key=lambda m: (m.updated_at, m.id),
            reverse=True,
        )

    async def recall(
        self, user_id: str, *, since: float, limit: int
    ) -> list[UserMemory]:
        if not (await self.status(user_id)).active:
            return []
        return (await self.list_for(user_id, since=since))[:limit]

    async def save(
        self,
        user_id: str,
        memories: Sequence[UserMemory],
        *,
        remove: Collection[str] = (),
        keep: int | None = None,
    ) -> int:
        if not (await self.status(user_id)).active:
            return 0
        cleared_at = self._cleared.get(self._owner(user_id), float("-inf"))
        memories = [m for m in memories if m.updated_at > cleared_at]
        rows = self._rows.setdefault(self._owner(user_id), {})
        for memory_id in remove:
            rows.pop(memory_id, None)
        by_key = {content_key(m.content): m for m in rows.values()}
        for memory in memories:
            known = by_key.get(content_key(memory.content))
            if known is not None:
                memory = replace(memory, id=known.id, created_at=known.created_at)
            rows[memory.id] = memory
            by_key[content_key(memory.content)] = memory
        if keep is not None:
            latest = await self.list_for(user_id, since=float("-inf"))
            for memory in latest[keep:]:
                del rows[memory.id]
        return len(memories)

    async def delete(self, user_id: str, memory_id: str) -> bool:
        rows = self._rows.get(self._owner(user_id), {})
        return rows.pop(memory_id, None) is not None

    async def clear(self, user_id: str) -> int:
        self._cleared[self._owner(user_id)] = time.time()
        return len(self._rows.pop(self._owner(user_id), {}))

    async def erase(self, user_id: str, *, cutoff: bool = True) -> int:
        removed = await self.clear(user_id)
        if not cutoff:
            del self._cleared[self._owner(user_id)]
        self._restricted.discard(self._owner(user_id))
        return removed

    async def purge(
        self, older_than_seconds: float, *, held: Collection[tuple[str, str]] = ()
    ) -> int:
        now = time.time()
        cutoff = now - older_than_seconds
        self._cleared = {
            owner: at
            for owner, at in self._cleared.items()
            if at >= now - CUTOFF_KEPT_SECONDS
        }
        removed = 0
        for owner, rows in self._rows.items():
            if owner in held:
                continue
            for memory in [m for m in rows.values() if m.updated_at < cutoff]:
                del rows[memory.id]
                removed += 1
        return removed


def build_store(backend: str) -> UserMemoryStore:
    """The store ``USER_MEMORY_BACKEND`` names."""
    if backend == "auto":
        from baselith.core.config.storage import get_storage_config

        backend = "postgres" if get_storage_config().postgres_enabled else "memory"
    if backend == "postgres":
        from baselith.core.services.user_memory.store_postgres import (
            PostgresUserMemoryStore,
        )

        return PostgresUserMemoryStore()
    return InMemoryUserMemoryStore()
