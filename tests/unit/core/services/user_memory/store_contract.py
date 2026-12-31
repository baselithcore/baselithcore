"""What every user-memory store must do, run by the in-memory and Postgres tests."""

from __future__ import annotations

import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager

import pytest

from baselith.core.context import reset_tenant_context, set_tenant_context
from baselith.core.services.user_memory.store import UserMemoryStore
from baselith.core.services.user_memory.types import (
    CUTOFF_KEPT_SECONDS,
    MAX_MESSAGE_AGE_SECONDS,
    MemoryStatus,
    UserMemory,
)

ALL = 0.0
assert CUTOFF_KEPT_SECONDS > MAX_MESSAGE_AGE_SECONDS
DAY = 86_400.0


def memory(content: str, *, at: float | None = None, topic: str = "work") -> UserMemory:
    when = time.time() if at is None else at
    return UserMemory(uuid.uuid4().hex, topic, content, when, when, "conv")


@contextmanager
def tenant(name: str) -> Iterator[None]:
    token = set_tenant_context(name)
    try:
        yield
    finally:
        reset_tenant_context(token)


def texts(memories: list[UserMemory]) -> list[str]:
    return [m.content for m in memories]


class UserMemoryStoreContract:
    """Subclass and provide the ``store`` and ``acme`` fixtures.

    ``acme`` is the bound tenant, switched on; ``f"{acme}-other"`` is free to use.
    """

    async def _keep(self, store: UserMemoryStore, user: str, *facts: UserMemory) -> int:
        return await store.save(user, facts)

    async def test_nothing_is_on_until_the_tenant_says_so(self, store, acme):
        with tenant(f"{acme}-other"):
            assert await store.status("ann") == MemoryStatus(False, False)
            assert await self._keep(store, "ann", memory("a")) == 0
            assert await store.list_for("ann", since=ALL) == []

    async def test_a_saved_fact_reads_back_whole(self, store, acme):
        fact = memory("Ann builds bridges.", at=time.time() - 5)
        assert await self._keep(store, "ann", fact) == 1
        assert await store.list_for("ann", since=ALL) == [fact]
        assert await store.recall("ann", since=ALL, limit=10) == [fact]

    async def test_switching_the_tenant_off_stops_use_but_not_view(self, store, acme):
        await self._keep(store, "ann", memory("a"))
        await store.set_tenant_enabled(False, by="admin")
        assert await store.status("ann") == MemoryStatus(False, False)
        assert await store.recall("ann", since=ALL, limit=10) == []
        assert await self._keep(store, "ann", memory("b")) == 0
        assert texts(await store.list_for("ann", since=ALL)) == ["a"]

    async def test_a_pause_is_one_users_own(self, store, acme):
        await self._keep(store, "ann", memory("a"))
        await self._keep(store, "bob", memory("b"))
        await store.set_paused("ann", True)
        assert await store.status("ann") == MemoryStatus(True, True)
        assert await store.status("bob") == MemoryStatus(True, False)
        assert await store.recall("ann", since=ALL, limit=10) == []
        assert await self._keep(store, "ann", memory("c")) == 0
        assert texts(await store.recall("bob", since=ALL, limit=10)) == ["b"]
        assert texts(await store.list_for("ann", since=ALL)) == ["a"]
        await store.set_paused("ann", False)
        assert texts(await store.recall("ann", since=ALL, limit=10)) == ["a"]

    async def test_the_tenants_status_is_not_read_from_a_users_row(self, store, acme):
        with tenant(f"{acme}-other"):
            await store.set_paused("ann", False)
            assert not (await store.status("ann")).tenant_enabled
            assert await self._keep(store, "ann", memory("a")) == 0

    async def test_the_same_fact_is_kept_once_and_refreshed(self, store, acme):
        first = memory("Lives in Forlì.", at=time.time() - 100)
        again = memory("lives in  FORLI", at=time.time())
        await self._keep(store, "ann", first)
        assert await self._keep(store, "ann", again) == 1
        (kept,) = await store.list_for("ann", since=ALL)
        assert (kept.id, kept.created_at) == (first.id, first.created_at)
        assert (kept.content, kept.updated_at) == (again.content, again.updated_at)

    async def test_latest_first_within_the_horizon_and_the_limit(self, store, acme):
        now = time.time()
        await self._keep(
            store, "ann", *(memory(f"f{i}", at=now - i * 10) for i in range(4))
        )
        assert texts(await store.list_for("ann", since=now - 25)) == ["f0", "f1", "f2"]
        assert texts(await store.recall("ann", since=now - 25, limit=2)) == ["f0", "f1"]

    async def test_replacing_and_the_limit_apply_together(self, store, acme):
        now = time.time()
        old = [memory(f"f{i}", at=now - 100 + i) for i in range(3)]
        await self._keep(store, "ann", *old)
        await store.save("ann", [memory("new", at=now)], remove={old[2].id}, keep=2)
        assert texts(await store.list_for("ann", since=ALL)) == ["new", "f1"]

    async def test_without_a_limit_nothing_is_trimmed(self, store, acme):
        await self._keep(store, "ann", *(memory(f"f{i}") for i in range(5)))
        await store.save("ann", [memory("new")], keep=None)
        assert len(await store.list_for("ann", since=ALL)) == 6

    async def test_nobody_touches_somebody_elses_memory(self, store, acme):
        fact = memory("a")
        await self._keep(store, "ann", fact)
        assert await store.delete("bob", fact.id) is False
        await store.save("bob", [], remove={fact.id})
        with tenant(f"{acme}-other"):
            await store.set_tenant_enabled(True, by="admin")
            assert await store.list_for("ann", since=ALL) == []
            assert await store.recall("ann", since=ALL, limit=5) == []
            assert await store.delete("ann", fact.id) is False
            assert await store.clear("ann") == 0
        assert texts(await store.list_for("ann", since=ALL)) == ["a"]
        assert await store.delete("ann", fact.id) is True
        assert await store.delete("ann", fact.id) is False

    async def test_delete_all_also_reaches_what_is_still_being_read(self, store, acme):
        said_before = memory("said before", at=time.time())
        await self._keep(store, "ann", memory("a"), memory("b"))
        await self._keep(store, "bob", memory("c"))
        assert await store.clear("ann") == 2
        assert await self._keep(store, "ann", said_before) == 0
        assert await store.list_for("ann", since=ALL) == []
        assert await self._keep(store, "ann", memory("later", at=time.time() + 1)) == 1
        assert texts(await store.list_for("bob", since=ALL)) == ["c"]

    @pytest.mark.parametrize("cutoff", [True, False])
    async def test_neither_deletion_nor_erasure_lifts_the_pause(
        self, store, acme, cutoff
    ):
        """Asking to be forgotten does not take back a "no"."""
        await self._keep(store, "ann", memory("a"))
        await store.set_paused("ann", True)
        assert await store.clear("ann") == 1
        assert (await store.status("ann")).paused
        await store.set_restricted("ann", True)
        assert await store.erase("ann", cutoff=cutoff) == 0
        assert await store.status("ann") == MemoryStatus(True, True, False)
        assert await self._keep(store, "ann", memory("b")) == 0
        # Nor does the sweep, however late; resuming is the user's to do.
        await store.purge(5 * DAY)
        assert (await store.status("ann")).paused
        await store.set_paused("ann", False)
        later = memory("c", at=time.time() + 1)
        assert await self._keep(store, "ann", later) == 1
        assert await store.erase("ann", cutoff=cutoff) == 1
        assert await store.status("ann") == MemoryStatus(True)

    async def test_an_erasure_also_reaches_what_is_still_being_read(self, store, acme):
        await self._keep(store, "ann", memory("a"))
        said_before = memory("said before", at=time.time())
        assert await store.erase("ann") == 1
        assert await self._keep(store, "ann", said_before) == 0
        assert await self._keep(store, "ann", memory("later", at=time.time() + 1)) == 1

    async def test_an_erasure_can_leave_nothing_at_all(self, store, acme):
        said_before = memory("said before", at=time.time())
        await store.set_restricted("ann", True)
        await store.erase("ann", cutoff=False)
        assert await store.status("ann") == MemoryStatus(True)
        assert await self._keep(store, "ann", said_before) == 1

    async def test_a_restriction_is_not_the_users_pause(self, store, acme):
        await self._keep(store, "ann", memory("a"))
        await store.set_restricted("ann", True)
        assert await store.status("ann") == MemoryStatus(True, False, True)
        assert await store.status("bob") == MemoryStatus(True)
        # The user resuming does not lift it...
        await store.set_paused("ann", False)
        assert not (await store.status("ann")).active
        assert await store.recall("ann", since=ALL, limit=10) == []
        assert await self._keep(store, "ann", memory("b")) == 0
        assert texts(await store.list_for("ann", since=ALL)) == ["a"]
        # ...and lifting it does not resume for the user.
        await store.set_paused("ann", True)
        await store.set_restricted("ann", False)
        assert await store.status("ann") == MemoryStatus(True, True, False)
        assert await store.recall("ann", since=ALL, limit=10) == []

    async def test_an_erasure_lifts_a_restriction_and_a_deletion_does_not(
        self, store, acme
    ):
        await store.set_restricted("ann", True)
        await store.clear("ann")
        assert (await store.status("ann")).restricted
        await store.erase("ann")
        assert await store.status("ann") == MemoryStatus(True)

    async def test_the_sweep_keeps_switches_and_recent_deletions(
        self, store, acme, monkeypatch
    ):
        await store.set_paused("ann", True)
        await store.set_restricted("bob", True)
        said_before = memory("said before", at=time.time())
        await store.clear("eve")
        await store.purge(5 * DAY)
        assert await self._keep(store, "eve", said_before) == 0
        later = time.time() + CUTOFF_KEPT_SECONDS + 1
        monkeypatch.setattr(time, "time", lambda: later)
        await store.purge(5 * DAY)
        assert (await store.status("ann")).paused
        assert (await store.status("bob")).restricted
        assert (await store.status("ann")).tenant_enabled
        # The record of the deletion is gone; no message is that late (``learn``).
        assert await self._keep(store, "eve", said_before) == 1

    async def test_the_sweep_spans_tenants_and_spares_holds(self, store, acme):
        old = time.time() - 10 * DAY
        await self._keep(store, "ann", memory("old", at=old), memory("new"))
        await self._keep(store, "bob", memory("held", at=old))
        other = f"{acme}-other"
        with tenant(other):
            await store.set_tenant_enabled(True, by="admin")
            await self._keep(store, "bob", memory("other", at=old))
        removed = await store.purge(5 * DAY, held={(acme, "bob")})
        assert removed >= 2
        assert texts(await store.list_for("ann", since=ALL)) == ["new"]
        assert texts(await store.list_for("bob", since=ALL)) == ["held"]
        with tenant(other):
            assert await store.list_for("bob", since=ALL) == []


@pytest.fixture
def bound_tenant() -> Iterator[str]:
    """A tenant name of its own, bound for the test."""
    name = f"itest-{uuid.uuid4().hex[:8]}"
    with tenant(name):
        yield name
