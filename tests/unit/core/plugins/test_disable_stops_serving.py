"""A disabled plugin answers nothing until an operator enables it again."""

from __future__ import annotations

from typing import Any

import pytest
from starlette.testclient import WebSocketDenialResponse
from starlette.websockets import WebSocketDisconnect

from tests.plugin_host import HEADER, SAMPLE, PluginHost

pytestmark = [pytest.mark.unit]

#: One route of every kind a plugin router can carry.
ROUTES = (
    HEADER
    + """
from fastapi import WebSocketDisconnect
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Mount, Route


async def plain(request):
    return PlainTextResponse("plain")


class RoutesPlugin(Plugin):
    def get_routers(self):
        router = APIRouter()

        @router.get("/ping")
        async def ping():
            return {"ok": True}

        @router.post("/echo")
        async def echo(body: dict):
            return body

        @router.websocket("/ws")
        async def ws(socket: WebSocket):
            await socket.accept()
            try:
                while True:
                    await socket.send_text("echo " + await socket.receive_text())
            except WebSocketDisconnect:
                pass

        nested = APIRouter()

        @nested.get("/deep")
        async def deep():
            return {"ok": True}

        router.include_router(nested, prefix="/nested")
        router.routes.append(Route("/plain", plain))
        router.routes.append(Mount("/sub", Starlette(routes=[Route("/x", plain)])))

        elsewhere = APIRouter()

        @elsewhere.get("/other-prefix/ping")
        async def other():
            return {"ok": True}

        return [router, elsewhere]
"""
)

PATHS = ("/ping", "/nested/deep", "/plain", "/sub/x", "/other-prefix/ping")


def _status(host: PluginHost, path: str) -> int:
    status: int = host.get(path).status_code
    return status


def test_every_route_kind_stops_and_comes_back(plugin_host: PluginHost) -> None:
    plugin_host.add("demo", ROUTES)
    plugin_host.add("neighbour")
    plugin_host.start()
    assert {_status(plugin_host, f"/api/demo{path}") for path in PATHS} == {200}

    assert plugin_host.post("demo", "disable")["success"] is True

    assert {_status(plugin_host, f"/api/demo{path}") for path in PATHS} == {503}
    assert plugin_host.client.post("/api/demo/echo", json={}).status_code == 503
    assert _status(plugin_host, "/api/neighbour/ping") == 200
    # The control: a path no plugin declared is a 404, before and after.
    assert _status(plugin_host, "/api/demo/nothing-here") == 404

    assert plugin_host.post("demo", "enable")["success"] is True
    assert {_status(plugin_host, f"/api/demo{path}") for path in PATHS} == {200}


def test_the_refusal_is_a_problem_document(plugin_host: PluginHost) -> None:
    plugin_host.add("demo")
    plugin_host.start()
    plugin_host.post("demo", "disable")

    response = plugin_host.get("/api/demo/ping")
    assert response.status_code == 503
    body = response.json()
    assert body["code"] == "plugin_unavailable"
    assert "demo" in body["detail"] and "disabled" in body["detail"]
    # Nothing to wait for: only an operator brings it back.
    assert "retry-after" not in response.headers


def test_a_websocket_is_refused_and_an_open_one_is_closed(
    plugin_host: PluginHost,
) -> None:
    plugin_host.add("demo", ROUTES)
    client = plugin_host.start()
    with client.websocket_connect("/api/demo/ws") as socket:
        socket.send_text("one")
        assert socket.receive_text() == "echo one"
        plugin_host.post("demo", "disable")
        socket.send_text("two")
        with pytest.raises(WebSocketDisconnect) as closed:
            socket.receive_text()
        assert closed.value.code == 1013

    with pytest.raises(WebSocketDenialResponse) as denied:
        with client.websocket_connect("/api/demo/ws"):
            pass
    assert denied.value.status_code == 503
    assert denied.value.json()["code"] == "plugin_unavailable"


def test_static_assets_and_app_mounts_stop(plugin_host: PluginHost) -> None:
    source = (
        SAMPLE
        + """
    def get_static_assets_path(self):
        from pathlib import Path
        return Path(__file__).parent / "static"

    @classmethod
    def setup_app_middleware(cls, app):
        from starlette.responses import PlainTextResponse
        app.mount("/demo-console", PlainTextResponse("console"))
"""
    )
    static = plugin_host.add("demo", source) / "static"
    static.mkdir()
    (static / "index.html").write_text("<html></html>", encoding="utf-8")
    plugin_host.start()
    paths = ("/plugins/demo/static/index.html", "/demo/", "/demo-console/")
    assert [_status(plugin_host, path) for path in paths] == [200, 200, 200]

    plugin_host.post("demo", "disable")
    assert [_status(plugin_host, path) for path in paths] == [503, 503, 503]

    plugin_host.post("demo", "enable")
    assert [_status(plugin_host, path) for path in paths] == [200, 200, 200]


