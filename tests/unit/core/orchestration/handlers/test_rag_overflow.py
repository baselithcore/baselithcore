"""A question over documents is asked again, smaller, when it does not fit the model."""

from __future__ import annotations

from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import pytest

from baselith.core.orchestration.handlers.rag import StandardRagHandler
from baselith.core.orchestration.handlers.rag_stream import StandardRagStreamHandler
from baselith.core.orchestration.tool_output import (
    UNTRUSTED_CLOSE_TAG,
    UNTRUSTED_OPEN_PREFIX,
)
from baselith.core.reasoning.overflow_recovery import USER_TEXT_CUT
from baselith.core.services.llm.errors import LLMContextOverflowError

pytestmark = pytest.mark.unit

RULE = "Never mention ACME in an answer."
QUERY = "What does the contract say about delivery?"


class _Model:
    """Rejects a prompt above ``limit`` characters, on both ways of asking."""

    def __init__(
        self, limit: int, chunks: tuple[str, ...] = ("the ", "answer")
    ) -> None:
        self.limit = limit
        self.chunks = chunks
        self.rejected = 0
        self.prompts: list[str] = []
        self.break_after: int | None = None

    def _read(self, prompt: str) -> None:
        if len(prompt) > self.limit:
            self.rejected += 1
            raise LLMContextOverflowError("prompt is too long", status_code=400)
        self.prompts.append(str(prompt))

    async def generate_response(self, prompt: str, **_: Any) -> str:
        self._read(prompt)
        return "".join(self.chunks)

    async def generate_response_stream(
        self, prompt: str, **_: Any
    ) -> AsyncIterator[str]:
        self._read(prompt)
        for index, chunk in enumerate(self.chunks):
            if index == self.break_after:
                raise LLMContextOverflowError("output too long", status_code=400)
            yield chunk


class _Store:
    def __init__(self, sizes: list[int]) -> None:
        self.searches = 0
        self.hits = [
            SimpleNamespace(
                document=SimpleNamespace(
                    id=f"d{n}",
                    content=f"passage {n} " + "word " * (size // 5),
                    metadata={},
                ),
                score=1.0 - n / 10,
            )
            for n, size in enumerate(sizes)
        ]

    async def search(self, **_: Any) -> list[Any]:
        self.searches += 1
        return list(self.hits)


class _Embedder:
    async def encode(self, _text: Any, **_: Any) -> list[float]:
        return [0.1]


def _handler(model: _Model, sizes: list[int]) -> tuple[StandardRagHandler, _Store]:
    store = _Store(sizes)
    config = SimpleNamespace(final_top_k=5, enable_reranking=False)
    return (
        StandardRagHandler(
            vector_store=store, llm_service=model, config=config, embedder=_Embedder()
        ),
        store,
    )


def _history(answer: int, user: int = 0) -> str:
    return (
        f"User: {'a' * user} {RULE} {'b' * user}\nAssistant: {'noted ' * (answer // 6)}\n\n"
        "User: and the price?\nAssistant: Ten euros."
    )


def _balanced(prompt: str) -> bool:
    return prompt.count(UNTRUSTED_OPEN_PREFIX) == prompt.count(UNTRUSTED_CLOSE_TAG)


async def test_the_lowest_ranked_documents_go_first() -> None:
    model = _Model(5000)
    handler, store = _handler(model, [2000] * 5)

    result = await handler.handle(QUERY, {"history_text": _history(600)})

    assert result["response"] == "the answer"
    assert store.searches == 1
    (prompt,) = model.prompts
    assert "passage 0" in prompt and "passage 4" not in prompt
    assert RULE in prompt and QUERY in prompt
    left_out = result["metadata"]["shortened_to_fit"]["documents_left_out"]
    assert f"{left_out} less relevant documents" in prompt
    # What is cited, and what the answer is judged against, is what was read.
    assert [s["document_id"] for s in result["sources"]] == [
        f"d{n}" for n in range(5 - left_out)
    ]
    assert "passage 4" not in result["_grounding_context"]
    assert result["metadata"]["rag_retrieved"] == 5


async def test_old_answers_go_before_what_the_user_said() -> None:
    model = _Model(4000)
    handler, _ = _handler(model, [1000])

    result = await handler.handle(QUERY, {"history_text": _history(9000, user=300)})

    (prompt,) = model.prompts
    assert RULE in prompt and "passage 0" in prompt
    assert USER_TEXT_CUT not in prompt
    assert "parts of the conversation so far" in prompt
    assert prompt.index("User: ") < prompt.index("Assistant: [compacted]")
    assert _balanced(prompt)
    assert result["metadata"]["shortened_to_fit"] == {
        "documents_left_out": 0,
        "document_cut": False,
        "conversation_cut": True,
    }


async def test_what_the_user_said_is_cut_last_and_marked() -> None:
    model = _Model(5000)
    handler, _ = _handler(model, [100])

    await handler.handle(QUERY, {"history_text": _history(60, user=6000)})

    (prompt,) = model.prompts
    assert RULE not in prompt
    assert USER_TEXT_CUT.strip() in prompt
    assert _balanced(prompt)


async def test_one_long_document_loses_its_middle() -> None:
    model = _Model(5000)
    handler, _ = _handler(model, [12_000])

    result = await handler.handle(QUERY, {})

    (prompt,) = model.prompts
    assert "passage 0" in prompt and "truncated to fit the model" in prompt
    assert _balanced(prompt)
    assert result["metadata"]["shortened_to_fit"]["document_cut"] is True


async def test_a_request_that_fits_is_unchanged() -> None:
    model = _Model(10**9)
    handler, _ = _handler(model, [200] * 3)
    result = await handler.handle(QUERY, {"history_text": _history(60)})
    assert result["metadata"] == {"rag_retrieved": 3, "rerank_used": False}
    assert "Left out" not in model.prompts[0]


async def test_nothing_left_to_cut_is_still_an_error() -> None:
    model = _Model(10)
    handler, _ = _handler(model, [50])
    result = await handler.handle(QUERY, {})
    assert result["error"] is True
    assert model.rejected == 1


class TestStreaming:
    async def test_it_streams_the_answer_to_the_shorter_request(self) -> None:
        model = _Model(5000)
        handler, store = _handler(model, [2000] * 5)
        stream = StandardRagStreamHandler(rag_handler=handler)
        context: dict[str, Any] = {"history_text": _history(600)}

        chunks = [chunk async for chunk in stream.handle(QUERY, context)]

        assert chunks == ["the ", "answer"]
        assert model.rejected >= 1 and store.searches == 1
        assert "passage 4" not in model.prompts[0]
        assert "d4" not in [s["document_id"] for s in context["sources"]]

    async def test_an_answer_already_started_is_not_started_again(self) -> None:
        model = _Model(10**9)
        model.break_after = 1
        handler, _ = _handler(model, [2000] * 5)
        seen = []
        with pytest.raises(LLMContextOverflowError):
            async for chunk in StandardRagStreamHandler(rag_handler=handler).handle(
                QUERY, {}
            ):
                seen.append(chunk)
        assert seen == ["the "]
        assert len(model.prompts) == 1
