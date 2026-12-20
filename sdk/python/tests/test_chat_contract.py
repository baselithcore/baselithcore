"""The chat contract the server publishes: response fields and stream frames.

``POST /chat`` answers a run paused for human approval with ``run_id``,
``awaiting_approval`` and ``pending_approval``; ``POST /chat/stream`` can carry
named events besides ``done`` and ``error`` (``reset`` when a run resumes,
``sources`` when the client asked for citations). A decoder that read every
frame it did not know as answer text would put that JSON inside the answer.
"""

import httpx
import pytest
from baselith_sdk import BaselithClient, ChatResponse
from baselith_sdk.client import ChatStreamError, _aiter_sse_chunks, _iter_sse_chunks

BASE = "https://api.test"

_PAUSED = {
    "answer": "Waiting for approval.",
    "run_id": "run-7",
    "awaiting_approval": True,
    "pending_approval": {"tool_name": "send_email", "category": "external_side_effect"},
}


def _client(handler) -> BaselithClient:
    return BaselithClient(BASE, api_key="k", transport=httpx.MockTransport(handler))


# === ChatResponse carries the approval pause ===


def test_chat_response_defaults_describe_an_ordinary_answer():
    resp = ChatResponse.model_validate({"answer": "hi"})

    assert resp.run_id is None
    assert resp.awaiting_approval is False
    assert resp.pending_approval is None


def test_chat_returns_the_paused_run_fields():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_PAUSED)

    with _client(handler) as c:
        resp = c.chat("send the report")

    assert resp.awaiting_approval is True
    assert resp.run_id == "run-7"
    assert resp.pending_approval == {
        "tool_name": "send_email",
        "category": "external_side_effect",
    }


def test_chat_response_keeps_unknown_server_fields():
    resp = ChatResponse.model_validate({"answer": "hi", "something_new": 1})

    assert resp.model_extra == {"something_new": 1}


# === the chat stream ignores frames it does not know ===


def _decode(raw: list[str]) -> list[str]:
    return list(_iter_sse_chunks(iter(raw)))


def test_a_reset_frame_is_not_answer_text():
    raw = [
        'event: reset\ndata: {"reason":"regenerated"}\n\n',
        "id: 1\ndata: Hello\n\nid: 2\ndata:  world\n\n",
        "id: 3\nevent: done\ndata: [DONE]\n\n",
    ]

    assert _decode(raw) == ["Hello", " world"]


def test_a_sources_frame_is_not_answer_text():
    raw = [
        "id: 1\ndata: Hello\n\n",
        'id: 2\nevent: sources\ndata: {"sources":[{"source":"a.pdf"}]}\n\n',
        "id: 3\nevent: done\ndata: [DONE]\n\n",
    ]

    assert _decode(raw) == ["Hello"]


def test_any_unknown_named_event_is_skipped_even_with_multiline_data():
    raw = ["event: progress\ndata: line one\ndata: line two\n\ndata: kept\n\n"]

    assert _decode(raw) == ["kept"]


def test_a_frame_with_no_event_field_or_event_message_is_answer_text():
    raw = ["data: a\n\nevent: message\ndata: b\n\nevent:\ndata: c\n\n"]

    assert _decode(raw) == ["a", "b", "c"]


def test_an_unknown_event_split_across_reads_is_still_skipped():
    raw = ["event: sou", 'rces\ndata: {"sources"', ":[]}\n\ndata: ok\n\n"]

    assert _decode(raw) == ["ok"]


def test_an_unterminated_unknown_event_at_the_end_is_dropped():
    assert _decode(["data: ok\n\nevent: sources\ndata: {}"]) == ["ok"]


def test_done_still_ends_the_stream_after_an_unknown_event():
    raw = ["event: reset\ndata: {}\n\nevent: done\ndata: [DONE]\n\ndata: never\n\n"]

    assert _decode(raw) == []


def test_error_still_raises_after_an_unknown_event():
    raw = ["event: reset\ndata: {}\n\nevent: error\ndata: stream failed\n\n"]

    with pytest.raises(ChatStreamError):
        _decode(raw)


def test_chat_stream_end_to_end_skips_reset_and_sources():
    body = (
        'event: reset\ndata: {"reason":"regenerated"}\n\n'
        "id: 1\ndata: Hello\n\n"
        "id: 2\ndata:  there\n\n"
        'id: 3\nevent: sources\ndata: {"sources":[]}\n\n'
        "id: 4\nevent: done\ndata: [DONE]\n\n"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=body)

    with _client(handler) as c:
        assert "".join(c.chat_stream("q")) == "Hello there"


@pytest.mark.asyncio
async def test_async_decoder_skips_unknown_named_events():
    async def raw():
        for piece in [
            'event: reset\ndata: {"reason":"regenerated"}\n\n',
            "data: Hello\n\n",
            'event: sources\ndata: {"sources":[]}\n\n',
            "event: done\ndata: [DONE]\n\n",
        ]:
            yield piece

    assert [c async for c in _aiter_sse_chunks(raw())] == ["Hello"]
