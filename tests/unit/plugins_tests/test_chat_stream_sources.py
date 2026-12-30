"""``POST /chat/stream`` can carry the run's citations as ``event: sources``.

The event is opt-in (``X-Baselith-Stream-Events: sources``): the SDKs and the
bundled UI read every frame that is not ``done``/``error`` as answer text, so an
unannounced frame would land inside the answer of every deployed client. The
service is stubbed; what is under test is the SSE layer.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

import baselith.plugins.api_routers.routes.chat as chat_module
from baselith.core.chat.stream_sources import STREAM_EVENTS_HEADER, sources_event
from baselith.core.services.chat.stream_session import ChatStream

pytestmark = pytest.mark.unit

_SOURCES = [{"source": "manual.pdf", "document_id": "d1", "score": 0.9}]
_OPT_IN = {STREAM_EVENTS_HEADER: "sources"}


class _Connected:
    async def is_disconnected(self) -> bool:
        return False


async def _chunks(*values: str) -> AsyncIterator[str]:
    for value in values:
        yield value


async def _failing() -> AsyncIterator[str]:
    yield "a"
    raise RuntimeError("provider down")


def _frames(source: AsyncIterator[str], **kwargs: Any) -> list[str]:
    async def run() -> list[str]:
        return [
            f
            async for f in chat_module.sse_stream(_Connected(), source, 30.0, **kwargs)
        ]

    return asyncio.run(run())


def _cites(event_id_seen: list[int] | None = None) -> Callable[[int], str | None]:
    def frame(event_id: int) -> str | None:
        if event_id_seen is not None:
            event_id_seen.append(event_id)
        return sources_event(_SOURCES, event_id)

    return frame


class TestFraming:
    def test_the_event_follows_the_last_chunk_and_precedes_done(self) -> None:
        frames = _frames(_chunks("a", "b"), sources=_cites())

        assert frames == [
            "id: 1\ndata: a\n\n",
            "id: 2\ndata: b\n\n",
            sources_event(_SOURCES, 3),
            "id: 4\n" + chat_module.SSE_DONE_EVENT,
        ]

    def test_nothing_cited_leaves_the_stream_as_it_was(self) -> None:
        plain = _frames(_chunks("a", "b"))

        assert _frames(_chunks("a", "b"), sources=lambda _id: None) == plain

    def test_no_reader_leaves_the_stream_as_it_was(self) -> None:
        assert _frames(_chunks("a"), sources=None) == [
            "id: 1\ndata: a\n\n",
            "id: 2\n" + chat_module.SSE_DONE_EVENT,
        ]

    def test_an_empty_stream_can_still_cite(self) -> None:
        assert _frames(_chunks(), sources=_cites()) == [
            sources_event(_SOURCES, 1),
            "id: 2\n" + chat_module.SSE_DONE_EVENT,
        ]

    def test_a_replay_continues_the_numbering_after_the_skipped_events(self) -> None:
        seen: list[int] = []

        frames = _frames(_chunks("a", "b", "c"), skip_events=2, sources=_cites(seen))

        assert seen == [4]
        assert frames[0] == "id: 3\ndata: c\n\n"
        assert frames[-2:] == [
            sources_event(_SOURCES, 4),
            "id: 5\n" + chat_module.SSE_DONE_EVENT,
        ]

    def test_a_failed_stream_sends_error_not_sources(self) -> None:
        frames = _frames(_failing(), sources=_cites())

        assert not any("event: sources" in f for f in frames)
        assert frames[-2].startswith("id: 2\nevent: error")
        assert frames[-1] == "id: 3\n" + chat_module.SSE_DONE_EVENT

    def test_a_gone_client_gets_no_sources(self) -> None:
        class _Gone:
            async def is_disconnected(self) -> bool:
                return True

        async def run() -> list[str]:
            return [
                f
                async for f in chat_module.sse_stream(
                    _Gone(), _chunks("a"), 30.0, sources=_cites()
                )
            ]

        assert asyncio.run(run()) == ["id: 1\n" + chat_module.SSE_DONE_EVENT]

    def test_a_timed_out_stream_gets_no_sources(self) -> None:
        async def slow() -> AsyncIterator[str]:
            yield "a"
            await asyncio.sleep(5)
            yield "b"

        async def run() -> list[str]:
            return [
                f
                async for f in chat_module.sse_stream(
                    _Connected(), slow(), 0.05, sources=_cites()
                )
            ]

        frames = asyncio.run(run())

        assert not any("event: sources" in f for f in frames)
        assert frames[-1].endswith(chat_module.SSE_DONE_EVENT)


def _client(
    monkeypatch: pytest.MonkeyPatch, stream: Any
) -> tuple[TestClient, MagicMock]:
    service = MagicMock()
    service.handle_chat_stream_async = AsyncMock(return_value=stream)
    monkeypatch.setattr(chat_module, "chat_service", service)

    async def anonymous(request: Request) -> str:
        return "u"

    app = FastAPI()
    app.include_router(chat_module.router)
    app.dependency_overrides[chat_module.require_user] = anonymous
    return TestClient(app), service


def _cited_stream(*chunks: str, sources: Any = _SOURCES) -> ChatStream:
    context: dict[str, Any] = {}

    async def source() -> AsyncIterator[str]:
        # What the RAG stream handler does: record the citations while running.
        if sources is not None:
            context["sources"] = sources
        for chunk in chunks:
            yield chunk

    return ChatStream(source(), run_id=None, mode="fresh", context=context)


class TestRoute:
    def test_a_client_that_opted_in_receives_the_citations(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client, _ = _client(monkeypatch, _cited_stream("the ", "answer"))

        response = client.post("/chat/stream", json={"query": "q"}, headers=_OPT_IN)

        assert response.text == (
            "id: 1\ndata: the \n\nid: 2\ndata: answer\n\n"
            + sources_event(_SOURCES, 3)
            + "id: 4\n"
            + chat_module.SSE_DONE_EVENT
        )

    def test_a_client_that_did_not_opt_in_receives_the_stream_it_always_did(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client, _ = _client(monkeypatch, _cited_stream("the ", "answer"))

        response = client.post("/chat/stream", json={"query": "q"})

        assert "sources" not in response.text
        assert response.text == (
            "id: 1\ndata: the \n\nid: 2\ndata: answer\n\nid: 3\n"
            + chat_module.SSE_DONE_EVENT
        )

    def test_other_tokens_in_the_header_do_not_opt_in(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client, _ = _client(monkeypatch, _cited_stream("x"))

        response = client.post(
            "/chat/stream", json={"query": "q"}, headers={STREAM_EVENTS_HEADER: "reset"}
        )

        assert "event: sources" not in response.text

    def test_an_opt_in_with_nothing_cited_gets_no_event(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client, _ = _client(monkeypatch, _cited_stream("x", sources=None))

        response = client.post("/chat/stream", json={"query": "q"}, headers=_OPT_IN)

        assert response.text == "id: 1\ndata: x\n\nid: 2\n" + chat_module.SSE_DONE_EVENT

    def test_a_service_double_that_is_a_plain_generator_cites_nothing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client, _ = _client(monkeypatch, _chunks("x"))

        response = client.post("/chat/stream", json={"query": "q"}, headers=_OPT_IN)

        assert response.text == "id: 1\ndata: x\n\nid: 2\n" + chat_module.SSE_DONE_EVENT

    def test_a_replayed_run_has_no_citations_to_send(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stream = ChatStream(_chunks("a", "b"), run_id="chat-x", mode="replayed")
        client, _ = _client(monkeypatch, stream)

        response = client.post(
            "/chat/stream",
            json={"query": "q"},
            headers={**_OPT_IN, "Last-Event-ID": "1"},
        )

        assert response.text == "id: 2\ndata: b\n\nid: 3\n" + chat_module.SSE_DONE_EVENT
