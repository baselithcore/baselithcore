"""VectorMemoryProvider creates its collection before the first write.

It assumed the collection existed. On a fresh vector store (a new deployment)
every memory write then failed after three retries with Qdrant's
"Collection `agent_memory` doesn't exist", once per remembered event.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from baselith.core.memory.providers import VectorMemoryProvider
from baselith.core.memory.types import MemoryItem, MemoryType
from baselith.core.services.vectorstore.exceptions import (
    EmbeddingDimensionMismatchError,
    VectorStoreError,
)

pytestmark = pytest.mark.unit


def _provider(service: AsyncMock) -> VectorMemoryProvider:
    with patch(
        "baselith.core.memory.providers.get_vectorstore_service", return_value=service
    ):
        return VectorMemoryProvider(collection_name="agent_memory", embedder=object())


def _item(text: str = "m") -> MemoryItem:
    return MemoryItem(content=text, memory_type=MemoryType.EPISODIC)


async def test_the_collection_is_created_before_the_first_write_only() -> None:
    service = AsyncMock()
    calls: list[str] = []
    service.create_collection.side_effect = lambda **kw: calls.append("create")
    service.index.side_effect = lambda **kw: calls.append("index")
    provider = _provider(service)

    await provider.add(_item("a"))
    await provider.add_many([_item("b"), _item("c")])

    assert calls == ["create", "index", "index"]
    service.create_collection.assert_awaited_once_with(
        collection_name="agent_memory", lexical=False
    )


async def test_a_failed_creation_is_retried_and_the_write_still_runs() -> None:
    service = AsyncMock()
    service.create_collection.side_effect = [VectorStoreError("conflict"), None]
    provider = _provider(service)

    await provider.add(_item())
    await provider.add(_item())

    assert service.create_collection.await_count == 2
    assert service.index.await_count == 2


async def test_a_width_mismatch_is_not_swallowed() -> None:
    service = AsyncMock()
    service.create_collection.side_effect = EmbeddingDimensionMismatchError(
        "1024 != 1536"
    )
    provider = _provider(service)

    with pytest.raises(EmbeddingDimensionMismatchError):
        await provider.add(_item())
    service.index.assert_not_awaited()
