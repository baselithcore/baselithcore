"""The RAG answer contract: ``sources`` are citation dicts, end to end.

``ChatResponse.sources`` is ``list[dict] | None``. The standard RAG handler
used to return file names (``list[str]``), so a non-streaming chat with hits
failed response validation after the LLM call and after the turn was recorded.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from baselith.core.models.chat import ChatRequest, ChatResponse
from baselith.core.orchestration.handlers import rag
from baselith.core.orchestration.handlers.rag import (
    StandardRagHandler,
    build_rag_sources,
)
from baselith.core.orchestration.handlers.rag_stream import StandardRagStreamHandler
from baselith.core.services.chat.service import (
    ChatService,
    ChatServiceConfig,
    response_sources,
)


def _hit(doc_id: str, score: float, text: str = "chunk", **meta: Any) -> Any:
    return SimpleNamespace(
        document=SimpleNamespace(
            id=doc_id, content=text, metadata={"document_id": doc_id, **meta}
        ),
        score=score,
    )


class _Store:
    def __init__(self, hits: list[Any]) -> None:
        self.hits = hits

    async def search(self, **kwargs: Any) -> list[Any]:
        return self.hits


class _Embedder:
    async def encode(self, query: str) -> list[float]:
        return [0.1, 0.2]


class _LLM:
    async def generate_response(self, prompt: Any, **kwargs: Any) -> str:
        return "Paris is the capital."

    async def generate_response_stream(
        self, prompt: Any, **kwargs: Any
    ) -> AsyncIterator[str]:
        yield "Paris"


def _handler(hits: list[Any]) -> StandardRagHandler:
    return StandardRagHandler(
        vector_store=_Store(hits),
        llm_service=_LLM(),
        config=SimpleNamespace(enable_reranking=False, final_top_k=5),
        embedder=_Embedder(),
    )


_HITS = [
    _hit("a", 0.9, "Paris is the capital of France.", source="docs/a.md", title="A"),
    _hit("b", 0.8, "Lyon is a city.", source="docs/b.md", chunk_index=2, page=7),
    _hit("a", 0.7, "France is in Europe.", source="docs/a.md", chunk_index=4),
]


class TestBuildRagSources:
    def test_one_entry_per_document_best_score_kept(self) -> None:
        sources = build_rag_sources(_HITS)

        assert sources == [
            {"source": "docs/a.md", "document_id": "a", "title": "A", "score": 0.9},
            {
                "source": "docs/b.md",
                "document_id": "b",
                "score": 0.8,
                "chunk_index": 2,
                "page": 7,
            },
        ]

    def test_a_better_later_chunk_replaces_the_locator_fields(self) -> None:
        hits = [
            _hit("a", 0.5, chunk_index=1, page=3),
            _hit("a", 0.9, chunk_index=6, pages=[11, 12]),
        ]
        assert build_rag_sources(hits) == [
            {
                "source": "a",
                "document_id": "a",
                "score": 0.9,
                "chunk_index": 6,
                "page": 11,
            }
        ]

    def test_every_entry_validates_as_a_chat_response_source(self) -> None:
        ChatResponse(answer="x", sources=build_rag_sources(_HITS))


class TestHandlerResult:
    async def test_hits_return_dict_sources_and_grounding_text(self) -> None:
        result = await _handler(_HITS).handle("capital of France?", {})

        assert all(isinstance(s, dict) for s in result["sources"])
        assert [s["document_id"] for s in result["sources"]] == ["a", "b"]
        grounding = result[rag._GROUNDING_CONTEXT_KEY]
        assert "Paris is the capital of France." in grounding
        assert "Lyon is a city." in grounding

    def test_the_private_key_matches_the_guard_pipeline(self) -> None:
        from baselith.core.orchestration.guard_pipeline import GROUNDING_CONTEXT_KEY

        assert rag._GROUNDING_CONTEXT_KEY == GROUNDING_CONTEXT_KEY

    async def test_groundedness_judges_retrieved_text_not_file_names(self) -> None:
        from baselith.core.orchestration import guard_groundedness

        result = await _handler(_HITS).handle("capital of France?", {})
        judged = guard_groundedness._sources_text(result)

        assert judged is not None
        assert "Paris is the capital of France." in judged
        assert "docs/a.md" not in judged

    async def test_stream_handler_exposes_dict_sources(self) -> None:
        context: dict[str, Any] = {}
        handler = StandardRagStreamHandler(rag_handler=_handler(_HITS))

        chunks = [c async for c in handler.handle("q", context)]

        assert chunks == ["Paris"]
        assert [s["source"] for s in context["sources"]] == ["docs/a.md", "docs/b.md"]


class TestChatServiceEdge:
    def test_legacy_string_sources_are_wrapped(self) -> None:
        assert response_sources(["a.md", {"source": "b"}]) == [
            {"source": "a.md"},
            {"source": "b"},
        ]
        assert response_sources("a.md") == [{"source": "a.md"}]
        assert response_sources(None) is None

    async def test_rag_hits_reach_a_valid_chat_response(self) -> None:
        """Handler with hits -> output guard -> non-stream ChatService path."""
        from baselith.core.orchestration.guard_pipeline import guard_output_async

        handler = _handler(_HITS)

        async def process(query: str, context: dict[str, Any]) -> dict[str, Any]:
            return await guard_output_async(await handler.handle(query, context))

        agent = MagicMock()
        agent.process = AsyncMock(side_effect=process)
        service = ChatService(
            config=ChatServiceConfig(history_enabled=False),
            plugin_registry=MagicMock(),
        )
        with patch.object(ChatService, "agent", new=agent):
            response = await service.handle_chat_async(
                ChatRequest(query="capital of France?")
            )

        assert response.answer == "Paris is the capital."
        assert response.sources is not None
        assert [s["source"] for s in response.sources] == ["docs/a.md", "docs/b.md"]
        assert "_grounding_context" not in response.model_dump()

    @pytest.mark.parametrize("sources", [["a.md", "b.md"], "a.md"])
    async def test_a_legacy_plugin_handler_does_not_fail(self, sources: Any) -> None:
        agent = MagicMock()
        agent.process = AsyncMock(return_value={"response": "ok", "sources": sources})
        service = ChatService(
            config=ChatServiceConfig(history_enabled=False),
            plugin_registry=MagicMock(),
        )
        with patch.object(ChatService, "agent", new=agent):
            response = await service.handle_chat_async(ChatRequest(query="q"))

        assert response.sources is not None
        assert response.sources[0] == {"source": "a.md"}
