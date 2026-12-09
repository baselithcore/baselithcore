"""Gzip defaults: a cheaper level and no compression of near-empty bodies.

Level 6 cost ~3x the CPU of level 3 for ~3% fewer bytes on a JSON body, and a
response under ~1 KB gains little on the wire for the work and the header.
"""

from __future__ import annotations

import inspect

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from baselith.core.api.factory import create_app
from baselith.core.middleware.optimization import SmartGzipMiddleware


def test_the_middleware_defaults_to_level_three_and_one_kilobyte() -> None:
    params = inspect.signature(SmartGzipMiddleware.__init__).parameters
    assert params["compresslevel"].default == 3
    assert params["minimum_size"].default == 1000


def test_the_app_installs_it_with_a_one_kilobyte_floor() -> None:
    app = create_app()
    gzip_layers = [m for m in app.user_middleware if m.cls is SmartGzipMiddleware]
    assert len(gzip_layers) == 1
    assert gzip_layers[0].kwargs["minimum_size"] == 1000


def _client(body: dict) -> TestClient:
    app = FastAPI()

    @app.get("/x")
    async def x() -> JSONResponse:
        return JSONResponse(body)

    app.add_middleware(SmartGzipMiddleware)
    return TestClient(app)


def test_a_small_body_is_left_alone() -> None:
    response = _client({"k": "v" * 600}).get("/x", headers={"Accept-Encoding": "gzip"})

    assert "content-encoding" not in response.headers


def test_a_large_body_is_compressed_and_round_trips() -> None:
    body = {"items": [{"id": i, "name": f"item-{i}"} for i in range(200)]}
    client = _client(body)

    response = client.get("/x", headers={"Accept-Encoding": "gzip"})

    assert response.headers["content-encoding"] == "gzip"
    assert response.json() == body
