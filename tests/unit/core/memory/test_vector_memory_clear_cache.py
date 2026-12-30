"""Clearing vector memory also drops its cached searches.

``clear()`` deletes through the backend directly, so the service never hears of
it. Its search cache (on by default, 300 s) kept answering with the cleared
memories until the entry expired -- an erasure problem as much as a staleness one.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from baselith.core.memory.providers import VectorMemoryProvider
from baselith.core.models.domain import Document
from baselith.core.services.vectorstore.service import VectorStoreService

pytestmark = pytest.mark.unit


async def test_clear_tells_the_service_its_cache_is_stale() -> None:
    service = AsyncMock()
    service.provider = SimpleNamespace(delete_by_filter=AsyncMock())
    with patch(
        "baselith.core.memory.providers.get_vectorstore_service", return_value=service
    ):
        provider = VectorMemoryProvider(collection_name="mem", embedder=object())

    await provider.clear()

    service.invalidate_search_cache.assert_awaited_once_with("mem")


async def test_a_failed_delete_does_not_claim_the_cache_is_stale() -> None:
    backend = SimpleNamespace(delete_by_filter=AsyncMock(side_effect=RuntimeError("x")))
    service = AsyncMock()
    service.provider = backend
    with patch(
        "baselith.core.memory.providers.get_vectorstore_service", return_value=service
    ):
        provider = VectorMemoryProvider(collection_name="mem", embedder=object())

    await provider.clear()

    service.invalidate_search_cache.assert_not_awaited()


class _Store:
    """A backend holding one tenant's points; searches return all of them."""

    def __init__(self) -> None:
        self.points: dict[str, dict[str, Any]] = {}
        self.searches = 0

    async def upsert(self, collection_name: str, points: list[Any], **_: Any) -> None:
        for point in points:
            self.points[str(point["id"])] = point

    async def search(self, collection_name: str, tenant_id: Any, **_: Any) -> list:
        self.searches += 1
        return [
            SimpleNamespace(id=pid, score=0.9, payload=p["payload"], vector=None)
            for pid, p in self.points.items()
            if p["payload"].get("tenant_id") == tenant_id
        ]

    async def delete_by_filter(
        self, collection_name: str, key: str, value: Any, **_: Any
    ) -> None:
        self.points = {
            pid: p for pid, p in self.points.items() if p["payload"][key] != value
        }


class _Cache:
    def __init__(self) -> None:
        self.store: dict[str, Any] = {}

    async def get(self, key: str) -> Any:
        return self.store.get(key)

    async def set(self, key: str, value: Any, ttl: int | None = None) -> None:
        self.store[key] = value


class _Embedder:
    async def encode(self, texts: list[str]) -> list[list[float]]:
        return [[0.1, 0.2] for _ in texts]


async def test_a_cleared_memory_is_not_recalled_from_the_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def vectors(embedder: Any, texts: list[str], *a: Any, **k: Any) -> Any:
        return [[0.1, 0.2] for _ in texts]

    monkeypatch.setattr(
        "baselith.core.services.vectorstore._indexing.get_embeddings_cached", vectors
    )
    store, cache = _Store(), _Cache()
    config = SimpleNamespace(
        collection_name="mem",
        search_limit=10,
        search_cache_enabled=True,
        search_cache_ttl=300,
        embedding_model="m",
        embedding_dim=2,
        embedding_cache_ttl=60,
        provider="test",
    )
    service = VectorStoreService(config=config, provider=store)
    service.search_cache = service.orchestrator.search_cache = cache
    service.cache = _Cache()
    with patch(
        "baselith.core.memory.providers.get_vectorstore_service", return_value=service
    ):
        provider = VectorMemoryProvider(collection_name="mem", embedder=_Embedder())
    await service.index(
        [Document(id="m1", content="remember me")], embedder=_Embedder()
    )

    async def recall() -> list[str]:
        rows = await service.search([0.1, 0.2], collection_name="mem")
        await service.orchestrator.drain_cache_writes()
        return [r.document.id for r in rows]

    assert await recall() == ["m1"]
    assert await recall() == ["m1"]  # served from the cache
    assert store.searches == 1

    await provider.clear()

    assert await recall() == []
