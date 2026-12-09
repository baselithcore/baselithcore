"""A verified A2A peer is a named client; an unverified header names nobody.

``X-A2A-Peer`` is MAC-bound: a request that declares a peer verifies against
that peer's own secret, so once the signature is accepted the peer id is as
authenticated as a token's ``client_id``. The agent turn behind the request used
to run with no trace of which peer asked. Only a *verified* peer is recorded:
an unsigned deployment, a shared-secret request and a forged header all leave
the task without a principal, exactly as before.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from pydantic import SecretStr

fastapi = pytest.importorskip("fastapi")
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from baselith.core.a2a.agent_card import AgentCard  # noqa: E402
from baselith.core.a2a.router import create_a2a_router  # noqa: E402
from baselith.core.a2a.security import build_signature_headers  # noqa: E402
from baselith.core.a2a.server import EchoA2AServer  # noqa: E402
from baselith.core.auth import AgentPrincipal, current_principal  # noqa: E402

pytestmark = [pytest.mark.unit]

PEER_SECRET = "secret-alpha-0123456789"


class _Spy(EchoA2AServer):
    def __init__(self, card: AgentCard) -> None:
        super().__init__(card)
        self.seen: list[AgentPrincipal | None] = []

    async def handle_message(self, message, context_id, metadata=None):
        self.seen.append(current_principal())
        return await super().handle_message(message, context_id, metadata)


def _body(method: str) -> bytes:
    return json.dumps(
        {
            "jsonrpc": "2.0",
            "method": method,
            "id": "1",
            "params": {
                "message": {
                    "role": "user",
                    "parts": [{"kind": "text", "text": "hi"}],
                    "messageId": "m1",
                }
            },
        }
    ).encode()


def _serve() -> tuple[TestClient, _Spy]:
    spy = _Spy(AgentCard(name="echo", description="echo agent"))
    app = FastAPI()
    app.include_router(create_a2a_router(spy))
    return TestClient(app), spy


def _post(client: TestClient, method: str, headers: dict[str, str]) -> Any:
    return client.post(
        "/a2a",
        content=_body(method),
        headers={"Content-Type": "application/json", **headers},
    )


def _as_peer(monkeypatch, body: bytes) -> dict[str, str]:
    monkeypatch.setenv("BASELITH_A2A_PEER_ID", "alpha")
    monkeypatch.setenv("BASELITH_A2A_PEER_SECRETS", f"alpha={PEER_SECRET}")
    monkeypatch.delenv("BASELITH_A2A_SHARED_SECRET", raising=False)
    return build_signature_headers(body, SecretStr(PEER_SECRET))


@pytest.mark.parametrize("method", ["message/send", "message/stream"])
def test_a_verified_peer_is_the_client_of_the_turn(monkeypatch, method) -> None:
    client, spy = _serve()
    headers = _as_peer(monkeypatch, _body(method))

    response = _post(client, method, headers)

    assert response.status_code == 200
    (seen,) = spy.seen
    assert seen == AgentPrincipal(client_id="alpha")
    assert seen.delegated is False, "a peer is named, not narrowed"
    assert current_principal() is None


def test_the_shared_secret_names_no_peer(monkeypatch) -> None:
    client, spy = _serve()
    monkeypatch.setenv("BASELITH_A2A_SHARED_SECRET", "mesh-secret")
    monkeypatch.delenv("BASELITH_A2A_PEER_SECRETS", raising=False)
    monkeypatch.delenv("BASELITH_A2A_PEER_ID", raising=False)
    body = _body("message/send")

    response = _post(
        client, "message/send", build_signature_headers(body, SecretStr("mesh-secret"))
    )

    assert response.status_code == 200
    assert spy.seen == [None]


def test_an_unsigned_deployment_does_not_believe_the_header(monkeypatch) -> None:
    client, spy = _serve()
    for name in (
        "BASELITH_A2A_SHARED_SECRET",
        "BASELITH_A2A_PEER_SECRETS",
        "BASELITH_A2A_PEER_ID",
    ):
        monkeypatch.delenv(name, raising=False)

    response = _post(client, "message/send", {"X-A2A-Peer": "alpha"})

    assert response.status_code == 200
    assert spy.seen == [None]


def test_a_forged_peer_header_never_reaches_the_agent(monkeypatch) -> None:
    client, spy = _serve()
    headers = _as_peer(monkeypatch, _body("message/send"))
    headers["X-A2A-Peer"] = "beta"

    response = _post(client, "message/send", headers)

    assert response.status_code == 401
    assert spy.seen == []


def test_a_principal_the_request_already_carries_is_not_replaced() -> None:
    from baselith.core.a2a.peer_identity import verified_peer
    from baselith.core.auth import bind_principal, reset_principal

    delegation = AgentPrincipal(
        user_id="alice", client_id="agent-7", scopes=frozenset({"reports:read"})
    )
    token = bind_principal(delegation)
    try:
        assert verified_peer("alpha", signed=True) is None
    finally:
        reset_principal(token)

    assert verified_peer("alpha", signed=True) == AgentPrincipal(client_id="alpha")
    assert verified_peer("alpha", signed=False) is None
    assert verified_peer(None, signed=True) is None
