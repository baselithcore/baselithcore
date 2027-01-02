"""The state check in front of every route a plugin mounts."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest
from fastapi import APIRouter, FastAPI, WebSocket
from fastapi.testclient import TestClient

from baselith.core.plugins._route_guard import (
    guard_new_routes,
    is_active,
    is_in_service,
)
from baselith.core.plugins.lifecycle import PluginLifecycleManager, PluginState
from baselith.core.plugins.registry import PluginRegistry

pytestmark = [pytest.mark.unit]

Endpoint = Callable[[WebSocket], Awaitable[None]]


def _app() -> FastAPI:
    app = FastAPI()
    app.state.lifecycle_manager = PluginLifecycleManager()
    app.state.plugin_registry = PluginRegistry()
    return app


def _set(app: FastAPI, state: PluginState) -> None:
    app.state.lifecycle_manager._states["demo"] = state


@pytest.mark.parametrize("state", list(PluginState))
def test_a_router_answers_only_while_the_plugin_is_active(state: PluginState) -> None:
    app = _app()

    @app.get("/core")
    async def core() -> str:
        return "core"

    router = APIRouter()
    router.add_api_route("/ping", lambda: "pong")
    with guard_new_routes(app, "demo", is_active):
        app.include_router(router)
    _set(app, state)

    client = TestClient(app)
    expected = 200 if state is PluginState.ACTIVE else 503
    assert client.get("/ping").status_code == expected
    assert client.get("/core").status_code == 200


def test_assets_answer_before_activation_and_not_after_a_disable() -> None:
    app = _app()
    with guard_new_routes(app, "demo", is_in_service):
        app.add_api_route("/asset", lambda: "file")
    client = TestClient(app)
    _set(app, PluginState.DISCOVERED)
    assert client.get("/asset").status_code == 200
    app.state.plugin_registry.suppress_discovered_plugin("demo")
    assert client.get("/asset").status_code == 503
    app.state.plugin_registry.unsuppress_discovered_plugin("demo")
    assert client.get("/asset").status_code == 200


def test_a_frontend_directory_is_guarded(tmp_path: Path) -> None:
    """FastAPI serves ``router.frontend()`` outside the included router."""
    (tmp_path / "index.html").write_text("<html></html>", encoding="utf-8")
    router = APIRouter()
    router.frontend("/ui", directory=str(tmp_path))
    app = _app()
    with guard_new_routes(app, "demo", is_active):
        app.include_router(router)
    client = TestClient(app)
    _set(app, PluginState.ACTIVE)
    assert client.get("/ui/index.html").status_code == 200
    _set(app, PluginState.DISABLED)
    assert client.get("/ui/index.html").status_code == 503


def _websocket_app(endpoint: Endpoint) -> FastAPI:
    app = _app()
    with guard_new_routes(app, "demo", is_active):
        app.add_api_websocket_route("/ws", endpoint)
    return app


async def _drive(app: FastAPI, extensions: dict[str, Any]) -> list[dict[str, Any]]:
    """Open ``/ws`` as a server would and return what the application sent."""
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        return {"type": "websocket.connect"}

    async def send(message: Any) -> None:
        sent.append(message)

    scope = {
        "type": "websocket",
        "path": "/ws",
        "raw_path": b"/ws",
        "root_path": "",
        "scheme": "ws",
        "query_string": b"",
        "headers": [],
        "subprotocols": [],
        "extensions": extensions,
    }
    await app(scope, receive, send)
    return sent


async def test_a_handshake_is_closed_when_the_server_cannot_answer_it() -> None:
    async def endpoint(socket: WebSocket) -> None:
        await socket.accept()

    app = _websocket_app(endpoint)
    _set(app, PluginState.DISABLED)
    [closed] = await _drive(app, {})
    assert (closed["type"], closed["code"]) == ("websocket.close", 1013)
    refused = await _drive(app, {"websocket.http.response": {}})
    assert refused[0]["type"] == "websocket.http.response.start"
    assert refused[0]["status"] == 503


async def test_a_socket_that_only_sends_is_closed_once() -> None:
    """A push endpoint never reads, so the check also covers its sends."""
    outcome: list[str] = []

    async def endpoint(socket: WebSocket) -> None:
        await socket.accept()
        await socket.send_text("one")
        _set(app, PluginState.DISABLED)
        try:
            await socket.send_text("two")
        except Exception as exc:
            outcome.append(type(exc).__name__)

    app = _websocket_app(endpoint)
    _set(app, PluginState.ACTIVE)
    sent = await _drive(app, {})
    assert [message["type"] for message in sent] == [
        "websocket.accept",
        "websocket.send",
        "websocket.close",
    ]
    assert outcome == ["WebSocketDisconnect"]
