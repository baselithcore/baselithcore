"""The standard RAG handler applies the relevance floor and query condensation.

Both are off by default, and the off path must be the code that shipped before
them: the same search call, the same prompt. With them on, the floor decides
between answering and the fixed "not found" reply (no model call), and
condensation changes only the text that is embedded and re-ranked, never the
question the prompt carries.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from baselith.core.observability import telemetry
from baselith.core.orchestration.handlers.rag import (
    RAG_NOT_FOUND_MESSAGE,
    StandardRagHandler,
)
from baselith.core.orchestration.handlers.rag_stream import StandardRagStreamHandler

HISTORY = "User: How do I reset the router?\nAssistant: Hold the button."


def _hit(doc_id: str, score: Any, text: str = "chunk") -> Any:
    return SimpleNamespace(
        document=SimpleNamespace(
            id=doc_id, content=text, metadata={"document_id": doc_id}
        ),
        score=score,
    )


class _Store:
    def __init__(self, hits: list[Any]) -> None:
        self.hits = hits
        self.calls: list[dict[str, Any]] = []

    async def search(self, **kwargs: Any) -> list[Any]:
        self.calls.append(kwargs)
        return self.hits


class _Embedder:
    def __init__(self) -> None:
        self.texts: list[str] = []

    async def encode(self, text: str) -> list[float]:
        self.texts.append(text)
        return [0.1, 0.2]


class _LLM:
    def __init__(self) -> None:
        self.prompts: list[str] = []

    async def generate_response(self, prompt: Any, **kwargs: Any) -> str:
        self.prompts.append(str(prompt))
        return "answer"

    async def generate_response_stream(
        self, prompt: Any, **kwargs: Any
    ) -> AsyncIterator[str]:
        self.prompts.append(str(prompt))
        yield "answer"


def _build(
    hits: list[Any], **settings: Any
) -> tuple[StandardRagHandler, _Store, _Embedder, _LLM]:
    store, embedder, llm = _Store(hits), _Embedder(), _LLM()
    config = SimpleNamespace(enable_reranking=True, final_top_k=5, **settings)
    handler = StandardRagHandler(
        vector_store=store, llm_service=llm, config=config, embedder=embedder
    )
    return handler, store, embedder, llm


_HITS = [_hit("a", 0.9, "strong"), _hit("b", 0.4, "middling"), _hit("c", 0.1, "weak")]


class TestOffIsTheShippedBehaviour:
    async def test_defaults_search_with_the_question_and_keep_every_hit(self) -> None:
        handler, store, embedder, _ = _build(_HITS)

        results, _, sources = await handler.retrieve(
            "and the modem?", {"history_text": HISTORY}
        )

        assert embedder.texts == ["and the modem?"]
        assert store.calls[0]["query_text"] == "and the modem?"
        assert len(results) == 3
        assert len(sources) == 3

    async def test_explicit_off_and_zero_are_the_same_as_unset(self) -> None:
        handler, store, embedder, _ = _build(
            _HITS, min_relevance_score=0.0, query_condensation="off"
        )

        results, _, _ = await handler.retrieve("q?", {"history_text": HISTORY})

        assert embedder.texts == ["q?"]
        assert len(results) == 3

    async def test_a_mock_config_reads_as_not_configured(self) -> None:
        # Existing suites build the config as a MagicMock, which answers every
        # attribute with a truthy object: neither setting may turn on.
        store, embedder = _Store(_HITS), _Embedder()
        config = MagicMock()
        config.enable_reranking = False
        config.final_top_k = 3
        handler = StandardRagHandler(
            vector_store=store, llm_service=_LLM(), config=config, embedder=embedder
        )

        results, _, _ = await handler.retrieve("q?", {"history_text": HISTORY})

        assert embedder.texts == ["q?"]
        assert len(results) == 3


class TestRelevanceFloor:
    async def test_weak_chunks_never_reach_the_prompt(self) -> None:
        handler, _, _, llm = _build(_HITS, min_relevance_score=0.5)

        result = await handler.handle("q?", {})

        assert result["metadata"]["rag_retrieved"] == 1
        assert [s["document_id"] for s in result["sources"]] == ["a"]
        assert "strong" in llm.prompts[0]
        assert "middling" not in llm.prompts[0]
        assert "weak" not in llm.prompts[0]

    async def test_nothing_left_is_the_not_found_reply_without_a_model_call(
        self,
    ) -> None:
        handler, _, _, llm = _build(_HITS, min_relevance_score=0.95)

        result = await handler.handle("q?", {})

        assert result["response"] == RAG_NOT_FOUND_MESSAGE
        assert result["sources"] == []
        assert llm.prompts == []

    async def test_the_stream_gets_the_not_found_reply_too(self) -> None:
        handler, _, _, llm = _build(_HITS, min_relevance_score=0.95)

        chunks = [
            c
            async for c in StandardRagStreamHandler(rag_handler=handler).handle(
                "q?", {}
            )
        ]

        assert chunks == [RAG_NOT_FOUND_MESSAGE]
        assert llm.prompts == []

    async def test_the_floor_cuts_after_the_top_k_slice(self) -> None:
        hits = [_hit(f"d{n}", 0.9 - n * 0.1) for n in range(6)]
        handler, _, _, _ = _build(hits, min_relevance_score=0.0)
        handler.config.final_top_k = 2

        results, _, _ = await handler.retrieve("q?", {})

        assert [r.document.id for r in results] == ["d0", "d1"]

    async def test_a_store_that_does_not_score_is_not_emptied(self) -> None:
        handler, _, _, _ = _build(
            [_hit("a", None), _hit("b", None)], min_relevance_score=0.9
        )

        results, _, _ = await handler.retrieve("q?", {})

        assert len(results) == 2

    async def test_drops_are_counted(self) -> None:
        handler, _, _, _ = _build(_HITS, min_relevance_score=0.5)
        before = telemetry.snapshot()["counters"].get("rag.floor_dropped", 0)

        await handler.retrieve("q?", {})

        assert telemetry.snapshot()["counters"]["rag.floor_dropped"] == before + 2


class TestQueryCondensation:
    async def test_the_search_text_is_condensed_and_the_prompt_is_not(self) -> None:
        handler, store, embedder, llm = _build(_HITS, query_condensation="concat")

        await handler.handle("and the modem?", {"history_text": HISTORY})

        condensed = "and the modem?\nHow do I reset the router?"
        assert embedder.texts == [condensed]
        assert store.calls[0]["query_text"] == condensed
        assert "Question: and the modem?\n\nAnswer:" in llm.prompts[0]
        assert "Hold the button." in llm.prompts[0]  # history still in the prompt

    async def test_a_first_turn_is_searched_as_typed(self) -> None:
        handler, _, embedder, _ = _build(_HITS, query_condensation="concat")

        await handler.retrieve("and the modem?", {"history_text": ""})
        await handler.retrieve("and the modem?", {})

        assert embedder.texts == ["and the modem?", "and the modem?"]

    async def test_the_word_limit_comes_from_the_setting(self) -> None:
        handler, _, embedder, _ = _build(
            _HITS, query_condensation="concat", query_condensation_max_words=2
        )

        await handler.retrieve("one two three", {"history_text": HISTORY})

        assert embedder.texts == ["one two three"]

    async def test_a_history_that_is_not_text_is_ignored(self) -> None:
        handler, _, embedder, _ = _build(_HITS, query_condensation="concat")

        await handler.retrieve("q?", {"history_text": ["User: x"]})

        assert embedder.texts == ["q?"]

    async def test_a_prefetch_searches_with_the_same_text_as_the_handler(self) -> None:
        handler, store, embedder, _ = _build(_HITS, query_condensation="concat")
        stream = StandardRagStreamHandler(rag_handler=handler)
        context = {"history_text": HISTORY}

        await stream.prefetch("and the modem?", dict(context))
        _ = [c async for c in stream.handle("and the modem?", dict(context))]

        assert len(set(embedder.texts)) == 1
        assert {c["query_text"] for c in store.calls} == set(embedder.texts)


class TestFloorAndCondensationTogether:
    async def test_a_follow_up_survives_the_floor_when_the_search_text_carries_the_topic(
        self,
    ) -> None:
        # A store whose score depends on the text it was asked about: the bare
        # follow-up scores low, the condensed one scores high.
        class _TopicStore(_Store):
            async def search(self, **kwargs: Any) -> list[Any]:
                self.calls.append(kwargs)
                score = 0.8 if "router" in kwargs["query_text"] else 0.1
                return [_hit("a", score, "router reset steps")]

        def build(**settings: Any) -> StandardRagHandler:
            return StandardRagHandler(
                vector_store=_TopicStore([]),
                llm_service=_LLM(),
                config=SimpleNamespace(
                    enable_reranking=True,
                    final_top_k=5,
                    min_relevance_score=0.5,
                    **settings,
                ),
                embedder=_Embedder(),
            )

        context = {"history_text": HISTORY}
        bare = await build().handle("and the modem?", context)
        condensed = await build(query_condensation="concat").handle(
            "and the modem?", context
        )

        assert bare["response"] == RAG_NOT_FOUND_MESSAGE
        assert condensed["metadata"]["rag_retrieved"] == 1


@pytest.fixture(autouse=True)
def _sanitize_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BASELITH_SANITIZE_EXTERNAL_CONTENT", raising=False)
