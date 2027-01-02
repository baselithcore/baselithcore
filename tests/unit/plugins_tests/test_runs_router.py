"""Tests for the /runs state-history / time-travel API."""

from __future__ import annotations

import anyio
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import baselith.plugins.api_routers.routes.runs as runs_module
from baselith.core.orchestration.checkpoint import Checkpoint, InMemoryCheckpointStore
from baselith.plugins.api_routers.routes.admin import verify_credentials
from baselith.plugins.api_routers.routes.runs import router


@pytest.fixture
def store():
    return InMemoryCheckpointStore(history_enabled=True)


@pytest.fixture
def client(store, monkeypatch):
    monkeypatch.setattr(runs_module, "get_default_checkpoint_store", lambda: store)
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[verify_credentials] = lambda: "admin"
    return TestClient(app)


async def _seed_run(store, run_id="run-1"):
    checkpoint = Checkpoint(run_id=run_id, query="hello")
    await store.save(checkpoint)  # v1
    checkpoint.step = 1
    await store.save(checkpoint)  # v2
    return checkpoint


class TestHistory:
    def test_lists_versions(self, client, store):
        anyio.run(lambda: _seed_run(store))
        resp = client.get("/runs/run-1/history")
        assert resp.status_code == 200
        body = resp.json()
        assert body["run_id"] == "run-1"
        assert [s["version"] for s in body["history"]] == [1, 2]

    def test_history_is_cursor_paginated(self, client, store):
        anyio.run(lambda: _seed_run(store))
        first = client.get("/runs/run-1/history", params={"limit": 1}).json()
        assert [s["version"] for s in first["history"]] == [1]
        assert first["has_more"] is True and first["count"] == 1
        second = client.get(
            "/runs/run-1/history", params={"limit": 1, "cursor": first["next_cursor"]}
        ).json()
        assert [s["version"] for s in second["history"]] == [2]
        assert second["has_more"] is False and second["next_cursor"] is None
        assert (
            client.get("/runs/run-1/history", params={"limit": 500}).status_code == 422
        )

    def test_404_for_unknown_run(self, client):
        resp = client.get("/runs/nope/history")
        assert resp.status_code == 404

    def test_503_when_checkpointing_disabled(self, monkeypatch):
        monkeypatch.setattr(runs_module, "get_default_checkpoint_store", lambda: None)
        app = FastAPI()
        app.include_router(router)
        app.dependency_overrides[verify_credentials] = lambda: "admin"
        resp = TestClient(app).get("/runs/run-1/history")
        assert resp.status_code == 503


class TestStateAtVersion:
    def test_returns_full_state(self, client, store):
        anyio.run(lambda: _seed_run(store))
        resp = client.get("/runs/run-1/history/1")
        assert resp.status_code == 200
        body = resp.json()
        assert body["run_id"] == "run-1"
        assert body["query"] == "hello"
        assert body["version"] == 1

    def test_404_for_unknown_version(self, client, store):
        anyio.run(lambda: _seed_run(store))
        resp = client.get("/runs/run-1/history/99")
        assert resp.status_code == 404


class TestEventStream:
    @pytest.mark.asyncio
    async def test_sse_stream_until_terminal(self, monkeypatch, store):
        import asyncio

        from httpx import ASGITransport, AsyncClient

        from baselith.core.api.events import AgentEvent, EventType
        from baselith.core.orchestration.run_events import RunEventStream

        stream = RunEventStream()
        monkeypatch.setattr(runs_module, "get_run_event_stream", lambda: stream)
        monkeypatch.setattr(runs_module, "get_default_checkpoint_store", lambda: store)
        await store.save(Checkpoint(run_id="r1", query="hello"))  # running
        app = FastAPI()
        app.include_router(router)
        app.dependency_overrides[verify_credentials] = lambda: "admin"

        async def publisher():
            # Let the endpoint subscribe first.
            for _ in range(50):
                await asyncio.sleep(0.01)
                if stream.publish(
                    "r1",
                    AgentEvent(type=EventType.TOOL_CALL, data={"tool_name": "toolA"}),
                ):
                    break
            stream.publish(
                "r1",
                AgentEvent(type=EventType.RESPONSE_FINAL, data={"response": "done"}),
            )

        task = asyncio.create_task(publisher())
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            async with client.stream("GET", "/runs/r1/events") as resp:
                assert resp.status_code == 200
                assert resp.headers["content-type"].startswith("text/event-stream")
                body = ""
                async for chunk in resp.aiter_text():
                    body += chunk
        await task
        assert "event: tool_call" in body
        assert "event: final" in body
        assert '"response":"done"' in body.replace(" ", "")
        # Every frame carries its AgentEvent id as the SSE id.
        frames = [f for f in body.split("\n\n") if f.startswith("id: ")]
        assert len(frames) == 2
        assert all(f.split("\n")[1].startswith("event: ") for f in frames)


class TestEventStreamKeepaliveAndDisconnect:
    @pytest.mark.asyncio
    async def test_quiet_run_gets_keepalives_then_disconnect_unsubscribes(
        self, monkeypatch, store
    ):
        from baselith.core.orchestration.run_events import RunEventStream

        stream = RunEventStream()
        monkeypatch.setattr(runs_module, "get_run_event_stream", lambda: stream)
        monkeypatch.setattr(runs_module, "heartbeat_seconds", lambda: 0.01)
        monkeypatch.setattr(runs_module, "get_default_checkpoint_store", lambda: store)
        await store.save(Checkpoint(run_id="quiet", query="hello"))  # running

        disconnected = False
        checks = 0

        class _Req:
            async def is_disconnected(self) -> bool:
                nonlocal checks
                checks += 1
                return disconnected

        response = await runs_module.run_events("quiet", _Req())
        frames: list[str] = []
        async for frame in response.body_iterator:
            frames.append(frame)
            if len(frames) == 3:
                disconnected = True
        assert frames[:3] == [": keepalive\n\n"] * 3
        # The client went away: the subscription was released, not leaked.
        assert "quiet" not in stream._subscribers


class TestFork:
    def test_forks_into_new_run(self, client, store):
        anyio.run(lambda: _seed_run(store))
        resp = client.post(
            "/runs/run-1/fork", json={"version": 2, "new_run_id": "fork-1"}
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["source_run_id"] == "run-1"
        assert body["run_id"] == "fork-1"

        forked = anyio.run(store.load, "fork-1")
        assert forked is not None and forked.query == "hello"
        assert body["status"] == forked.status == "not_started"

    def test_a_fork_nobody_started_can_be_dropped(self, client, store):
        anyio.run(lambda: _seed_run(store))
        client.post("/runs/run-1/fork", json={"version": 2, "new_run_id": "fork-1"})

        resp = client.post("/runs/fork-1/cancel")

        assert (resp.status_code, resp.json()["status"]) == (200, "cancelled")
        dropped = anyio.run(store.load, "fork-1")
        assert (dropped.status, dropped.error) == ("failed", "cancelled")

    def test_fork_404_for_unknown_version(self, client, store):
        anyio.run(lambda: _seed_run(store))
        resp = client.post("/runs/run-1/fork", json={"version": 99})
        assert resp.status_code == 404

    def test_fork_generates_run_id_when_omitted(self, client, store):
        anyio.run(lambda: _seed_run(store))
        resp = client.post("/runs/run-1/fork", json={"version": 1})
        assert resp.status_code == 200
        assert resp.json()["run_id"]
