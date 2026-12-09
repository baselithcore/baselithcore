"""The chat WebSocket is metered like the REST chat surface.

``QuotaMiddleware`` and ``CostControlMiddleware`` are HTTP-only: a WebSocket
scope passes straight through both, and ``CostController.track_tokens`` is a
no-op without a per-request context. A caller whose daily quota was spent could
open ``/chat/ws`` and keep chatting, every turn running without a token, graph
query or hop ceiling. The per-turn gate therefore also takes a quota unit (and
gives it back when the turn did no work) and opens a fresh cost context.

The inbound frame is bounded before it is parsed, and a frame that is not a JSON
object costs an error frame instead of the connection.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI, WebSocketDisconnect
from fastapi.testclient import TestClient

import baselith.core.middleware.quota as qm
import baselith.plugins.api_routers.routes.chat_ws as chat_ws_module
from baselith.core.auth.types import AuthRole, AuthUser
from baselith.core.config import SecurityConfig
from baselith.core.middleware.cost_control import (
    BudgetExceededError,
    cost_controller,
)
from baselith.core.middleware.security import SecurityManager
from baselith.core.quotas.manager import QuotaExceededError, QuotaWindow
from baselith.plugins.api_routers.routes.chat_ws import router

HEADERS = {"x-api-key": "k"}
BUDGET_DETAIL = "Request budget exceeded for this deployment."


class _Auth:
    async def authenticate(self, auth_header: str | None) -> AuthUser:
        if auth_header:
            return AuthUser(user_id="user-1", tenant_id="t1", roles={AuthRole.USER})
        return AuthUser(user_id="anonymous", roles={AuthRole.ANONYMOUS})


class _Service:
    """Streams ``chunks``; records the cost stats each turn started with."""

    def __init__(self, chunks: list[str], *, tokens: int = 0) -> None:
        self.chunks = chunks
        self.tokens = tokens
        self.requests: list[Any] = []
        self.stats_at_start: list[Any] = []

    async def handle_chat_stream_async(self, req: Any):
        self.requests.append(req)
        stats = cost_controller.get_stats()
        self.stats_at_start.append(None if stats is None else stats.tokens_used)

        async def _stream():
            if self.tokens:
                cost_controller.track_tokens(self.tokens, model="m")
            for chunk in self.chunks:
                yield chunk

        return _stream()


class _FailingSetupService:
    def __init__(self) -> None:
        self.calls = 0

    async def handle_chat_stream_async(self, req: Any):
        self.calls += 1
        raise RuntimeError("orchestrator unavailable")


class _Quota:
    """Records what the middleware's store API receives, and can refuse."""

    def __init__(self, *, exceeded: bool = False, down: bool = False) -> None:
        self.exceeded = exceeded
        self.down = down
        self.consumed: list[tuple[str, str]] = []
        self.refunded: list[tuple[str, str]] = []
        self.whens: list[Any] = []

    async def check_and_consume_pair(self, ident, tid, *, now=None, **_):
        if self.down:
            raise ConnectionError("redis is down")
        if self.exceeded:
            raise QuotaExceededError(ident, QuotaWindow.DAILY, 5, 5)
        self.consumed.append((ident, tid))
        self.whens.append(now)

    async def refund_pair(self, ident, tid, *, now=None, **_):
        self.refunded.append((ident, tid))
        assert now == self.whens[len(self.refunded) - 1]  # same period keys


def _security_config() -> MagicMock:
    config = MagicMock(spec=SecurityConfig)
    config.auth_required = True
    config.api_keys_admin = set()
    config.api_keys_job = set()
    config.api_keys_user = set()
    config.rate_limit_window_seconds = 60
    config.rate_limit_user_per_minute = 100
    config.auth_failure_limit_per_minute = 20
    return config


@pytest.fixture
def make_client(monkeypatch):
    def _make(service: Any, quota: _Quota | None = None, *, quotas_enabled=True):
        manager = SecurityManager(_security_config())
        manager.rate_limiter = AsyncMock()
        monkeypatch.setattr(
            "baselith.core.auth.manager.get_auth_manager", lambda: _Auth()
        )
        monkeypatch.setattr(chat_ws_module, "_get_security_manager", lambda: manager)
        monkeypatch.setattr(chat_ws_module, "_get_chat_service", lambda: service)
        monkeypatch.setattr(
            qm, "get_quota_config", lambda: SimpleNamespace(enabled=quotas_enabled)
        )
        monkeypatch.setattr(qm, "get_quota_manager", lambda: quota)
        monkeypatch.setattr(cost_controller, "enabled", True)
        app = FastAPI()
        app.include_router(router)
        return TestClient(app)

    return _make


