"""The search-cache write leaves the request path.

A search that already has its rows must not wait for the cache to store them:
with a Redis-backed cache that wait is a network round trip on every miss. The
write is scheduled as a tracked background task instead, bounded in number, and
a write that fails (or is refused for lack of room) never changes the answer.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from baselith.core.services.vectorstore.orchestrator import SearchOrchestrator


class _Provider:
    def __init__(self) -> None:
        self.calls = 0

    async def search(self, **kwargs: Any) -> list[Any]:
        self.calls += 1
        return [
            SimpleNamespace(
                id="1",
                score=0.9,
                payload={"document_id": "d1", "text": "t"},
                vector=None,
            )
        ]


class _Cache:
    def __init__(self, *, gate: asyncio.Event | None = None, fail: bool = False):
        self.gate = gate
        self.fail = fail
        self.store: dict[str, Any] = {}
        self.sets: list[str] = []

    async def get(self, key: str) -> Any:
        return self.store.get(key)

    async def set(self, key: str, value: Any, ttl: int | None = None) -> None:
        self.sets.append(key)
        if self.gate is not None:
            await self.gate.wait()
        if self.fail:
            raise ConnectionError("cache down")
        self.store[key] = value


def _orchestrator(
    cache: _Cache, provider: _Provider | None = None
) -> SearchOrchestrator:
    config = SimpleNamespace(
        collection_name="c",
        search_limit=5,
        search_cache_enabled=True,
        search_cache_ttl=60,
    )
    return SearchOrchestrator(config, provider or _Provider(), search_cache=cache)


@pytest.mark.asyncio
async def test_the_answer_does_not_wait_for_the_cache_write() -> None:
    gate = asyncio.Event()  # the write stays pending until released
    cache = _Cache(gate=gate)
    orch = _orchestrator(cache)

    results = await asyncio.wait_for(orch.search([0.1, 0.2]), timeout=1)
    await asyncio.sleep(0)  # let the scheduled write begin

    assert [r.document.id for r in results] == ["d1"]
    assert cache.sets and not cache.store  # write started, not finished
    gate.set()
    await orch.drain_cache_writes()
    assert len(cache.store) == 1


@pytest.mark.asyncio
async def test_a_later_identical_search_is_served_from_the_cache() -> None:
    provider = _Provider()
    orch = _orchestrator(_Cache(), provider)

    await orch.search([0.1, 0.2])
    await orch.drain_cache_writes()
    await orch.search([0.1, 0.2])

    assert provider.calls == 1


@pytest.mark.asyncio
async def test_a_failed_write_is_swallowed_and_the_task_is_released() -> None:
    orch = _orchestrator(_Cache(fail=True))

    results = await orch.search([0.1, 0.2])
    await orch.drain_cache_writes()

    assert len(results) == 1
    assert not orch._cache_writes


@pytest.mark.asyncio
async def test_pending_writes_are_bounded_and_the_overflow_waits_inline() -> None:
    gate = asyncio.Event()
    cache = _Cache(gate=gate)
    orch = _orchestrator(cache)
    orch._max_pending_cache_writes = 2

    # Distinct vectors: distinct keys, each with a write that cannot finish yet.
    first = [asyncio.ensure_future(orch.search([float(i)])) for i in range(2)]
    await asyncio.gather(*first)
    assert len(orch._cache_writes) == 2

    overflow = asyncio.ensure_future(orch.search([9.0]))
    await asyncio.sleep(0.05)
    assert not overflow.done()  # no room: this one pays for its own write
    gate.set()
    await asyncio.wait_for(overflow, timeout=1)
    await orch.drain_cache_writes()

    assert len(cache.store) == 3 and not orch._cache_writes


@pytest.mark.asyncio
async def test_the_write_keeps_the_callers_tenant() -> None:
    from baselith.core.context import (
        get_current_tenant_id,
        reset_tenant_context,
        set_tenant_context,
    )

    seen: list[Any] = []

    class _TenantCache(_Cache):
        async def set(self, key: str, value: Any, ttl: int | None = None) -> None:
            seen.append(get_current_tenant_id())
            await super().set(key, value, ttl)

    orch = _orchestrator(_TenantCache())
    token = set_tenant_context("tenant-a")
    try:
        await orch.search([0.1, 0.2])
    finally:
        reset_tenant_context(token)
    await orch.drain_cache_writes()

    assert seen == ["tenant-a"]


@pytest.mark.asyncio
async def test_a_repeat_before_the_write_lands_is_still_a_cache_hit() -> None:
    gate = asyncio.Event()  # the write never lands during this test
    provider = _Provider()
    orch = _orchestrator(_Cache(gate=gate), provider)

    await orch.search([0.1, 0.2])
    await orch.search([0.1, 0.2])

    assert provider.calls == 1
    gate.set()
    await orch.drain_cache_writes()
    assert not orch._pending_entries


@pytest.mark.asyncio
async def test_pending_rows_are_scoped_by_the_same_key_as_the_cache() -> None:
    """A different query vector (so a different key) never reads them."""
    gate = asyncio.Event()
    provider = _Provider()
    orch = _orchestrator(_Cache(gate=gate), provider)

    await orch.search([0.1, 0.2])
    await orch.search([0.3, 0.4])

    assert provider.calls == 2
    gate.set()
    await orch.drain_cache_writes()


@pytest.mark.asyncio
async def test_a_cancelled_write_leaves_no_stale_rows_behind() -> None:
    orch = _orchestrator(_Cache(gate=asyncio.Event()))

    await orch.search([0.1, 0.2])
    for task in tuple(orch._cache_writes):
        task.cancel()  # shutdown before the write ever ran
    await asyncio.gather(*orch._cache_writes, return_exceptions=True)
    await asyncio.sleep(0)

    assert not orch._pending_entries and not orch._cache_writes
