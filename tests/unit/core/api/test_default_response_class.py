"""The app keeps FastAPI's own response path, so modelled routes serialise direct.

``FastAPI(default_response_class=ORJSONResponse)`` turned off the fast path that
serialises a route's return value straight to JSON bytes through its response
model (the framework only takes it while the response class is its default) and
made every response construction emit a ``FastAPIDeprecationWarning``. The app
no longer sets one. A route that returns an unmodelled dict is still answered
as ``application/json``.
"""

from __future__ import annotations

import warnings

from fastapi import APIRouter
from fastapi.datastructures import DefaultPlaceholder
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from pydantic import BaseModel

from baselith.core.api.factory import create_app


class Thing(BaseModel):
    id: str
    name: str


def _app():
    app = create_app()
    router = APIRouter()

    @router.get("/_t/modelled")
    async def modelled() -> Thing:
        return Thing(id="1", name="caffè ☕")

    @router.get("/_t/unmodelled")
    async def unmodelled():  # no annotation: no response model
        return {"items": [{"n": i} for i in range(3)], "text": "caffè ☕", "none": None}

    app.include_router(router)
    return app


def test_the_app_does_not_override_the_default_response_class() -> None:
    default = _app().router.default_response_class
    assert isinstance(default, DefaultPlaceholder)
    assert default.value is JSONResponse


def test_a_modelled_route_is_served_as_compact_utf8_json() -> None:
    response = TestClient(_app()).get("/_t/modelled")

    assert response.status_code == 200
    assert response.headers["content-type"] == "application/json"
    assert response.content == '{"id":"1","name":"caffè ☕"}'.encode()


def test_an_unmodelled_route_still_answers_application_json() -> None:
    response = TestClient(_app()).get("/_t/unmodelled")

    assert response.status_code == 200
    assert response.headers["content-type"] == "application/json"
    assert response.json() == {
        "items": [{"n": 0}, {"n": 1}, {"n": 2}],
        "text": "caffè ☕",
        "none": None,
    }
    assert response.content.startswith(b'{"items":[{"n":0}')  # compact


def test_responses_no_longer_raise_a_deprecation_warning_each() -> None:
    client = TestClient(_app())
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        client.get("/_t/modelled")
        client.get("/_t/unmodelled")

    assert [w for w in caught if "ORJSONResponse" in str(w.message)] == []
