"""The index-time embedding cache stores vectors as raw float32, off JSON."""

from __future__ import annotations

from typing import Any

import numpy as np
import pytest

from baselith.core.services.vectorstore.embedding_cache import (
    EMBEDDING_CACHE_PREFIX,
    EmbeddingVectorCache,
    get_embeddings_cached,
)

DIM = 1024


class _Pipe:
    def __init__(self, redis: _Redis) -> None:
        self._redis = redis

    def set(self, key: str, value: bytes, ex: int | None = None) -> None:
        self._redis.data[key] = value
        self._redis.ttls[key] = ex

    async def execute(self) -> None:
        self._redis.pipelines += 1


class _Redis:
    """The three commands the cache sends, on a dict."""

    def __init__(self) -> None:
        self.data: dict[str, bytes] = {}
        self.ttls: dict[str, int | None] = {}
        self.mgets = 0
        self.pipelines = 0
        self.broken = False

    async def mget(self, keys: list[str]) -> list[bytes | None]:
        if self.broken:
            raise ConnectionError("redis is down")
        self.mgets += 1
        return [self.data.get(key) for key in keys]

    def pipeline(self, transaction: bool = False) -> _Pipe:
        if self.broken:
            raise ConnectionError("redis is down")
        return _Pipe(self)


class _Embedder:
    """Deterministic float32 rows, as a sentence-transformers model returns."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def encode(self, sentences: Any, **_: Any) -> Any:
        self.calls.append(list(sentences))
        rows = [
            np.random.default_rng(abs(hash(text)) % 2**32).random(DIM, dtype=np.float32)
            for text in sentences
        ]
        return np.stack(rows)


@pytest.fixture
def cache() -> EmbeddingVectorCache:
    built = EmbeddingVectorCache(default_ttl=600)
    built._client, built._enabled = _Redis(), True  # type: ignore[assignment]
    return built


async def test_a_vector_is_four_bytes_a_dimension_under_the_new_prefix(
    cache: EmbeddingVectorCache,
) -> None:
    embedder, redis = _Embedder(), cache._client
    first = await get_embeddings_cached(embedder, ["alpha", "beta"], cache, "m", DIM)
    assert redis.pipelines == 1 and len(redis.data) == 2  # type: ignore[union-attr]
    for key, value in redis.data.items():  # type: ignore[union-attr]
        assert f":{EMBEDDING_CACHE_PREFIX}:" in key
        assert isinstance(value, bytes) and len(value) == 4 * DIM + 1
        assert redis.ttls[key] == 600  # type: ignore[union-attr]
    assert all(type(vector) is list and len(vector) == DIM for vector in first)


async def test_a_hit_returns_what_the_miss_returned(
    cache: EmbeddingVectorCache,
) -> None:
    embedder = _Embedder()
    miss = await get_embeddings_cached(embedder, ["alpha", "beta"], cache, "m", DIM)
    hit = await get_embeddings_cached(embedder, ["beta", "alpha"], cache, "m", DIM)
    assert len(embedder.calls) == 1  # the second batch never reached the model
    assert hit == [miss[1], miss[0]]  # equal floats, the type a miss produces
    assert type(hit[0]) is list and type(hit[0][0]) is float


async def test_a_partial_hit_embeds_only_what_is_missing(
    cache: EmbeddingVectorCache,
) -> None:
    embedder = _Embedder()
    await get_embeddings_cached(embedder, ["alpha"], cache, "m", DIM)
    both = await get_embeddings_cached(embedder, ["alpha", "gamma"], cache, "m", DIM)
    assert embedder.calls == [["alpha"], ["gamma"]]
    assert len(both) == 2 and len(cache._client.data) == 2  # type: ignore[union-attr]


async def test_redis_down_is_a_miss_and_never_raises(
    cache: EmbeddingVectorCache,
) -> None:
    cache._client.broken = True  # type: ignore[union-attr]
    vectors = await get_embeddings_cached(_Embedder(), ["alpha"], cache, "m", DIM)
    assert len(vectors) == 1 and len(vectors[0]) == DIM


async def test_an_unreadable_entry_is_a_miss(cache: EmbeddingVectorCache) -> None:
    await cache.set("k", [0.5, 0.25])
    (key,) = cache._client.data  # type: ignore[union-attr]
    cache._client.data[key] = b"\x00abc"  # type: ignore[union-attr]  # not 4n bytes
    assert await cache.get("k") is None
    cache._client.data[key] = b"not json"  # type: ignore[union-attr]
    assert await cache.get("k") is None


async def test_a_list_of_floats_round_trips_and_a_disabled_cache_is_inert() -> None:
    built = EmbeddingVectorCache()
    built._client, built._enabled = _Redis(), True  # type: ignore[assignment]
    await built.set("k", [0.5, -0.25, 1.0])
    assert await built.get("k") == [0.5, -0.25, 1.0]
    built._enabled = False
    await built.set_many([("x", [1.0])])
    assert await built.get_many(["k", "x"]) == [None, None]
