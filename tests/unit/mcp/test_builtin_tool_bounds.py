"""What an MCP client may name when it searches or writes the knowledge base.

The store isolates tenants on its own. Inside one tenant it holds more than the
knowledge base, so the built-in tools bound a client the way the HTTP knowledge
API does: an exposed collection or the default one, a capped number of hits,
and no payload key the store owns.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from baselith.core.config.knowledge import KnowledgeApiConfig
from baselith.core.mcp import _builtin_tools
from baselith.core.services.vectorstore._indexing import RESERVED_PAYLOAD_KEYS

SERVICE = "baselith.core.services.vectorstore.service.get_vectorstore_service"
INGEST = "baselith.core.services.vectorstore.knowledge.ingest_document"
KNOWLEDGE = "baselith.core.config.knowledge.get_knowledge_config"


@pytest.fixture(autouse=True)
def _embedder() -> Any:
    fake = MagicMock()
    fake.encode = AsyncMock(return_value=[[0.1, 0.2, 0.3]])
    with patch("baselith.core.nlp.models.get_embedder", return_value=fake):
        yield fake


@pytest.fixture(autouse=True)
def _exposed() -> Any:
    config = KnowledgeApiConfig(KNOWLEDGE_COLLECTIONS="handbook,faq")
    with patch(KNOWLEDGE, return_value=config):
        yield config


def _searching() -> tuple[Any, Any]:
    search = AsyncMock(return_value=[])
    service = MagicMock()
    service.search = search
    return search, patch(SERVICE, return_value=service)


@pytest.mark.parametrize("name", ["user_memory", "tool_index", "", "Handbook", "*"])
async def test_a_search_cannot_name_a_collection_nobody_exposed(name: str) -> None:
    search, patched = _searching()
    with patched:
        results = await _builtin_tools.search_knowledge_base("q", collection=name)
    assert len(results) == 1 and "not exposed" in results[0]["error"]
    search.assert_not_awaited()


async def test_a_search_may_name_an_exposed_collection() -> None:
    search, patched = _searching()
    with patched:
        assert await _builtin_tools.search_knowledge_base("q", collection="faq") == []
    assert search.await_args.kwargs["collection_name"] == "faq"


@pytest.mark.parametrize(
    ("asked", "served"),
    [(10_000, 50), (51, 50), (50, 50), (7, 7), (0, 5), (-3, 5), (None, 5), (True, 5)],
)
async def test_the_number_of_hits_is_the_clients_within_a_ceiling(
    asked: Any, served: int
) -> None:
    search, patched = _searching()
    with patched:
        await _builtin_tools.search_knowledge_base("q", top_k=asked)
    assert search.await_args.kwargs["k"] == served


async def test_a_number_that_is_not_one_falls_back_to_the_default() -> None:
    search, patched = _searching()
    with patched:
        await _builtin_tools.search_knowledge_base("q", top_k="999")  # type: ignore[arg-type]
    assert search.await_args.kwargs["k"] == 5


async def test_a_document_cannot_be_written_where_nobody_exposed() -> None:
    with patch(INGEST, new=AsyncMock()) as ingest:
        result = await _builtin_tools.index_document("text", collection="user_memory")
    assert result["status"] == "error" and "not exposed" in result["error"]
    ingest.assert_not_awaited()


@pytest.mark.parametrize("key", sorted(RESERVED_PAYLOAD_KEYS))
async def test_metadata_may_not_carry_a_key_the_store_owns(key: str) -> None:
    """``tenant_id`` is what isolation reads; ``ingestion_chunks`` replaces the text."""
    with patch(INGEST, new=AsyncMock()) as ingest:
        result = await _builtin_tools.index_document("text", metadata={key: "x"})
    assert result["status"] == "error" and key in result["error"]
    ingest.assert_not_awaited()


async def test_ordinary_metadata_reaches_the_pipeline() -> None:
    done = MagicMock(chunks=2, document_id="d1")
    with patch(INGEST, new=AsyncMock(return_value=done)) as ingest:
        result = await _builtin_tools.index_document(
            "text", metadata={"author": "ann"}, collection="handbook"
        )
    assert result["status"] == "indexed"
    assert ingest.await_args.kwargs == {
        "metadata": {"author": "ann"},
        "collection": "handbook",
    }
