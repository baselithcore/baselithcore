"""``ChatStream.sources``: the citations a streamed run left on its context.

The streaming RAG handler yields text only and records the cited documents on
the orchestration context (``context["sources"]``). The stream the chat service
returns must expose them, once the stream is drained, for every way a stream
can be opened: named run, unnamed run, streaming disabled.
"""

from __future__ import annotations

from typing import Any

import pytest

from baselith.core.models.chat import ChatRequest
from baselith.core.orchestration.checkpoint_memory import InMemoryCheckpointStore
from baselith.core.orchestration.orchestrator import Orchestrator
from baselith.core.services.chat.service import ChatService, ChatServiceConfig
from baselith.core.services.chat.stream_session import ChatStream

pytestmark = pytest.mark.unit

_SOURCES = [{"source": "manual.pdf", "document_id": "d1", "score": 0.9}]


class _Cites:
    """A stream handler that cites documents the way the RAG one does."""

    def __init__(self, sources: Any) -> None:
        self.sources = sources

    async def handle(self, query: str, context: dict[str, Any]) -> Any:
        if self.sources is not None:
            context["sources"] = self.sources
        for word in ("the ", "answer"):
            yield word


def _service(
    monkeypatch: pytest.MonkeyPatch, sources: Any, **config: Any
) -> ChatService:
    orch = Orchestrator(checkpoint_store=InMemoryCheckpointStore())
    orch._stream_handlers["s"] = _Cites(sources)

    async def classify(query: str) -> str:
        return "s"

    monkeypatch.setattr(orch, "classify_intent_async", classify)
    service = ChatService(config=ChatServiceConfig(history_enabled=False, **config))
    service._agent = orch
    return service


async def _drain(stream: Any) -> str:
    return "".join([chunk async for chunk in stream])


@pytest.mark.parametrize("run_id", [None, "chat-1"])
async def test_a_drained_stream_exposes_the_sources_it_cited(
    monkeypatch: pytest.MonkeyPatch, run_id: str | None
) -> None:
    service = _service(monkeypatch, _SOURCES)

    stream = await service.handle_chat_stream_async(
        ChatRequest(query="q"), run_id=run_id
    )

    assert isinstance(stream, ChatStream)
    assert stream.sources is None  # nothing has run yet
    assert await _drain(stream) == "the answer"
    assert stream.sources == _SOURCES


@pytest.mark.parametrize("run_id", [None, "chat-2"])
async def test_a_stream_that_cited_nothing_has_no_sources(
    monkeypatch: pytest.MonkeyPatch, run_id: str | None
) -> None:
    service = _service(monkeypatch, None)

    stream = await service.handle_chat_stream_async(
        ChatRequest(query="q"), run_id=run_id
    )
    await _drain(stream)

    assert stream.sources is None


async def test_plain_string_sources_are_wrapped_like_the_chat_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service(monkeypatch, ["manual.pdf"])

    stream = await service.handle_chat_stream_async(ChatRequest(query="q"))
    await _drain(stream)

    assert stream.sources == [{"source": "manual.pdf"}]


async def test_a_replayed_run_has_no_sources(monkeypatch: pytest.MonkeyPatch) -> None:
    """The checkpoint records the answer, not the citations."""
    service = _service(monkeypatch, _SOURCES)
    req = ChatRequest(query="q")
    await _drain(await service.handle_chat_stream_async(req, run_id="chat-3"))

    again = await service.handle_chat_stream_async(req, run_id="chat-3")

    assert isinstance(again, ChatStream) and again.mode == "replayed"
    assert await _drain(again) == "the answer"
    assert again.sources is None


async def test_the_streaming_disabled_fallback_carries_the_response_sources(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service(monkeypatch, _SOURCES, streaming_enabled=False)

    async def answer(req: Any, **_: Any) -> Any:
        from baselith.core.models.chat import ChatResponse

        return ChatResponse(answer="whole", sources=_SOURCES)

    monkeypatch.setattr(service, "handle_chat_async", answer)

    stream = await service.handle_chat_stream_async(ChatRequest(query="q"))

    assert await _drain(stream) == "whole"
    assert getattr(stream, "sources", None) == _SOURCES
