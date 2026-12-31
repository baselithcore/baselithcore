"""``GET /runs/{run_id}/events`` attaches at any time: snapshot, then tail.

The feed is fan-out only, so a client that attaches after the run ended used
to sit on keepalives forever, and an unknown id looked exactly like a quiet
run. The checkpoint knows how a run ended: a finished or paused run answers
with its outcome as one frame and the stream closes, an unknown run is 404,
and a run that is executing is tailed live as before.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

import baselith.plugins.api_routers.routes.runs as runs_module
from baselith.core.api.errors import install_error_handlers
from baselith.core.api.events import AgentEvent, EventType
from baselith.core.orchestration.checkpoint import (
    STATUS_AWAITING_APPROVAL,
    STATUS_COMPLETED,
    STATUS_FAILED,
    STATUS_RUNNING,
    Checkpoint,
    InMemoryCheckpointStore,
)
from baselith.core.orchestration.run_events import RunEventStream
from baselith.plugins.api_routers.routes.admin import verify_credentials

pytestmark = [pytest.mark.unit]


@pytest.fixture
def store() -> InMemoryCheckpointStore:
    return InMemoryCheckpointStore()


@pytest.fixture
def stream(monkeypatch) -> RunEventStream:
    stream = RunEventStream()
    monkeypatch.setattr(runs_module, "get_run_event_stream", lambda: stream)
    monkeypatch.setattr(runs_module, "heartbeat_seconds", lambda: 0.05)
    return stream


def _client(monkeypatch, store: Any) -> AsyncClient:
    monkeypatch.setattr(runs_module, "get_default_checkpoint_store", lambda: store)
    app = FastAPI()
    install_error_handlers(app)
    app.include_router(runs_module.router)
    app.dependency_overrides[verify_credentials] = lambda: "admin"
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _seed(store: Any, run_id: str, status: str, **fields: Any) -> None:
    checkpoint = Checkpoint(run_id=run_id, query="a private query", **fields)
    await store.save(checkpoint)
    checkpoint.status = status
    await store.save(checkpoint)


def _frames(body: str) -> list[dict[str, Any]]:
    frames = []
    for raw in body.split("\n\n"):
        if not raw.strip() or raw.startswith(":"):
            continue
        lines = dict(line.split(": ", 1) for line in raw.split("\n") if ": " in line)
        frames.append(
            {
                "id": lines["id"],
                "event": lines["event"],
                "data": json.loads(lines["data"]),
            }
        )
    return frames


async def _read(client: AsyncClient, run_id: str) -> tuple[int, str]:
    async with client.stream("GET", f"/runs/{run_id}/events") as response:
        body = ""
        async for chunk in response.aiter_text():
            body += chunk
        return response.status_code, body


async def test_unknown_run_is_404_not_an_endless_stream(
    monkeypatch, store, stream
) -> None:
    async with _client(monkeypatch, store) as client:
        response = await asyncio.wait_for(client.get("/runs/ghost/events"), timeout=5)
    assert response.status_code == 404
    assert "ghost" not in stream._subscribers  # nothing left subscribed


async def test_completed_run_answers_with_its_outcome_and_closes(
    monkeypatch, store, stream
) -> None:
    await _seed(
        store,
        "done",
        STATUS_COMPLETED,
        answer="forty-two",
        intent="qa",
    )
    async with _client(monkeypatch, store) as client:
        status, body = await asyncio.wait_for(_read(client, "done"), timeout=5)
    assert status == 200
    (frame,) = _frames(body)
    assert frame["event"] == "final"
    assert frame["id"] == "synthetic:done:completed"
    assert frame["data"]["id"] == frame["id"]
    assert frame["data"]["data"] == {
        "run_id": "done",
        "replayed_from_checkpoint": True,
        "intent": "qa",
        "response": "forty-two",
    }
    assert "done" not in stream._subscribers


async def test_an_answer_recorded_unguarded_is_guarded_again(
    monkeypatch, store, stream
) -> None:
    """A checkpoint written by an earlier release holds the raw text; what
    leaves through this stream leaves through the output guard."""
    await _seed(
        store,
        "raw",
        STATUS_COMPLETED,
        answer="Contact me at leak@example.com for the keys.",
    )
    async with _client(monkeypatch, store) as client:
        _, body = await asyncio.wait_for(_read(client, "raw"), timeout=5)
    assert "leak@example.com" not in body


async def test_failed_run_answers_with_its_error(monkeypatch, store, stream) -> None:
    await _seed(store, "broken", STATUS_FAILED, error="budget_exceeded: max_tool_calls")
    async with _client(monkeypatch, store) as client:
        _, body = await asyncio.wait_for(_read(client, "broken"), timeout=5)
    (frame,) = _frames(body)
    assert frame["event"] == "error"
    assert frame["data"]["data"]["error"] == "budget_exceeded: max_tool_calls"
    assert frame["id"] == "synthetic:broken:failed"


async def test_cancelled_run_reads_as_error_cancelled(
    monkeypatch, store, stream
) -> None:
    await _seed(store, "stopped", STATUS_FAILED, error="cancelled")
    async with _client(monkeypatch, store) as client:
        _, body = await asyncio.wait_for(_read(client, "stopped"), timeout=5)
    (frame,) = _frames(body)
    assert frame["event"] == "error"
    assert frame["data"]["data"]["error"] == "cancelled"


async def test_paused_run_answers_with_the_pending_request_only(
    monkeypatch, store, stream
) -> None:
    await _seed(
        store,
        "paused",
        STATUS_AWAITING_APPROVAL,
        pending_approval={
            "tool_name": "wire_money",
            "category": "destructive",
            "args_digest": "abc123",
            "args_preview": {"amount": 9000},
        },
    )
    async with _client(monkeypatch, store) as client:
        _, body = await asyncio.wait_for(_read(client, "paused"), timeout=5)
    (frame,) = _frames(body)
    assert frame["event"] == "human"
    assert frame["data"]["data"] == {
        "run_id": "paused",
        "replayed_from_checkpoint": True,
        "tool_name": "wire_money",
        "category": "destructive",
    }
    # What the live ``human`` event never carried does not leak through here.
    assert "9000" not in body and "abc123" not in body


async def test_running_run_is_tailed_live_until_its_terminal_event(
    monkeypatch, store, stream
) -> None:
    await _seed(store, "live", STATUS_RUNNING)

    async def publisher() -> None:
        for _ in range(100):
            await asyncio.sleep(0.01)
            if stream.publish(
                "live", AgentEvent(type=EventType.TOOL_CALL, data={"tool_name": "t"})
            ):
                break
        stream.publish(
            "live", AgentEvent(type=EventType.RESPONSE_FINAL, data={"response": "ok"})
        )

    task = asyncio.ensure_future(publisher())
    async with _client(monkeypatch, store) as client:
        status, body = await asyncio.wait_for(_read(client, "live"), timeout=5)
    await task
    assert status == 200
    frames = _frames(body)
    assert [f["event"] for f in frames] == ["tool_call", "final"]
    # Live frames keep their own ids and carry no snapshot marker.
    assert not any(f["id"].startswith("synthetic:") for f in frames)
    assert "replayed_from_checkpoint" not in body
    assert "live" not in stream._subscribers


async def test_a_run_that_ends_between_the_two_reads_is_not_waited_on_forever(
    monkeypatch, store, stream
) -> None:
    """The race the order of the reads closes: the run is ``running`` when the
    route first looks, and has completed by the time the stream is subscribed."""
    await _seed(store, "racing", STATUS_RUNNING)
    real_load = store.load
    loads = 0

    class _Racing:
        def __getattr__(self, name: str) -> Any:
            return getattr(store, name)

        async def load(self, run_id: str) -> Checkpoint | None:
            nonlocal loads
            loads += 1
            if loads == 2:  # after the route subscribed
                finished = await real_load(run_id)
                assert finished is not None
                finished.status, finished.answer = STATUS_COMPLETED, "just in time"
                await store.save(finished)
            return await real_load(run_id)

    async with _client(monkeypatch, _Racing()) as client:
        status, body = await asyncio.wait_for(_read(client, "racing"), timeout=5)
    assert status == 200
    (frame,) = _frames(body)
    assert frame["event"] == "final"
    assert frame["data"]["data"]["response"] == "just in time"


async def test_last_event_id_is_accepted_and_ignored(
    monkeypatch, store, stream
) -> None:
    await _seed(store, "again", STATUS_COMPLETED, answer="x")
    async with _client(monkeypatch, store) as client:
        async with client.stream(
            "GET", "/runs/again/events", headers={"Last-Event-ID": "some-old-id"}
        ) as response:
            body = "".join([c async for c in response.aiter_text()])
    assert [f["event"] for f in _frames(body)] == ["final"]


async def test_checkpointing_off_is_503(monkeypatch, stream) -> None:
    async with _client(monkeypatch, None) as client:
        response = await client.get("/runs/x/events")
    assert response.status_code == 503
