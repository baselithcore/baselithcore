"""A failed run at the HTTP edge: 200 by default, its own status on request."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from baselith.core.middleware.cost_control import WORK_DONE_SCOPE_KEY
from baselith.core.models.chat import ChatResponse
from baselith.plugins.api_routers.routes import _outcome
from baselith.plugins.api_routers.routes import chat as chat_routes

pytestmark = pytest.mark.unit

_NOTICE = "Error processing request: provider 503"


class _Stream:
    """A drained-once chat stream whose run ended with ``error_code``."""

    run_id = "r-1"
    mode = "fresh"
    sources = None

    def __init__(self, code: str | None) -> None:
        self.error_code = code
        self._chunks = iter(["partial ", "[ERROR] not completed"])

    def __aiter__(self) -> _Stream:
        return self

    async def __anext__(self) -> str:
        try:
            return next(self._chunks)
        except StopIteration:
            raise StopAsyncIteration from None


class _Service:
    def __init__(self, code: str | None) -> None:
        self.code = code

    async def handle_chat_async(self, req: Any, run_id: str) -> ChatResponse:
        return ChatResponse(
            answer=_NOTICE, error=self.code is not None, error_code=self.code
        )

    async def handle_chat_stream_async(self, req: Any, run_id: Any = None) -> Any:
        return _Stream(self.code)


@pytest.fixture
def scopes() -> list[dict[str, Any]]:
    return []


def _client(
    monkeypatch: pytest.MonkeyPatch,
    code: str | None,
    *,
    enabled: bool,
    scopes: list[dict[str, Any]],
) -> TestClient:
    config = SimpleNamespace(
        chat_error_status_codes=enabled, chat_stream_timeout_seconds=30.0
    )
    monkeypatch.setattr(_outcome, "get_app_config", lambda: config)
    monkeypatch.setattr(chat_routes, "get_app_config", lambda: config)
    monkeypatch.setattr(chat_routes, "chat_service", _Service(code))
    app = FastAPI()
    app.include_router(chat_routes.router)
    for dependency in chat_routes.router.dependencies:
        app.dependency_overrides[dependency.dependency] = lambda: "admin"

    async def _observed(scope: Any, receive: Any, send: Any) -> None:
        await app(scope, receive, send)
        scopes.append(scope)

    return TestClient(_observed)


@pytest.mark.parametrize(
    ("code", "status"),
    [("budget_exceeded", 429), ("provider_unavailable", 503), ("run_failed", 500)],
)
def test_a_failed_run_takes_its_status_when_enabled(
    code: str,
    status: int,
    monkeypatch: pytest.MonkeyPatch,
    scopes: list[dict[str, Any]],
) -> None:
    client = _client(monkeypatch, code, enabled=True, scopes=scopes)

    response = client.post("/chat", json={"query": "q"})

    assert response.status_code == status
    assert response.headers["content-type"] == "application/problem+json"
    body = response.json()
    assert body["code"] == code and body["run_id"].startswith("chat-")
    assert "provider 503" not in response.text, "the failure text is for the log"
    # The run worked before it failed: the quota unit must not be given back.
    assert scopes[-1][WORK_DONE_SCOPE_KEY] is True


@pytest.mark.parametrize("code", ["budget_exceeded", "provider_unavailable"])
def test_the_default_is_still_200(
    code: str, monkeypatch: pytest.MonkeyPatch, scopes: list[dict[str, Any]]
) -> None:
    client = _client(monkeypatch, code, enabled=False, scopes=scopes)

    response = client.post("/chat", json={"query": "q"})

    assert response.status_code == 200
    body = response.json()
    assert (body["answer"], body["error"], body["error_code"]) == (_NOTICE, True, code)
    assert WORK_DONE_SCOPE_KEY not in scopes[-1]


@pytest.mark.parametrize("code", [None, "input_blocked", "invalid_request"])
def test_an_answer_about_the_request_is_200(
    code: str | None, monkeypatch: pytest.MonkeyPatch, scopes: list[dict[str, Any]]
) -> None:
    client = _client(monkeypatch, code, enabled=True, scopes=scopes)
    assert client.post("/chat", json={"query": "q"}).status_code == 200
    assert "event: error" not in client.post("/chat/stream", json={"query": "q"}).text


def test_a_failed_stream_ends_on_an_error_event_when_enabled(
    monkeypatch: pytest.MonkeyPatch, scopes: list[dict[str, Any]]
) -> None:
    client = _client(monkeypatch, "budget_exceeded", enabled=True, scopes=scopes)

    text = client.post("/chat/stream", json={"query": "q"}).text

    events = [block for block in text.split("\n\n") if block]
    assert "event: error" in events[-2] and "event: done" in events[-1]
    data = next(line for line in events[-2].splitlines() if line.startswith("data: "))
    assert json.loads(data[6:])["code"] == "budget_exceeded"
    # Numbered like every other event, so Last-Event-ID keeps counting.
    assert events[-2].startswith("id: 3") and events[-1].startswith("id: 4")


def test_a_failed_stream_keeps_its_old_shape_by_default(
    monkeypatch: pytest.MonkeyPatch, scopes: list[dict[str, Any]]
) -> None:
    client = _client(monkeypatch, "budget_exceeded", enabled=False, scopes=scopes)
    text = client.post("/chat/stream", json={"query": "q"}).text
    assert "event: error" not in text and "event: done" in text
