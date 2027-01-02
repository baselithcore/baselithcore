"""``/agent/runs/{run_id}``: the user who started a run stops it or attaches to it.

Only that user. Every other caller reads the 404 an unknown id gives, byte for
byte, so a run id cannot be probed.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from fastapi import FastAPI, Request
from httpx import ASGITransport, AsyncClient

import baselith.plugins.api_routers.routes.runs as runs_module
from baselith.core.api.errors import install_error_handlers
from baselith.core.api.events import AgentEvent, EventType
from baselith.core.auth.principal import principal_from_user
from baselith.core.auth.types import AuthRole, AuthUser
from baselith.core.middleware import require_user
from baselith.core.orchestration.checkpoint import (
    STATUS_AWAITING_APPROVAL,
    STATUS_COMPLETED,
    STATUS_FAILED,
    STATUS_RUNNING,
    Checkpoint,
    InMemoryCheckpointStore,
)
from baselith.core.orchestration.checkpoint_principal import PRINCIPAL_KEY
from baselith.core.orchestration.run_events import RunEventStream
from baselith.plugins.api_routers.routes._run_http import public_event

pytestmark = [pytest.mark.unit]

USERS = {
    "alice": AuthUser(user_id="alice", tenant_id="t1", roles={AuthRole.USER}),
    "bob": AuthUser(user_id="bob", tenant_id="t1", roles={AuthRole.USER}),
    "alice-t2": AuthUser(user_id="alice", tenant_id="t2", roles={AuthRole.USER}),
    "root": AuthUser(user_id="root", tenant_id="t1", roles={AuthRole.ADMIN}),
    "anonymous": AuthUser(user_id="anonymous", roles={AuthRole.ANONYMOUS}),
    "alices-bot": AuthUser(
        user_id="alice",
        tenant_id="t1",
        roles={AuthRole.SCOPED},
        scopes={"chat:read", "chat:write"},
        metadata={"act": {"sub": "bot", "client_id": "bot"}},
    ),
    "reader": AuthUser(
        user_id="alice",
        tenant_id="t1",
        roles={AuthRole.SCOPED},
        scopes={"chat:read"},
    ),
}
STRANGERS = ["bob", "alice-t2", "root", "anonymous", "alices-bot", ""]


@pytest.fixture
def store(monkeypatch) -> InMemoryCheckpointStore:
    store = InMemoryCheckpointStore()
    monkeypatch.setattr(runs_module, "get_default_checkpoint_store", lambda: store)
    return store


@pytest.fixture
def stream(monkeypatch) -> RunEventStream:
    stream = RunEventStream()
    monkeypatch.setattr(runs_module, "get_run_event_stream", lambda: stream)
    monkeypatch.setattr(runs_module, "heartbeat_seconds", lambda: 0.05)
    return stream


@pytest.fixture
def client(store, stream) -> AsyncClient:
    app = FastAPI()
    install_error_handlers(app)
    app.include_router(runs_module.owner_router)

    async def as_user(request: Request) -> str:
        user = USERS.get(request.headers.get("x-user", ""))
        if user is None:
            return "user"  # auth disabled: a role and nobody behind it
        request.state.user = user
        return "scoped" if AuthRole.SCOPED in user.roles else "user"

    app.dependency_overrides[require_user] = as_user
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _seed(store: Any, run_id: str, status: str, **fields: Any) -> None:
    owner = principal_from_user(USERS["alice"])
    run = Checkpoint(
        run_id=run_id,
        query="a private query",
        tenant_id="t1",
        inputs={PRINCIPAL_KEY: owner.to_dict()},
        **fields,
    )
    await store.save(run)
    run.status = status
    await store.save(run)


async def _attached(stream: RunEventStream) -> None:
    for _ in range(500):
        if "r" in stream._subscribers:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("nobody attached")


def _events(body: str) -> list[dict[str, Any]]:
    return [
        json.loads(line.removeprefix("data: "))
        for line in body.splitlines()
        if line.startswith("data: ")
    ]


async def test_the_owner_stops_a_paused_run(client, store) -> None:
    await _seed(store, "r", STATUS_AWAITING_APPROVAL)
    async with client:
        response = await client.post(
            "/agent/runs/r/cancel", headers={"x-user": "alice"}
        )
    assert response.status_code == 200
    assert response.json() == {"run_id": "r", "status": "cancelled", "delivered": None}
    run = await store.load("r")
    assert run is not None and (run.status, run.error) == (STATUS_FAILED, "cancelled")


@pytest.mark.parametrize("who", STRANGERS)
async def test_a_stranger_reads_the_404_of_an_unknown_run(client, store, who) -> None:
    await _seed(store, "r", STATUS_AWAITING_APPROVAL)
    headers = {"x-user": who, "x-request-id": "same"}
    async with client:
        for method, path in (
            ("POST", "/agent/runs/{}/cancel"),
            ("GET", "/agent/runs/{}/events"),
        ):
            theirs = await client.request(method, path.format("r"), headers=headers)
            unknown = await client.request(method, path.format("x"), headers=headers)
            assert theirs.status_code == unknown.status_code == 404
            strip = {"instance", "request_id"}
            bodies = [
                {k: v for k, v in r.json().items() if k not in strip}
                for r in (theirs, unknown)
            ]
            assert json.dumps(bodies[0]).replace("'r'", "'x'") == json.dumps(bodies[1])
    run = await store.load("r")
    assert run is not None and run.status == STATUS_AWAITING_APPROVAL


async def test_a_read_only_credential_attaches_but_does_not_cancel(
    client, store
) -> None:
    await _seed(store, "r", STATUS_COMPLETED, answer="42")
    headers = {"x-user": "reader"}
    async with client:
        cancel = await client.post("/agent/runs/r/cancel", headers=headers)
        events = await client.get("/agent/runs/r/events", headers=headers)
    assert cancel.status_code == 403
    assert _events(events.text)[0]["data"]["response"] == "42"


async def test_a_failure_is_a_code_never_its_text(client, store) -> None:
    await _seed(store, "r", STATUS_FAILED, error="dial postgres://u:p@db/x refused")
    async with client:
        response = await client.get("/agent/runs/r/events", headers={"x-user": "alice"})
    assert "postgres" not in response.text
    assert _events(response.text)[0]["data"]["error"] == "failed"


@pytest.mark.parametrize(
    ("error", "shown"),
    [
        ("cancelled", "cancelled"),
        ("interrupted_by_shutdown", "interrupted_by_shutdown"),
        ("checkpoint_conflict", "checkpoint_conflict"),
        ("budget_exceeded: max_tokens", "budget_exceeded"),
        (
            "resume_attempts_exhausted: resumed 3 times without completing a step",
            "resume_attempts_exhausted",
        ),
        ("connect to db-7 failed: resume_attempts_exhausted", "failed"),
        ("cancelled by postgres://db", "failed"),
        (None, "failed"),
    ],
)
def test_public_errors(error, shown) -> None:
    event = AgentEvent(type=EventType.ERROR, content="secret", data={"error": error})
    public = public_event(event)
    assert public.data["error"] == shown
    assert public.id == event.id


async def test_a_live_run_is_tailed_and_a_live_error_is_a_code(
    client, store, stream
) -> None:
    await _seed(store, "r", STATUS_RUNNING)

    async def produce() -> None:
        await _attached(stream)
        stream.publish("r", AgentEvent(type=EventType.TOOL_CALL, data={"cursor": 0}))
        stream.publish("r", AgentEvent(type=EventType.ERROR, data={"error": "boom"}))

    async with client:
        producer = asyncio.ensure_future(produce())
        response = await asyncio.wait_for(
            client.get("/agent/runs/r/events", headers={"x-user": "alice"}), timeout=5
        )
        await producer
    assert [e["type"] for e in _events(response.text)] == ["tool_call", "error"]
    assert "boom" not in response.text


async def test_the_end_of_a_run_nobody_announced_here_is_still_reported(
    client, store, stream
) -> None:
    """Executed on another replica without the bridge: no event ever arrives."""
    await _seed(store, "r", STATUS_RUNNING)

    async def finish_silently() -> None:
        await _attached(stream)
        await asyncio.sleep(0.1)
        run = await store.load("r")
        assert run is not None
        run.status, run.answer = STATUS_COMPLETED, "done elsewhere"
        await store.save(run)

    async with client:
        finisher = asyncio.ensure_future(finish_silently())
        response = await asyncio.wait_for(
            client.get("/agent/runs/r/events", headers={"x-user": "alice"}), timeout=5
        )
        await finisher
    (event,) = _events(response.text)
    assert event["data"]["response"] == "done elsewhere"
    assert "r" not in stream._subscribers


async def test_a_run_erased_while_attached_ends_the_feed(client, store, stream) -> None:
    await _seed(store, "r", STATUS_RUNNING)

    async def erase() -> None:
        await _attached(stream)
        await store.delete("r")

    async with client:
        eraser = asyncio.ensure_future(erase())
        response = await asyncio.wait_for(
            client.get("/agent/runs/r/events", headers={"x-user": "alice"}), timeout=5
        )
        await eraser
    assert _events(response.text) == []


async def test_a_store_hiccup_does_not_cut_the_feed(
    client, store, stream, monkeypatch
) -> None:
    await _seed(store, "r", STATUS_RUNNING)
    real_load, reads = store.load, 0

    async def flaky(run_id: str) -> Checkpoint | None:
        nonlocal reads
        reads += 1
        if reads == 3:  # the first quiet interval
            raise ConnectionError("db away")
        if reads == 4:
            stream.publish("r", AgentEvent(type=EventType.RESPONSE_FINAL))
        return await real_load(run_id)

    monkeypatch.setattr(store, "load", flaky)
    async with client:
        response = await asyncio.wait_for(
            client.get("/agent/runs/r/events", headers={"x-user": "alice"}), timeout=5
        )
    assert [e["type"] for e in _events(response.text)] == ["final"]


async def test_draining_refuses_the_cancel(client, store, monkeypatch) -> None:
    await _seed(store, "r", STATUS_RUNNING)
    monkeypatch.setattr("baselith.core.lifecycle.drain.is_draining", lambda: True)
    async with client:
        response = await client.post(
            "/agent/runs/r/cancel", headers={"x-user": "alice"}
        )
    assert response.status_code == 503


def test_the_routes_name_their_capability() -> None:
    for route in runs_module.owner_router.routes:
        calls = [d.call for d in route.dependant.dependencies]  # type: ignore[attr-defined]
        assert any(
            getattr(c, "__qualname__", "").startswith("require_scope.") for c in calls
        )


def test_the_plugin_mounts_them_only_with_checkpointing(monkeypatch) -> None:
    from types import SimpleNamespace

    from baselith.plugins.api_routers.plugin import ApiRoutersPlugin

    def paths(enabled: bool) -> set[str]:
        monkeypatch.setattr(
            "baselith.core.config.orchestration.get_orchestration_config",
            lambda: SimpleNamespace(checkpoint_enabled=enabled),
        )
        plugin = ApiRoutersPlugin.__new__(ApiRoutersPlugin)
        app = FastAPI()
        for router in plugin.get_routers():
            app.include_router(router)
        return set(app.openapi()["paths"])

    assert "/v1/agent/runs/{run_id}/cancel" in paths(True)
    assert not any("/agent/runs/" in p for p in paths(False))


class TestMessages:
    async def _send(self, client, user="alice", run="r", text="use metres"):
        return await client.post(
            f"/agent/runs/{run}/messages",
            json={"message": text},
            headers={"x-user": user},
        )

    async def test_a_message_is_stored_with_a_paused_run(self, client, store) -> None:
        await _seed(store, "r", STATUS_AWAITING_APPROVAL)
        response = await self._send(client, text="  use metres ")
        assert response.status_code == 202
        body = response.json()
        (stored,) = (await store.load("r")).plugin_data["user_messages"]
        assert (stored["id"], stored["text"]) == (body["message_id"], "use metres")
        assert body["run_status"] == "awaiting_approval" and body["run_id"] == "r"

    @pytest.mark.parametrize("user", STRANGERS)
    async def test_a_stranger_reads_the_unknown_404(self, client, store, user) -> None:
        await _seed(store, "r", STATUS_AWAITING_APPROVAL)
        mine, unknown = [await self._send(client, user, run) for run in ("r", "x")]
        assert mine.status_code == unknown.status_code == 404
        assert mine.json()["detail"].replace("'r'", "'x'") == unknown.json()["detail"]
        assert "user_messages" not in (await store.load("r")).plugin_data

    async def test_reading_is_not_enough(self, client, store) -> None:
        await _seed(store, "r", STATUS_AWAITING_APPROVAL)
        assert (await self._send(client, "reader")).status_code == 403

    @pytest.mark.parametrize("text", ["", "   ", "x" * 8001])
    async def test_a_message_has_a_size(self, client, store, text) -> None:
        await _seed(store, "r", STATUS_AWAITING_APPROVAL)
        assert (await self._send(client, text=text)).status_code == 422

    @pytest.mark.parametrize(
        ("error", "status", "code"),
        [
            ("RunFinishedError", 409, "run_finished"),
            ("RunInboxFullError", 409, "too_many_messages"),
            ("RunExecutingElsewhereError", 409, "run_executing_elsewhere"),
            ("RunMessageBlockedError", 422, "message_blocked"),
        ],
    )
    async def test_each_refusal_has_its_code(
        self, client, store, monkeypatch, error, status, code
    ) -> None:
        from baselith.core.orchestration import run_messages

        async def refuse(*_: Any, **__: Any) -> None:
            raise getattr(run_messages, error)("r")

        monkeypatch.setattr(run_messages, "send_run_message", refuse)
        response = await self._send(client)
        assert response.status_code == status and response.json()["code"] == code

    async def test_not_while_shutting_down(self, client, store, monkeypatch) -> None:
        await _seed(store, "r", STATUS_AWAITING_APPROVAL)
        monkeypatch.setattr("baselith.core.lifecycle.drain.is_draining", lambda: True)
        assert (await self._send(client)).status_code == 503
