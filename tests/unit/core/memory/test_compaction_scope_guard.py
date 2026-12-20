"""Compaction never folds one owner's memories into another's reach.

A summary is a new item built from several others, and the compressor does not
stamp it with an owner. Folding two users' memories therefore writes one summary
of both texts that is recallable by both -- or, unstamped, by every caller of the
tenant -- and then deletes the originals. Nothing schedules compaction today;
these tests keep it safe for whoever does.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from baselith.core.memory.manager import AgentMemory
from baselith.core.memory.mixins.optimization import MemoryCompactionUnsupported
from baselith.core.memory.mixins.search import RecallScope
from baselith.core.memory.providers import InMemoryProvider
from baselith.core.memory.types import MemoryItem, MemoryType

pytestmark = pytest.mark.unit


def _old(text: str, scope: str | None) -> MemoryItem:
    """A memory the relevance calculator puts in the *compress* bucket."""
    return MemoryItem(
        content=text,
        memory_type=MemoryType.EPISODIC,
        created_at=datetime.now(UTC) - timedelta(days=12),
        score=0.5,
        metadata={"memory_scope": scope} if scope else {},
    )


def _llm() -> Any:
    llm = MagicMock()
    llm.generate_response = AsyncMock(return_value="one summary")
    return llm


async def _memory(*items: MemoryItem) -> tuple[AgentMemory, InMemoryProvider]:
    provider = InMemoryProvider()
    for item in items:
        await provider.add(item)
    return AgentMemory(provider=provider, llm_service=_llm()), provider


@pytest.mark.parametrize(
    "scopes",
    [
        ("user:alice", "user:bob"),
        ("user:alice", None),
        ("conversation:c1", "user:alice"),
    ],
)
async def test_a_batch_that_mixes_owners_is_refused_and_untouched(
    scopes: tuple[str | None, str | None],
) -> None:
    memory, provider = await _memory(_old("a", scopes[0]), _old("b", scopes[1]))
    before = dict(provider._checkpoints)

    with pytest.raises(MemoryCompactionUnsupported, match="owners"):
        await memory._enumerate_for_compression(10)
    assert await memory.compress_old_memories() is None

    assert provider._checkpoints == before
    memory.llm_service.generate_response.assert_not_awaited()


async def test_a_single_owner_batch_compacts_and_the_summary_keeps_the_owner() -> None:
    memory, provider = await _memory(
        _old("alice one", "user:alice"), _old("alice two", "user:alice")
    )

    result = await memory.compress_old_memories()

    assert result is not None
    (summary,) = [
        i for i in provider._checkpoints.values() if i.metadata.get("is_summary")
    ]
    assert summary.metadata["memory_scope"] == "user:alice"
    # The summary is private to its owner: nobody else's recall admits it.
    assert RecallScope(key="user:alice").admits(summary)
    assert not RecallScope(key="user:bob").admits(summary)
    assert not RecallScope(key=None).admits(summary)


async def test_a_shared_only_batch_stays_shared() -> None:
    memory, provider = await _memory(_old("one", None), _old("two", None))

    assert await memory.compress_old_memories() is not None

    (summary,) = [
        i for i in provider._checkpoints.values() if i.metadata.get("is_summary")
    ]
    assert "memory_scope" not in summary.metadata
    assert RecallScope(key="user:bob").admits(summary)


async def test_an_empty_store_is_not_a_mixed_batch() -> None:
    memory, _ = await _memory()

    result = await memory.compress_old_memories()

    assert result is not None and result.original_count == 0