FLOW = (
    HEADER
    + """
class FlowPlugin(Plugin):
    def get_intent_patterns(self):
        return [{"name": "demo_intent", "patterns": ["zzz"]}]

    def get_flow_handlers(self):
        return {"demo_intent": self.answer}

    async def answer(self, query, context):
        return {"response": f"{VERSION} initialized={self._initialized}"}
"""
)


def _orchestrator(host: PluginHost) -> Any:
    from baselith.core.orchestration.orchestrator import Orchestrator

    return Orchestrator(plugin_registry=host.app.state.plugin_registry)


def _ask(host: PluginHost, orchestrator: Any) -> dict[str, Any]:
    result: dict[str, Any] = host.run(orchestrator.process, "hi", {}, "demo_intent")
    return result


def test_a_flow_handler_does_not_reactivate_a_disabled_plugin(
    plugin_host: PluginHost,
) -> None:
    plugin_host.add("demo", FLOW)
    plugin_host.start()
    orchestrator = _orchestrator(plugin_host)
    assert _ask(plugin_host, orchestrator)["response"] == "v1 initialized=True"

    plugin_host.post("demo", "disable")
    for _ in range(2):
        refused = _ask(plugin_host, orchestrator)
        assert refused.get("error")
        assert "initialized=" not in str(refused.get("response"))
        assert plugin_host.state("demo") == "disabled"

    plugin_host.post("demo", "enable")
    assert _ask(plugin_host, orchestrator)["response"] == "v1 initialized=True"


def test_a_dependent_does_not_reactivate_a_disabled_dependency(
    plugin_host: PluginHost,
) -> None:
    plugin_host.add("base")
    plugin_host.add("user", manifest={"plugin_dependencies": {"base": ">=1.0.0"}})
    plugin_host.start(PLUGIN_AUTO_LOAD="false")
    assert _status(plugin_host, "/api/base/ping") == 200
    plugin_host.post("base", "disable")

    assert _status(plugin_host, "/api/user/ping") == 503
    assert plugin_host.state("base") == "disabled"


def test_an_activation_queued_behind_a_disable_is_refused(
    plugin_host: PluginHost,
) -> None:
    """The check runs under the lock that serialises enable and disable."""
    import asyncio

    plugin_host.add("demo")
    plugin_host.start()
    controller = plugin_host.app.state.hot_reload_controller

    async def race() -> tuple[bool, bool]:
        async with controller._reload_lock:
            disable = asyncio.create_task(controller.disable_plugin("demo"))
            await asyncio.sleep(0)
            activate = asyncio.create_task(controller.activate_plugin("demo", {}))
            await asyncio.sleep(0)
        return await disable, await activate

    assert plugin_host.run(race) == (True, False)
    assert plugin_host.state("demo") == "disabled"


def test_a_plugin_never_disabled_still_activates_lazily(
    plugin_host: PluginHost,
) -> None:
    plugin_host.add("demo", FLOW)
    plugin_host.add("routed")
    plugin_host.start(PLUGIN_AUTO_LOAD="false")
    assert plugin_host.state("routed") == "discovered"
    assert _status(plugin_host, "/api/routed/ping") == 200
    assert plugin_host.state("routed") == "active"

    # The analyzer reads intents from the source, so the handler exists before
    # the plugin is imported.
    assert plugin_host.state("demo") == "discovered"
    orchestrator = _orchestrator(plugin_host)
    assert _ask(plugin_host, orchestrator)["response"] == "v1 initialized=True"
    assert plugin_host.state("demo") == "active"


def test_a_plugin_that_exits_in_shutdown_is_still_disabled(
    plugin_host: PluginHost,
) -> None:
    source = (
        SAMPLE
        + """
    async def shutdown(self):
        sys.exit(3)
"""
    )
    plugin_host.add("demo", source)
    plugin_host.start()
    assert plugin_host.post("demo", "disable")["state"] == "disabled"
    assert _status(plugin_host, "/api/demo/ping") == 503