# --------------------------------------------------------------------- quota


def test_each_turn_takes_one_quota_unit_on_identity_and_tenant(make_client):
    quota = _Quota()
    client = make_client(_Service(["a"]), quota)

    with client.websocket_connect("/chat/ws", headers=HEADERS) as ws:
        for turn in ("one", "two"):
            ws.send_json({"query": turn})
            assert ws.receive_json()["type"] == "chunk"
            assert ws.receive_json()["type"] == "final"

    assert quota.consumed == [("user-1", "t1"), ("user-1", "t1")]
    assert quota.refunded == []


def test_an_exhausted_quota_costs_an_error_frame_not_a_model_call(make_client):
    quota = _Quota(exceeded=True)
    service = _Service(["a"])
    client = make_client(service, quota)

    with client.websocket_connect("/chat/ws", headers=HEADERS) as ws:
        ws.send_json({"query": "still chatting?"})
        frame = ws.receive_json()
        assert frame["type"] == "error"
        assert frame["detail"] == "Quota exceeded for the daily window"
        assert int(frame["retry_after"]) >= 1  # seconds to the window rollover

        # The connection survives: once the window has room the next turn runs.
        quota.exceeded = False
        ws.send_json({"query": "now?"})
        assert ws.receive_json()["type"] == "chunk"

    assert [r.query for r in service.requests] == ["now?"]


def test_an_unreachable_quota_store_refuses_the_turn(make_client):
    quota = _Quota(down=True)
    service = _Service(["a"])
    client = make_client(service, quota)

    with client.websocket_connect("/chat/ws", headers=HEADERS) as ws:
        ws.send_json({"query": "hello"})
        frame = ws.receive_json()

    assert frame["type"] == "error"
    assert frame["detail"] == "Quota service unavailable"
    assert frame["retry_after"] == "5"
    assert service.requests == []  # refused, not admitted unmetered


def test_quotas_off_never_touches_the_store(make_client):
    service = _Service(["a"])
    client = make_client(service, quota=None, quotas_enabled=False)

    with client.websocket_connect("/chat/ws", headers=HEADERS) as ws:
        ws.send_json({"query": "hello"})
        assert ws.receive_json()["type"] == "chunk"

    assert len(service.requests) == 1  # get_quota_manager() would return None


def test_an_invalid_frame_burns_no_quota(make_client):
    quota = _Quota()
    client = make_client(_Service(["a"]), quota)

    with client.websocket_connect("/chat/ws", headers=HEADERS) as ws:
        ws.send_json({"query": ""})
        assert ws.receive_json()["type"] == "error"

    assert quota.consumed == []


def test_a_turn_that_never_started_gives_its_unit_back(make_client):
    quota = _Quota()
    service = _FailingSetupService()
    client = make_client(service, quota)

    with pytest.raises(Exception):
        with client.websocket_connect("/chat/ws", headers=HEADERS) as ws:
            ws.send_json({"query": "hello"})
            ws.receive_json()

    assert service.calls == 1
    assert quota.consumed == [("user-1", "t1")]
    assert quota.refunded == [("user-1", "t1")]


def test_a_turn_that_ran_keeps_its_unit(make_client, monkeypatch):
    """A stream that stalled and timed out did the work: nothing is refunded."""
    quota = _Quota()

    class _Stalling:
        async def handle_chat_stream_async(self, req: Any):
            import asyncio

            async def _stream():
                yield "partial"
                await asyncio.sleep(3600)

            return _stream()

    monkeypatch.setattr(chat_ws_module, "_stream_timeout_seconds", lambda: 0.2)
    client = make_client(_Stalling(), quota)

    with client.websocket_connect("/chat/ws", headers=HEADERS) as ws:
        ws.send_json({"query": "hello"})
        assert ws.receive_json()["type"] == "chunk"
        assert ws.receive_json()["detail"] == "stream timed out"
        assert ws.receive_json()["type"] == "final"

    assert quota.refunded == []


# ---------------------------------------------------------------------- cost


