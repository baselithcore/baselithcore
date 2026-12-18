"""Embedding vectors cached as raw float32 bytes, not JSON text.

A 1,024-dimension vector went into Redis as ~20 kB of decimal digits (each
``float32`` widened to a 17-digit ``float64``) and was parsed back on every hit.
The binary form is a quarter of the size with no precision lost, the reader still
accepts the JSON form, and a replica that only knows JSON treats a binary entry
as the corrupt entry it already knows how to discard.
"""

from __future__ import annotations

from typing import Any

import numpy as np
import pytest

from baselith.core.cache.redis_cache import RedisTTLCache
from baselith.core.cache.redis_vector import RedisVectorCache
from baselith.core.utils import jsoncodec

pytestmark = [pytest.mark.unit]


class _Pipeline:
    def __init__(self, store: dict[str, bytes]) -> None:
        self._store = store
        self._ops: list[tuple[str, tuple[Any, ...]]] = []

    def setex(self, key: str, ttl: int, value: bytes) -> None:
        self._ops.append(("set", (key, value)))

    def get(self, key: str) -> None:
        self._ops.append(("get", (key,)))

    def pttl(self, key: str) -> None:
        self._ops.append(("pttl", (key,)))

    async def execute(self) -> list[Any]:
        out: list[Any] = []
        for op, args in self._ops:
            if op == "set":
                self._store[args[0]] = args[1]
                out.append(True)
            elif op == "get":
                out.append(self._store.get(args[0]))
            else:
                out.append(600_000)
        return out


class _FakeRedis:
    def __init__(self) -> None:
        self.store: dict[str, bytes] = {}

    def pipeline(self, transaction: bool = True) -> _Pipeline:
        return _Pipeline(self.store)

    async def setex(self, key: str, ttl: int, value: bytes) -> None:
        self.store[key] = value

    async def get(self, key: str) -> bytes | None:
        return self.store.get(key)

    async def mget(self, keys: list[str]) -> list[bytes | None]:
        return [self.store.get(k) for k in keys]

    async def delete(self, *keys: str) -> None:
        for key in keys:
            self.store.pop(key, None)


def _vector(dim: int = 1024) -> np.ndarray:
    rng = np.random.default_rng(7)
    vec = rng.standard_normal(dim).astype(np.float32)
    return vec / np.linalg.norm(vec)


def _cache(client: _FakeRedis | None = None) -> RedisVectorCache:
    return RedisVectorCache(
        client or _FakeRedis(), prefix="t:embed:v2:1024", default_ttl=60
    )


def test_the_binary_form_is_a_fraction_of_the_json_form() -> None:
    vec = _vector()
    json_form = RedisTTLCache(_FakeRedis(), prefix="t")._serialize_value(vec)
    binary = _cache()._serialize_value(vec)

    assert len(binary) == 1 + 4 * 1024
    assert len(json_form) > 4 * len(binary)


def test_a_vector_round_trips_exactly_as_a_writable_float32_array() -> None:
    cache, vec = _cache(), _vector()

    back = cache._deserialize_value(cache._serialize_value(vec))

    assert back.dtype == np.float32 and np.array_equal(back, vec)
    back[0] = 0.0  # callers normalize in place: the array must be writable
    assert back[0] == 0.0


def test_a_python_list_of_floats_is_stored_as_float32_too() -> None:
    cache = _cache()
    back = cache._deserialize_value(cache._serialize_value([0.25, 0.5, -1.0]))
    assert back.tolist() == [0.25, 0.5, -1.0]


def test_the_reader_still_accepts_an_entry_written_as_json() -> None:
    legacy = jsoncodec.dumps(_vector(8).tolist())
    back = _cache()._deserialize_value(legacy)
    assert back == pytest.approx(_vector(8).tolist())


def test_a_value_that_is_not_a_vector_keeps_the_generic_format() -> None:
    cache = _cache()
    for value in ({"a": 1}, "text", [[1.0, 2.0], [3.0, 4.0]]):
        stored = cache._serialize_value(value)
        assert stored[:1] != b"\x00"
        assert cache._deserialize_value(stored) == value


def test_a_json_document_never_begins_with_the_marker_byte() -> None:
    for value in ([1.0], {"a": 1}, "x", 3, None):
        assert jsoncodec.dumps(value)[:1] != b"\x00"


async def test_get_and_set_round_trip_through_redis() -> None:
    client = _FakeRedis()
    cache = _cache(client)
    vec = _vector()

    await cache.set("k", vec)
    assert next(iter(client.store.values()))[:1] == b"\x00"
    got = await cache.get("k")

    assert np.array_equal(got, vec)


async def test_the_batch_paths_use_the_same_format() -> None:
    client = _FakeRedis()
    cache = _cache(client)
    items = [(f"k{i}", _vector(16) * (i + 1)) for i in range(3)]

    await cache.set_many(items)
    got = await cache.get_many([k for k, _ in items] + ["missing"])

    assert got[3] is None
    for (_, vec), back in zip(items, got, strict=False):
        assert np.array_equal(back, vec)


async def test_an_old_replica_discards_a_binary_entry_as_corrupt_and_misses() -> None:
    """What a JSON-only cache does with the new format during a rolling deploy."""
    client = _FakeRedis()
    await _cache(client).set("k", _vector(16))

    old = RedisTTLCache(client, prefix="t:embed:v2:1024", default_ttl=60)
    assert await old.get("k") is None  # a miss, not an error
    assert client.store == {}  # and the entry is gone: the next write replaces it


def test_the_embedder_writes_under_a_versioned_prefix() -> None:
    import inspect

    from baselith.core.nlp import models

    assert ":embed:v2:" in inspect.getsource(models.CachedEmbedder.__init__)
