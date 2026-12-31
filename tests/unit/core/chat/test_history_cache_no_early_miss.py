"""Conversation history is state, not a recomputable cache entry.

The shared Redis cache treats an entry close to its expiry as a miss now and
then, so that one caller recomputes it ahead of the rest. For an answer cache
that is free. For history the miss read as an empty conversation, and the turn
recorded next replaced the stored ones.
"""

from __future__ import annotations

from typing import Any

import pytest

from baselith.core.chat import dependencies
from baselith.core.services.chat.utils.history import ChatHistoryManager


class _Pipeline:
    def __init__(self, client: _AlmostExpiredRedis) -> None:
        self._client = client
        self._calls: list[tuple[str, str]] = []

    def get(self, key: str) -> None:
        self._calls.append(("get", key))

    def pttl(self, key: str) -> None:
        self._calls.append(("pttl", key))

    async def execute(self) -> list[Any]:
        self._client.commands.extend(name for name, _ in self._calls)
        return [
            self._client.store.get(key) if name == "get" else 1
            for name, key in self._calls
        ]


class _AlmostExpiredRedis:
    """Every key has one millisecond left: the early miss is near certain."""

    def __init__(self) -> None:
        self.store: dict[str, bytes] = {}
        self.commands: list[str] = []

    def pipeline(self) -> _Pipeline:
        return _Pipeline(self)

    async def get(self, key: str) -> bytes | None:
        self.commands.append("get")
        return self.store.get(key)

    async def setex(self, key: str, _ttl: int, value: bytes) -> None:
        self.commands.append("setex")
        self.store[key] = value


@pytest.fixture
def redis_backend(monkeypatch) -> _AlmostExpiredRedis:
    client = _AlmostExpiredRedis()
    monkeypatch.setattr(dependencies, "CACHE_BACKEND", "redis")
    monkeypatch.setattr(dependencies, "_get_redis_client", lambda: client)
    return client


async def test_a_conversation_close_to_expiry_keeps_its_turns(redis_backend):
    cache = dependencies._build_cache(10, 3600, namespace="history")
    history = ChatHistoryManager(cache, max_turns=10)

    for turn in range(20):
        await history.append_turn(
            "conv", [], user_query=f"question {turn}", answer=f"answer {turn}"
        )
        turns, _ = await history.load("conv")
        assert len(turns) == min(turn + 1, 10)


async def test_history_reads_cost_one_command(redis_backend):
    cache = dependencies._build_cache(10, 3600, namespace="history")
    await cache.set("conv", {"turns": []})
    redis_backend.commands.clear()

    await cache.get("conv")

    assert redis_backend.commands == ["get"]


async def test_recomputable_layers_keep_the_early_refresh(redis_backend):
    cache = dependencies._build_cache(10, 3600, namespace="response")
    await cache.set("key", {"answer": "cached"})

    misses = 0
    for _ in range(50):
        misses += await cache.get("key") is None

    # One millisecond from expiry the early miss fires almost every time; this
    # is the stampede protection the answer cache is meant to have.
    assert misses > 40
