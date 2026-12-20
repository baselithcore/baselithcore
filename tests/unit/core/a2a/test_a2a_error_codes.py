"""A2A 0.3.0 error codes on the wire, and a client that reads both code tables.

BaselithCore used to number the A2A errors from -32003 instead of -32001, so a
conformant peer that mapped -32001 to "task not found" never matched, and read
-32003 (ours: task not found) as "push notifications unsupported". The server
now speaks the spec table. The client reads that table *and* the one older
BaselithCore servers emitted, because a mesh is never upgraded in one step.

The two tables overlap on -32003, -32004 and -32007 with different meanings, so
a legacy code is only reinterpreted when its message is the one the older
server produced; a spec-conformant peer's -32003 stays "push unsupported".
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from baselith.core.a2a.agent_card import AgentCard
from baselith.core.a2a.client import A2AClient
from baselith.core.a2a.guards import A2A_ERROR_UNAUTHORIZED
from baselith.core.a2a.protocol import (
    ErrorCode,
    JSONRPCError,
    canonical_error_code,
)
from baselith.core.a2a.server import EchoA2AServer
from baselith.core.a2a.types import Message, Task, TaskState

fastapi = pytest.importorskip("fastapi")
from fastapi import FastAPI  # noqa: E402

from baselith.core.a2a.router import create_a2a_router  # noqa: E402

_PEER = "http://peer.test"

_A2A_ENV = (
    "BASELITH_A2A_SHARED_SECRET",
    "BASELITH_A2A_PEER_SECRETS",
    "BASELITH_A2A_PEER_ID",
    "BASELITH_A2A_ALLOW_UNAUTHENTICATED",
    "BASELITH_A2A_ALLOW_LEGACY_NONCELESS",
)


@pytest.fixture(autouse=True)
def _clean_a2a_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _A2A_ENV:
        monkeypatch.delenv(name, raising=False)


# The A2A 0.3.0 specification, section 8.2.
_SPEC_TABLE = {
    "TASK_NOT_FOUND": -32001,
    "TASK_NOT_CANCELABLE": -32002,
    "PUSH_NOTIFICATION_NOT_SUPPORTED": -32003,
    "UNSUPPORTED_OPERATION": -32004,
    "CONTENT_TYPE_NOT_SUPPORTED": -32005,
    "INVALID_AGENT_RESPONSE": -32006,
    "AUTHENTICATED_EXTENDED_CARD_NOT_CONFIGURED": -32007,
}


def _card() -> AgentCard:
    return AgentCard(name="echo", description="Echo agent", endpoint=_PEER)


def _rpc(method: str, **params: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": 7, "method": method, "params": params}


def _client_over(transport: httpx.AsyncBaseTransport) -> A2AClient:
    client = A2AClient(_card())
    # ``connect()`` builds the SSRF-hardened real-network client; skip it.
    client._client = httpx.AsyncClient(transport=transport, base_url=_PEER)
    return client


def _client_for_peer(error: dict[str, Any]) -> A2AClient:
    """A client whose peer answers every call with the given JSON-RPC error."""

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        return httpx.Response(
            200, json={"jsonrpc": "2.0", "id": body["id"], "error": error}
        )

    return _client_over(httpx.MockTransport(handler))


# ---------------------------------------------------------------------------
# The table
# ---------------------------------------------------------------------------


class TestCodeTable:
    @pytest.mark.parametrize(("name", "code"), sorted(_SPEC_TABLE.items()))
    def test_matches_the_specification(self, name: str, code: int) -> None:
        assert getattr(ErrorCode, name) == code

    def test_baselith_only_members_stay_clear_of_the_spec_range(self) -> None:
        spec_codes = set(_SPEC_TABLE.values())

        assert ErrorCode.TIMEOUT not in spec_codes
        assert ErrorCode.CAPABILITY_NOT_FOUND not in spec_codes
        assert ErrorCode.AGENT_UNAVAILABLE == -32000

    def test_unauthorized_is_not_the_task_not_found_code(self) -> None:
        assert A2A_ERROR_UNAUTHORIZED != ErrorCode.TASK_NOT_FOUND
        assert A2A_ERROR_UNAUTHORIZED not in set(_SPEC_TABLE.values())

    def test_factories_use_the_spec_codes(self) -> None:
        assert JSONRPCError.task_not_found("t").code == -32001
        assert JSONRPCError.push_notification_not_supported().code == -32003


# ---------------------------------------------------------------------------
# What the server puts on the wire
# ---------------------------------------------------------------------------


class TestServerEmitsTheSpecTable:
    async def test_tasks_get_of_an_unknown_task(self) -> None:
        response = await EchoA2AServer(_card()).dispatch(_rpc("tasks/get", id="nope"))

        assert response["error"]["code"] == -32001

    async def test_tasks_cancel_of_an_unknown_task(self) -> None:
        response = await EchoA2AServer(_card()).dispatch(
            _rpc("tasks/cancel", id="nope")
        )

        assert response["error"]["code"] == -32001

    async def test_tasks_cancel_of_a_finished_task(self) -> None:
        server = EchoA2AServer(_card())
        task = Task.create(TaskState.COMPLETED)
        await server.task_store.save(task)

        response = await server.dispatch(_rpc("tasks/cancel", id=task.id))

        assert response["error"]["code"] == -32002

    @pytest.mark.parametrize(
        "method",
        ["tasks/pushNotificationConfig/set", "tasks/pushNotificationConfig/list"],
    )
    async def test_push_notification_methods(self, method: str) -> None:
        response = await EchoA2AServer(_card()).dispatch(_rpc(method))

        assert response["error"]["code"] == -32003

    async def test_resubscribe_of_an_unknown_task(self) -> None:
        server = EchoA2AServer(_card())

        events = [
            e async for e in server.dispatch_stream(_rpc("tasks/resubscribe", id="x"))
        ]

        assert events[0]["error"]["code"] == -32001

    def test_unsigned_request_is_refused_with_its_own_code(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fastapi.testclient import TestClient

        monkeypatch.setenv("BASELITH_A2A_SHARED_SECRET", "mesh-secret")
        app = FastAPI()
        app.include_router(create_a2a_router(EchoA2AServer(_card())))

        response = TestClient(app).post("/a2a", json=_rpc("tasks/get", id="x"))

        assert response.status_code == 401
        assert response.json()["error"]["code"] == A2A_ERROR_UNAUTHORIZED
        assert response.json()["error"]["code"] != ErrorCode.TASK_NOT_FOUND


# ---------------------------------------------------------------------------
# Reading the legacy table
# ---------------------------------------------------------------------------

# What a pre-change BaselithCore server put on the wire, with its messages.
_LEGACY = [
    pytest.param(-32003, "Task not found: t-1", -32001, id="task-not-found"),
    pytest.param(
        -32004,
        "Task t-1 is already in terminal state: completed",
        -32002,
        id="not-cancelable",
    ),
    pytest.param(
        -32007,
        "Push notifications are not supported by this agent",
        -32003,
        id="push-unsupported",
    ),
]
# What a spec-conformant peer sends: the same numbers, different meaning.
_SPEC_PEER = [
    pytest.param(-32001, "Task not found", -32001, id="task-not-found"),
    pytest.param(-32002, "Task cannot be canceled", -32002, id="not-cancelable"),
    pytest.param(
        -32003, "Push Notification is not supported", -32003, id="push-unsupported"
    ),
    pytest.param(-32004, "This operation is not supported", -32004, id="unsupported"),
    pytest.param(
        -32007, "Authenticated Extended Card not configured", -32007, id="no-card"
    ),
    pytest.param(-32601, "Method not found: x", -32601, id="json-rpc-standard"),
]


class TestCanonicalCode:
    @pytest.mark.parametrize(("code", "message", "expected"), _LEGACY)
    def test_legacy_baselith_codes_map_to_the_spec(
        self, code: int, message: str, expected: int
    ) -> None:
        assert canonical_error_code(code, message) == expected

    @pytest.mark.parametrize(("code", "message", "expected"), _SPEC_PEER)
    def test_spec_codes_are_left_alone(
        self, code: int, message: str, expected: int
    ) -> None:
        assert canonical_error_code(code, message) == expected

    @pytest.mark.parametrize("message", [None, "", "Task gone", "Server on fire"])
    def test_an_unrecognised_message_is_never_reinterpreted(
        self, message: str | None
    ) -> None:
        for code in (-32003, -32004, -32007):
            assert canonical_error_code(code, message) == code

    def test_error_object_exposes_the_canonical_code(self) -> None:
        error = JSONRPCError(-32003, "Task not found: t-1", "t-1")

        assert error.canonical_code == ErrorCode.TASK_NOT_FOUND
        assert error.code == -32003  # the wire value is untouched


class TestClientReadsBothTables:
    @pytest.mark.parametrize(("code", "message", "expected"), _LEGACY)
    async def test_legacy_peer(self, code: int, message: str, expected: int) -> None:
        client = _client_for_peer({"code": code, "message": message})

        response = await client.invoke("tasks/get", {"id": "t-1"})

        assert not response.success
        assert response.error_code == expected
        assert response.raw_error_code == code
        assert response.error_message == message

    @pytest.mark.parametrize(("code", "message", "expected"), _SPEC_PEER)
    async def test_spec_peer(self, code: int, message: str, expected: int) -> None:
        client = _client_for_peer({"code": code, "message": message})

        response = await client.invoke("tasks/get", {"id": "t-1"})

        assert response.error_code == expected
        assert response.raw_error_code == code

    async def test_against_the_real_server(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("BASELITH_A2A_ALLOW_UNAUTHENTICATED", "true")
        app = FastAPI()
        app.include_router(create_a2a_router(EchoA2AServer(_card())))
        client = _client_over(httpx.ASGITransport(app=app))

        missing = await client.invoke("tasks/get", {"id": "nope"})

        assert missing.error_code == ErrorCode.TASK_NOT_FOUND == -32001
        assert missing.raw_error_code == -32001

    async def test_a_successful_call_carries_no_error_code(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("BASELITH_A2A_ALLOW_UNAUTHENTICATED", "true")
        app = FastAPI()
        app.include_router(create_a2a_router(EchoA2AServer(_card())))
        client = _client_over(httpx.ASGITransport(app=app))

        response = await client.invoke(
            "message/send", {"message": Message.user_message("hi").to_dict()}
        )

        assert response.success
        assert response.error_code is None
        assert response.raw_error_code is None


class TestClientReadsBothTimestamps:
    """A peer's task parses whichever timestamp form it carries."""

    @pytest.mark.parametrize(
        "timestamp", [1_767_225_600.0, "2026-01-01T00:00:00.000Z"], ids=["float", "iso"]
    )
    async def test_task_from_a_peer(self, timestamp: Any) -> None:
        payload = {
            "id": "t-1",
            "kind": "task",
            "contextId": "c-1",
            "status": {"state": "completed", "timestamp": timestamp},
        }

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200, json={"jsonrpc": "2.0", "id": 1, "result": payload}
            )

        client = _client_over(httpx.MockTransport(handler))

        response = await client.invoke("tasks/get", {"id": "t-1"})
        task = Task.from_dict(response.result)

        assert task.status.state is TaskState.COMPLETED
        assert task.status.timestamp == pytest.approx(1_767_225_600.0, abs=0.001)

    async def test_task_from_the_real_server(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("BASELITH_A2A_ALLOW_UNAUTHENTICATED", "true")
        app = FastAPI()
        app.include_router(create_a2a_router(EchoA2AServer(_card())))
        client = _client_over(httpx.ASGITransport(app=app))

        response = await client.invoke(
            "message/send", {"message": Message.user_message("hi").to_dict()}
        )

        assert isinstance(response.result["status"]["timestamp"], str)
        task = Task.from_dict(response.result)
        assert task.status.state is TaskState.COMPLETED
        assert isinstance(task.status.timestamp, float)
