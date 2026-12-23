"""Merging the vector and the keyword ranking, and when that happens at all."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from types import SimpleNamespace
from typing import Any

import pytest

from baselith.core.context import reset_tenant_context, set_tenant_context
from baselith.core.services.vectorstore import _hybrid
from baselith.core.services.vectorstore._hybrid import LEG_DEPTH, fuse, hybrid_search
from baselith.core.services.vectorstore._lexical_store import (
    LEXICAL_PROBE_TTL,
    LexicalCoverage,
    LexicalStore,
)
from baselith.core.services.vectorstore.exceptions import VectorStoreError
from baselith.core.services.vectorstore.orchestrator import SearchOrchestrator

pytestmark = [pytest.mark.unit]


def _hit(point_id: str, score: float = 0.5) -> SimpleNamespace:
    return SimpleNamespace(
        id=point_id,
        score=score,
        payload={"document_id": point_id, "text": point_id},
        vector=None,
    )


class _Store(LexicalStore):
    """Two fixed rankings, and a record of what was asked."""

    def __init__(self, dense: str = "abc", lexical: str = "xb") -> None:
        super().__init__()
        self.dense = [_hit(i, 0.9) for i in dense]
        self.lexical: Any = [_hit(i, 0.1) for i in lexical]
        self.ready: bool | Exception | None = True
        self.probes = 0
        self.searches: list[dict[str, Any]] = []
        self.cancelled = False

    async def _probe_lexical(self, collection_name: str) -> bool | None:
        self.probes += 1
        if isinstance(self.ready, Exception):
            raise self.ready
        return self.ready

    async def enable_lexical(self, collection_name: str) -> None: ...

    async def encode_missing(
        self, collection_name: str, batch_size: int = 256
    ) -> AsyncIterator[int]:
        yield 0

    async def lexical_coverage(self, collection_name: str) -> LexicalCoverage:
        return LexicalCoverage(0, 0)

    async def search(self, **kwargs: Any) -> list[Any]:
        self.searches.append({"leg": "vector", **kwargs})
        await asyncio.sleep(0)
        if isinstance(self.dense, Exception):
            raise self.dense
        return self.dense[: kwargs["limit"]]

    async def lexical_search(
        self,
        collection_name: str,
        query_vector: Any,
        query_text: str,
        limit: int,
        **kwargs: Any,
    ) -> list[Any]:
        self.searches.append({"leg": "keyword", "limit": limit, **kwargs})
        if isinstance(self.lexical, Exception):
            raise self.lexical
        if self.lexical is None:
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                self.cancelled = True
                raise
        return self.lexical


@pytest.fixture(autouse=True)
def _tenant() -> Iterator[None]:
    token = set_tenant_context("t1")
    _hybrid._warned.clear()
    yield
    reset_tenant_context(token)


def _orchestrator(store: Any, cache: Any = None, **config: Any) -> SearchOrchestrator:
    settings = {"collection_name": "docs", "search_limit": 10, "hybrid_search": True}
    return SearchOrchestrator(SimpleNamespace(**{**settings, **config}), store, cache)


def _ids(hits: Any) -> list[str]:
    return [getattr(h, "id", None) or h.document.id for h in hits]


def test_fuse_puts_what_both_found_first() -> None:
    merged = fuse([_hit(i) for i in "abc"], [_hit(i) for i in "xb"])
    assert _ids(merged) == ["b", "a", "x", "c"]


def test_fuse_keeps_the_vector_hit_of_a_shared_point() -> None:
    first, second = _hit("a", 0.9), _hit("a", 0.2)
    assert fuse([first], [second]) == [first]


async def test_both_rankings_get_the_same_scope_and_enough_depth() -> None:
    store = _Store()
    hits, complete = await hybrid_search(
        store, "docs", [1.0], "q", 2, tenant_id="t1", score_threshold=0.3
    )
    assert _ids(hits) == ["b", "a"] and complete
    assert [s["limit"] for s in store.searches] == [LEG_DEPTH, LEG_DEPTH]
    assert all(
        s["tenant_id"] == "t1" and s["score_threshold"] == 0.3 for s in store.searches
    )
    await hybrid_search(store, "docs", [1.0], "q", LEG_DEPTH + 7)
    assert {s["limit"] for s in store.searches[2:]} == {LEG_DEPTH + 7}


async def test_a_failed_keyword_search_leaves_the_vector_one() -> None:
    store = _Store()
    store.lexical = RuntimeError("no such vector")
    assert await store.lexical_ready("docs")
    hits, complete = await hybrid_search(store, "docs", [1.0], "q", 2)
    assert _ids(hits) == ["a", "b"] and not complete
    await store.lexical_ready("docs")
    assert store.probes == 2  # what it knew of the collection is dropped


async def test_a_slow_keyword_search_is_left_behind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_hybrid, "LEXICAL_GRACE_SECONDS", 0.01)
    store = _Store()
    store.lexical = None
    hits, complete = await hybrid_search(store, "docs", [1.0], "q", 2)
    assert _ids(hits) == ["a", "b"] and not complete and store.cancelled


async def test_a_failed_vector_search_fails_and_stops_the_other() -> None:
    store = _Store()
    store.lexical = None
    store.dense = VectorStoreError("down")  # type: ignore[assignment]
    with pytest.raises(VectorStoreError, match="down"):
        await hybrid_search(store, "docs", [1.0], "q", 2)
    await asyncio.sleep(0)
    assert store.cancelled


async def test_search_returns_merged_order_with_vector_scores() -> None:
    results = await _orchestrator(_Store()).search([1.0], k=3, query_text="q")
    assert _ids(results) == ["b", "a", "x"]
    assert [r.score for r in results] == [0.9, 0.9, 0.1]


@pytest.mark.parametrize(
    ("config", "query", "ready"),
    [
        ({"hybrid_search": False}, "q", True),
        ({}, None, True),
        ({}, "", True),
        ({}, "q", False),
        ({}, "q", None),
        ({}, "q", RuntimeError("unreachable")),
    ],
)
async def test_vector_only(config: Any, query: str | None, ready: Any) -> None:
    store = _Store()
    store.ready = ready
    results = await _orchestrator(store, **config).search(
        [1.0], k=2, query_text=query, tenant_id="other"
    )
    assert _ids(results) == ["a", "b"]
    assert [(s["leg"], s["limit"], s["tenant_id"]) for s in store.searches] == [
        ("vector", 2, "t1")
    ]


async def test_a_store_that_cannot_do_it_is_searched_by_vector() -> None:
    class Plain:
        search = _Store().search

    assert _ids(await _orchestrator(Plain()).search([1.0], k=2, query_text="q")) == [
        "a",
        "b",
    ]


async def test_reranking_chooses_among_both(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []

    class Reranker:
        async def rerank(self, query: str, results: Any, top_k: int) -> Any:
            seen.extend(_ids(results))
            return results[:top_k]

    monkeypatch.setattr(
        "baselith.core.services.retrieval.reranker.get_reranker", Reranker
    )
    await _orchestrator(_Store()).search([1.0], k=1, query_text="q", rerank=True)
    assert seen == ["b", "a", "x", "c"]


class _Cache:
    def __init__(self) -> None:
        self.rows: dict[str, Any] = {}

    async def get(self, key: str) -> Any:
        return self.rows.get(key)

    async def set(self, key: str, value: Any, ttl: int = 0) -> None:
        self.rows[key] = value


async def test_the_cache_tells_questions_and_modes_apart() -> None:
    store, cache = _Store(), _Cache()
    orchestrator = _orchestrator(store, cache)
    for query in ("one", "two", "one"):
        await orchestrator.search([1.0], k=2, query_text=query)
        await orchestrator.drain_cache_writes()
    assert len(store.searches) == 4  # two questions, two rankings each
    plain = _orchestrator(store, cache, hybrid_search=False)
    assert _ids(await plain.search([1.0], k=2, query_text="one")) == ["a", "b"]


async def test_the_cache_tells_modes_apart_when_reranking(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Reranker:
        async def rerank(self, query: str, results: Any, top_k: int) -> Any:
            return results[:top_k]

    monkeypatch.setattr(
        "baselith.core.services.retrieval.reranker.get_reranker", Reranker
    )
    store, cache = _Store(), _Cache()
    for hybrid, expected in ((True, ["b"]), (False, ["a"])):
        orchestrator = _orchestrator(store, cache, hybrid_search=hybrid)
        rows = await orchestrator.search([1.0], k=1, query_text="q", rerank=True)
        await orchestrator.drain_cache_writes()
        assert _ids(rows) == expected


async def test_half_a_result_is_not_cached() -> None:
    store, cache = _Store(), _Cache()
    store.lexical = RuntimeError("blip")
    orchestrator = _orchestrator(store, cache)
    await orchestrator.search([1.0], k=2, query_text="q")
    await orchestrator.drain_cache_writes()
    assert not cache.rows


async def test_a_yes_is_remembered_and_a_no_expires(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 1000.0
    monkeypatch.setattr(
        "baselith.core.services.vectorstore._lexical_store.time.monotonic", lambda: now
    )
    store = _Store()
    store.ready = False
    assert not await store.lexical_ready("docs")
    store.ready = True
    now += LEXICAL_PROBE_TTL - 1
    assert not await store.lexical_ready("docs")
    now += 2
    assert await store.lexical_ready("docs")
    now += 10_000
    assert await store.lexical_ready("docs")
    assert store.probes == 2


async def test_a_missing_collection_is_asked_again() -> None:
    store = _Store()
    store.ready = None
    assert not await store.lexical_ready("docs")
    store.ready = True
    assert await store.lexical_ready("docs")


async def test_the_missing_index_is_named_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    said: list[str] = []
    monkeypatch.setattr(_hybrid.logger, "warning", said.append)
    store = _Store()
    store.ready = False
    for _ in range(3):
        await _orchestrator(store).search([1.0], k=2, query_text="q")
    assert len(said) == 1
    assert "baselith vectorstore enable-hybrid --collection docs" in said[0]