def test_each_turn_starts_with_a_fresh_cost_context(make_client):
    service = _Service(["a"])
    client = make_client(service, _Quota())

    with client.websocket_connect("/chat/ws", headers=HEADERS) as ws:
        for turn in ("one", "two"):
            ws.send_json({"query": turn})
            assert ws.receive_json()["type"] == "chunk"
            assert ws.receive_json()["type"] == "final"

    # Without a context ``track_tokens`` is a silent no-op (None), so the
    # token ceiling never applied to a socket; with one, every turn starts at 0.
    assert service.stats_at_start == [0, 0]


def test_a_token_budget_breach_ends_the_turn_not_the_connection(
    make_client, monkeypatch
):
    monkeypatch.setattr(cost_controller, "agent_max_tokens", 100)
    quota = _Quota()
    service = _Service(["never sent"], tokens=500)
    client = make_client(service, quota)

    with client.websocket_connect("/chat/ws", headers=HEADERS) as ws:
        ws.send_json({"query": "expensive"})
        frame = ws.receive_json()
        assert frame == {"type": "error", "detail": BUDGET_DETAIL}  # no thresholds

        service.tokens = 10  # the next turn is within budget again
        ws.send_json({"query": "cheap"})
        assert ws.receive_json()["type"] == "chunk"
        assert ws.receive_json()["type"] == "final"

    assert quota.refunded == []  # the budget was spent: the unit stays spent


def test_a_budget_breach_while_starting_the_turn_is_an_error_frame(
    make_client, monkeypatch
):
    quota = _Quota()

    class _Breaching:
        async def handle_chat_stream_async(self, req: Any):
            raise BudgetExceededError("Token limit exceeded: 12000/10000")

    client = make_client(_Breaching(), quota)

    with client.websocket_connect("/chat/ws", headers=HEADERS) as ws:
        ws.send_json({"query": "expensive"})
        assert ws.receive_json() == {"type": "error", "detail": BUDGET_DETAIL}

    assert quota.refunded == []


# --------------------------------------------------------------------- frames


def test_an_oversized_frame_is_refused_before_it_is_parsed(make_client, monkeypatch):
    service = _Service(["a"])
    client = make_client(service, _Quota())

    def _must_not_parse(*_a, **_k):
        raise AssertionError("an oversized frame was handed to the JSON parser")

    monkeypatch.setattr(chat_ws_module.json, "loads", _must_not_parse)

    with client.websocket_connect("/chat/ws", headers=HEADERS) as ws:
        ws.send_text("x" * (chat_ws_module.MAX_FRAME_CHARS + 1))
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_json()

    assert closed.value.code == 1009  # Message Too Big
    assert service.requests == []


def test_a_frame_at_the_cap_still_reaches_the_parser(make_client):
    service = _Service(["a"])
    client = make_client(service, _Quota())
    padding = " " * (chat_ws_module.MAX_FRAME_CHARS - len('{"query": "hi"}'))

    with client.websocket_connect("/chat/ws", headers=HEADERS) as ws:
        ws.send_text('{"query": "hi"}' + padding)
        assert ws.receive_json()["type"] == "chunk"


@pytest.mark.parametrize("frame", ["not json at all", "[1, 2, 3]", '"query"', "null"])
def test_a_frame_that_is_not_a_json_object_costs_an_error_frame(make_client, frame):
    service = _Service(["a"])
    quota = _Quota()
    client = make_client(service, quota)

    with client.websocket_connect("/chat/ws", headers=HEADERS) as ws:
        ws.send_text(frame)
        assert ws.receive_json() == {
            "type": "error",
            "detail": "frame must be a JSON object",
        }
        ws.send_json({"query": "recovered"})
        assert ws.receive_json()["type"] == "chunk"

    assert [r.query for r in service.requests] == ["recovered"]
    assert quota.consumed == [("user-1", "t1")]


def test_a_binary_frame_costs_an_error_frame(make_client):
    service = _Service(["a"])
    client = make_client(service, _Quota())

    with client.websocket_connect("/chat/ws", headers=HEADERS) as ws:
        ws.send_bytes(b'{"query": "hi"}')
        assert ws.receive_json() == {
            "type": "error",
            "detail": "binary frames are not supported",
        }
        ws.send_json({"query": "text works"})
        assert ws.receive_json()["type"] == "chunk"


def test_a_deeply_nested_frame_is_an_error_frame_not_a_dropped_connection():
    """100 000 opening brackets is under the size cap yet deeper than the parser's stack."""
    from baselith.plugins.api_routers.routes import chat_ws

    assert chat_ws._parse_frame("[" * 100_000) is None
    assert chat_ws._parse_frame('{"query": "hi"}') == {"query": "hi"}
