"""Runs the calling user started: attach, cancel, and learning the run's id."""

import json

import httpx
import pytest
from baselith_sdk import BaselithError, UserMessageEvent
from baselith_sdk.run_events import typed_run_event
from test_resources import _EVENTS, Recorder, aclient, ok, sync


def test_attach_run_reads_the_owner_feed():
    rec = Recorder(
        httpx.Response(200, text=_EVENTS, headers={"content-type": "text/event-stream"})
    )
    with sync(rec) as c:
        events = list(c.attach_run("r/1", last_event_id="e0"))
    assert rec.last.url.raw_path == b"/v1/agent/runs/r%2F1/events"
    assert rec.last.headers["last-event-id"] == "e0"
    assert [e.id for e in events] == ["e1", "e2", "e3"]


def test_cancel_run_posts_the_reason():
    rec = Recorder(
        httpx.Response(
            202,
            json={"run_id": "r1", "status": "cancel_requested", "delivered": "local"},
        )
    )
    with sync(rec) as c:
        result = c.cancel_run("r1", reason="wrong question")
    assert (rec.last.method, rec.last.url.path) == ("POST", "/v1/agent/runs/r1/cancel")
    assert json.loads(rec.last.content) == {"reason": "wrong question"}
    assert (result.status, result.delivered) == ("cancel_requested", "local")


@pytest.mark.parametrize("named", [True, False])
def test_chat_stream_names_its_run(named):
    headers = {"content-type": "text/event-stream"}
    if named:
        headers["X-Baselith-Run-Id"] = "chat-7"
    rec = Recorder(
        httpx.Response(
            200, text="data: hi\n\nevent: done\ndata: [DONE]\n\n", headers=headers
        )
    )
    seen: list[str] = []
    with sync(rec) as c:
        assert list(c.chat_stream("q", on_run_id=seen.append)) == ["hi"]
    assert seen == (["chat-7"] if named else [])
    assert "on_run_id" not in json.loads(rec.last.content)


async def test_async_owner_run_calls():
    rec = Recorder(
        httpx.Response(
            200,
            text="data: hi\n\nevent: done\ndata: [DONE]\n\n",
            headers={"X-Baselith-Run-Id": "chat-7"},
        ),
        httpx.Response(200, text=_EVENTS),
        ok({"run_id": "chat-7", "status": "cancelled", "delivered": None}),
    )
    seen: list[str] = []
    async with aclient(rec) as c:
        assert [x async for x in c.chat_stream("q", on_run_id=seen.append)] == ["hi"]
        events = [e async for e in c.attach_run(seen[0])]
        assert rec.last.url.path == "/v1/agent/runs/chat-7/events"
        result = await c.cancel_run(seen[0])
    assert rec.last.url.path == "/v1/agent/runs/chat-7/cancel"
    assert events[-1].is_terminal and result.status == "cancelled"


def test_message_run_posts_the_text_once():
    accepted = {"run_id": "r1", "message_id": "m1", "run_status": "running"}
    rec = Recorder(httpx.Response(202, json=accepted))
    with sync(rec) as c:
        result = c.message_run("r1", "use metres", idempotency_key="k1")
    assert rec.last.url.path == "/v1/agent/runs/r1/messages"
    assert json.loads(rec.last.content) == {"message": "use metres"}
    assert rec.last.headers["idempotency-key"] == "k1"
    assert (result.message_id, result.run_status) == ("m1", "running")


async def test_async_message_run_is_not_resent_after_a_5xx():
    rec = Recorder(httpx.Response(502), httpx.Response(202, json={}))
    async with aclient(rec) as c:
        with pytest.raises(BaselithError):
            await c.message_run("r1", "use metres")
    assert len(rec.requests) == 1 and rec.last.headers["idempotency-key"]


def test_the_read_event_is_typed():
    event = typed_run_event({"type": "user_message", "data": {"message_id": "m1"}})
    assert isinstance(event, UserMessageEvent) and event.message_id == "m1"
    assert not event.is_terminal
