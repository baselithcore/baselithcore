"""The search cache goes stale on every index and delete.

The cache (on by default, 300 s TTL) used to be keyed only on the query, so a
query repeated after an ingest answered without the new rows, and a deleted
document's chunk text kept being served until the entry expired — an erasure
problem. Each (tenant, collection) now has a write generation folded into the
key and moved by every write.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from baselith.core.context import reset_tenant_context, set_tenant_context
from baselith.core.models.domain import Document
from baselith.core.services.vectorstore import orchestrator as orch_module
from baselith.core.services.vectorstore._search_cache_key import _search_cache_key
from baselith.core.services.vectorstore._stale_chunks import delete_stale_tails
from baselith.core.services.vectorstore.service import VectorStoreService


class _Provider:
    """In-memory store: points by id, search returns them all (tenant-filtered)."""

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
        values = set(value) if isinstance(value, list) else {value}
        self.points = {
            pid: p for pid, p in self.points.items() if p["payload"][key] not in values
        }

    async def delete(self, collection_name: str, point_ids: list[Any]) -> None:
        for pid in point_ids:
            self.points.pop(str(pid), None)


class _Cache:
    """Stands in for the Redis-backed search cache (shared by every worker)."""

    def __init__(self) -> None:
        self.store: dict[str, Any] = {}

    async def get(self, key: str) -> Any:
        return self.store.get(key)

    async def set(self, key: str, value: Any, ttl: int | None = None) -> None:
        self.store[key] = value


class _Embedder:
    async def encode(self, texts: list[str]) -> list[list[float]]:
        return [[0.1, 0.2] for _ in texts]


def _service(provider: _Provider, cache: _Cache) -> VectorStoreService:
    config = SimpleNamespace(
        collection_name="kb",
        search_limit=10,
        search_cache_enabled=True,
        search_cache_ttl=300,
        embedding_model="m",
        embedding_dim=2,
        embedding_cache_ttl=60,
        provider="memory",
    )
    service = VectorStoreService(config=config, provider=provider)
    service.search_cache = cache
    service.orchestrator.search_cache = cache
    service.cache = _Cache()  # embedding cache
    return service


async def _search_ids(service: VectorStoreService) -> list[str]:
    rows = await service.search([0.1, 0.2])
    await service.orchestrator.drain_cache_writes()
    return sorted({r.document.id for r in rows})


@pytest.fixture
def embeddings(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_embeddings(embedder: Any, texts: list[str], *a: Any, **k: Any):
        return [[0.1, 0.2] for _ in texts]

    monkeypatch.setattr(
        "baselith.core.services.vectorstore._indexing.get_embeddings_cached",
        fake_embeddings,
    )


@pytest.mark.usefixtures("embeddings")
async def test_a_search_after_an_index_sees_the_new_document() -> None:
    provider, cache = _Provider(), _Cache()
    service = _service(provider, cache)
    await service.index([Document(id="d1", content="one")], embedder=_Embedder())
    assert await _search_ids(service) == ["d1"]

    await service.index([Document(id="d2", content="two")], embedder=_Embedder())

    assert await _search_ids(service) == ["d1", "d2"]
    assert provider.searches == 2


@pytest.mark.usefixtures("embeddings")
async def test_a_deleted_document_is_not_served_from_the_cache() -> None:
    provider, cache = _Provider(), _Cache()
    service = _service(provider, cache)
    await service.index(
        [Document(id="d1", content="one"), Document(id="d2", content="secret")],
        embedder=_Embedder(),
    )
    assert await _search_ids(service) == ["d1", "d2"]
    assert await _search_ids(service) == ["d1", "d2"]  # cached
    assert provider.searches == 1

    await service.delete_document("d2")
    assert await _search_ids(service) == ["d1"]

    await service.delete_documents(["d1"])
    assert await _search_ids(service) == []


@pytest.mark.usefixtures("embeddings")
async def test_a_write_on_another_worker_invalidates_this_one() -> None:
    provider, cache = _Provider(), _Cache()
    reader, writer = _service(provider, cache), _service(provider, cache)
    await writer.index([Document(id="d1", content="one")], embedder=_Embedder())
    assert await _search_ids(reader) == ["d1"]

    await writer.delete_document("d1")  # the shared token moves

    assert await _search_ids(reader) == []


@pytest.mark.usefixtures("embeddings")
async def test_without_a_shared_cache_the_local_generation_still_moves() -> None:
    provider = _Provider()
    service = _service(provider, _Cache())
    service.orchestrator.search_cache = _Cache()

    async def unreadable(key: str) -> Any:
        if key.startswith("gen:"):
            raise ConnectionError("cache down")
        return None

    service.orchestrator.search_cache.get = unreadable  # type: ignore[method-assign]
    await service.index([Document(id="d1", content="one")], embedder=_Embedder())
    before = await service.orchestrator._generation("kb", "default")
    await service.delete_document("d1")
    assert await service.orchestrator._generation("kb", "default") != before


async def test_generations_are_per_tenant_and_collection() -> None:
    orch = orch_module.SearchOrchestrator(
        SimpleNamespace(
            collection_name="kb", search_cache_enabled=True, search_cache_ttl=300
        ),
        provider=None,
        search_cache=_Cache(),
    )
    token = set_tenant_context("t1")
    try:
        t1_before = await orch._generation("kb", "t1")
        await orch.invalidate("kb")
        assert await orch._generation("kb", "t1") != t1_before
        assert await orch._generation("other", "t1") == "0."
    finally:
        reset_tenant_context(token)
    assert await orch._generation("kb", "t2") == "0."
    shared = orch.search_cache.store[orch_module._generation_cache_key("kb", "t1")]
    assert isinstance(shared, str) and shared.startswith("g-")


def test_the_key_carries_tenant_and_generation() -> None:
    def key(tenant: str, generation: str) -> str | None:
        return _search_cache_key(
            collection_name="kb",
            tenant_id=tenant,
            retrieval_limit=5,
            query_vector=[0.1],
            rerank=False,
            query_text=None,
            provider_kwargs={},
            generation=generation,
        )

    assert key("t1", "0.") != key("t2", "0.")
    assert key("t1", "0.") != key("t1", "1.")


async def test_trimming_an_older_version_invalidates() -> None:
    calls: list[str | None] = []

    async def invalidate(collection: str | None) -> None:
        calls.append(collection)

    async def delete(**_: Any) -> None:
        return None

    store = SimpleNamespace(
        provider=SimpleNamespace(delete=delete),
        config=SimpleNamespace(collection_name="kb"),
        invalidate_search_cache=invalidate,
    )
    await delete_stale_tails(store, None, {"doc": 3}, {"doc": 1})
    assert calls == ["kb"]


class _BatchCache(_Cache):
    """The search cache with its batch read; counts the round trips."""

    def __init__(self) -> None:
        super().__init__()
        self.trips = 0

    async def get(self, key: str) -> Any:
        self.trips += 1
        return self.store.get(key)

    async def get_many(self, keys: list[str]) -> list[Any]:
        self.trips += 1
        return [self.store.get(key) for key in keys]


@pytest.mark.usefixtures("embeddings")
async def test_the_generation_and_the_entry_take_one_round_trip() -> None:
    provider, cache = _Provider(), _BatchCache()
    reader, writer = _service(provider, cache), _service(provider, cache)
    await writer.index([Document(id="d1", content="one")], embedder=_Embedder())

    async def search(expected: list[str]) -> int:
        cache.trips = 0
        assert await _search_ids(reader) == expected
        return cache.trips

    assert await search(["d1"]) == 2  # the generation was not known yet
    assert await search(["d1"]) == 1
    assert provider.searches == 1

    await writer.index([Document(id="d2", content="two")], embedder=_Embedder())
    assert await search(["d1", "d2"]) == 2  # read under the old one, not used
    assert await search(["d1", "d2"]) == 1
    await reader.delete_document("d1")
    assert await search(["d2"]) == 2
    assert await search(["d2"]) == 1
    assert provider.searches == 3


async def test_an_entry_of_another_generation_is_never_served() -> None:
    """Even when the batch read returns rows for the generation guessed."""
    provider, cache = _Provider(), _BatchCache()
    service = _service(provider, cache)
    orch = service.orchestrator
    row = {"document": {"id": "old", "content": "x"}, "score": 1.0}
    cache.store[orch_module._generation_cache_key("kb", "default")] = "g-new"

    async def get_many(keys: list[str]) -> list[Any]:
        return ["g-new", [row]]

    cache.get_many = get_many  # type: ignore[method-assign]
    assert await _search_ids(service) == []
    assert orch._seen_generations == {("default", "kb"): "0.g-new"}


async def test_the_generations_remembered_are_bounded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(orch_module, "_MAX_SEEN_GENERATIONS", 2)
    service = _service(_Provider(), _BatchCache())
    for name in ("a", "b", "c"):
        service.orchestrator.search_cache.store[
            orch_module._generation_cache_key(name, "default")
        ] = "g-1"
        await service.search([0.1, 0.2], collection_name=name)
    assert len(service.orchestrator._seen_generations) <= 2
