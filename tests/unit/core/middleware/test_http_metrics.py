"""
Tests for baselith/core/middleware/http_metrics.py.

Focus: the ``route`` label must always be the matched path *template*
(bounded cardinality), never the raw URL — including when a path-param
value collides with an earlier static path segment.
"""

import random
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from prometheus_client import REGISTRY
from starlette.applications import Starlette
from starlette.routing import Mount, Route

from baselith.core.api._plugin_runtime import SPAStaticFiles
from baselith.core.middleware.http_metrics import HTTPMetricsMiddleware, _route_template


def _scope(path: str, **extra) -> dict:
    scope = {"type": "http", "method": "GET", "path": path}
    scope.update(extra)
    return scope


class TestRouteTemplate:
    def test_prefers_matched_route_path_format(self):
        route = SimpleNamespace(path_format="/api/v1/users/{user_id}")
        scope = _scope(
            "/api/v1/users/123",
            endpoint=object(),
            route=route,
            path_params={"user_id": "123"},
        )
        assert _route_template(scope) == "/api/v1/users/{user_id}"

    def test_param_value_colliding_with_static_segment(self):
        # Regression: the old string-replace reconstruction rewrote the wrong
        # occurrence for id "1" on /api/v1/... ("/api/v{user_id}/users/1"),
        # leaking the raw id into the label.
        route = SimpleNamespace(path_format="/api/v1/users/{user_id}")
        scope = _scope(
            "/api/v1/users/1",
            endpoint=object(),
            route=route,
            path_params={"user_id": "1"},
        )
        assert _route_template(scope) == "/api/v1/users/{user_id}"

    def test_fallback_reconstruction_without_route_object(self):
        # Plain Starlette routes don't inject scope["route"].
        scope = _scope(
            "/api/plugins/demo",
            endpoint=object(),
            path_params={"plugin_name": "demo"},
        )
        assert _route_template(scope) == "/api/plugins/{plugin_name}"

    def test_unmatched_paths_bucket_together(self):
        assert _route_template(_scope("/definitely/not/a/route")) == "__unmatched__"


class TestMiddleware:
    @pytest.mark.asyncio
    async def test_records_template_label_end_to_end(self):
        route = SimpleNamespace(path_format="/api/items/{item_id}")

        async def app(scope, receive, send):
            # Simulate the router having matched an APIRoute.
            scope["endpoint"] = object()
            scope["route"] = route
            scope["path_params"] = {"item_id": "42"}
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})

        sent: list[dict] = []

        async def send(message):
            sent.append(message)

        async def receive():
            return {"type": "http.request"}

        labels = {"method": "GET", "route": "/api/items/{item_id}", "status": "200"}
        before = REGISTRY.get_sample_value("http_requests_total", labels) or 0.0

        await HTTPMetricsMiddleware(app)(_scope("/api/items/42"), receive, send)

        after = REGISTRY.get_sample_value("http_requests_total", labels) or 0.0
        assert after == before + 1
        assert sent[0]["status"] == 200

    @pytest.mark.asyncio
    async def test_excluded_paths_not_instrumented(self):
        async def app(scope, receive, send):
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b""})

        labels = {"method": "GET", "route": "/metrics", "status": "200"}
        before = REGISTRY.get_sample_value("http_requests_total", labels) or 0.0

        async def send(message):
            pass

        async def receive():
            return {"type": "http.request"}

        await HTTPMetricsMiddleware(app)(_scope("/metrics"), receive, send)

        after = REGISTRY.get_sample_value("http_requests_total", labels) or 0.0
        assert after == before


def _routes(prefix: str) -> set[str]:
    """Every ``route`` value the request counter holds under ``prefix``."""
    return {
        sample.labels["route"]
        for metric in REGISTRY.collect()
        for sample in metric.samples
        if sample.name == "http_requests_total"
        and sample.labels["route"].startswith(prefix)
    }


class TestInventedPaths:
    """A client that makes paths up must not make series up."""

    @staticmethod
    def _app(tmp_path: Path) -> FastAPI:
        (tmp_path / "index.html").write_text("<html>")

        async def ping(request):
            raise AssertionError("never requested")

        sub = FastAPI()

        @sub.get("/known/{item}")
        async def known(item: str) -> str:
            return item

        app = FastAPI(root_path="/proxied")
        app.mount("/spa-t", SPAStaticFiles(directory=str(tmp_path), html=True))
        app.mount("/sub-t", sub)
        app.mount("/sub-t2/{tenant}", Starlette(routes=[Route("/ping", ping)]))
        app.router.routes.append(
            Mount("/outer-t", routes=[Mount("/inner", app=Starlette())])
        )
        app.add_middleware(HTTPMetricsMiddleware)
        return app

    @pytest.mark.parametrize(
        ("url", "prefix", "expected"),
        [
            ("/spa-t/{}", "/spa-t", {"/spa-t/{path}"}),
            ("/spa-t/a/{}/b", "/spa-t", {"/spa-t/{path}"}),
            ("/sub-t/{}", "/sub-t/", {"/sub-t/{path}"}),
            ("/sub-t/known/{}", "/known", {"/known/{item}"}),
            ("/sub-t2/{}/x", "/sub-t2", {"/sub-t2/{tenant}/{path}"}),
            ("/outer-t/inner/{}", "/outer-t", {"/outer-t/inner/{path}"}),
            ("/nowhere-t/{}", "/nowhere-t", set()),
        ],
    )
    async def test_a_thousand_paths_are_one_route(
        self, tmp_path: Path, url: str, prefix: str, expected: set[str]
    ) -> None:
        # Served under a proxy prefix, which is in the path and not in the label.
        transport = httpx.ASGITransport(self._app(tmp_path), root_path="/proxied")
        unmatched = {"method": "GET", "route": "__unmatched__", "status": "404"}
        before = REGISTRY.get_sample_value("http_requests_total", unmatched) or 0.0
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as http:
            for _ in range(1000):
                await http.get("/proxied" + url.format(f"{random.getrandbits(64):x}"))

        assert _routes(prefix) == expected
        if not expected:
            after = REGISTRY.get_sample_value("http_requests_total", unmatched)
            assert after == before + 1000
