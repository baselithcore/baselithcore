"""What ``/webhooks`` shows a ``webhooks:read`` holder, and what it refuses.

A delivery record never carries the SSRF guard's resolution result, an endpoint
view never carries a header value, and a credential header is not accepted for
a plain-http public URL. Records written by an older build (full guard text in
``last_error``) are cut back when shown.
"""

from __future__ import annotations

from typing import Any

import anyio
import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from pydantic import SecretStr

import baselith.plugins.api_routers.routes.webhooks as webhooks_module
from baselith.core.auth.types import AuthRole, AuthUser
from baselith.core.config.webhooks import WebhookConfig
from baselith.core.context import set_tenant_context
from baselith.core.middleware import require_user
from baselith.core.webhooks.dispatcher import WebhookDispatcher
from baselith.core.webhooks.service import WebhookService
from baselith.core.webhooks.store import InMemoryWebhookStore
from baselith.core.webhooks.types import (
    DeliveryStatus,
    WebhookDelivery,
    WebhookEndpoint,
)

pytestmark = [pytest.mark.unit]

_USER = AuthUser(
    user_id="w", roles={AuthRole.USER}, scopes={"webhooks:read", "webhooks:write"}
)
TOKEN = "Bearer s3cr3t-receiver-token"
LEGACY_ERROR = (
    "ssrf_blocked: Host 'rebound.example' resolves to a blocked address (10.1.2.3)"
)


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(webhooks_module.router)

    async def fake_require_user(request: Request) -> str:
        request.state.user = _USER
        set_tenant_context(_USER.tenant_id)
        return _USER.user_id

    app.dependency_overrides[require_user] = fake_require_user
    return TestClient(app)


@pytest.fixture
def service(monkeypatch: pytest.MonkeyPatch) -> WebhookService:
    cfg = WebhookConfig(WEBHOOKS_ENABLED=True, WEBHOOK_ALLOW_INTERNAL=True)
    store = InMemoryWebhookStore()
    http = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(500))
    )
    svc = WebhookService(
        store=store, config=cfg, dispatcher=WebhookDispatcher(store, cfg, http)
    )
    monkeypatch.setattr(webhooks_module, "get_webhook_service", lambda: svc)
    return svc


def _create(client: TestClient, **body: Any) -> httpx.Response:
    payload = {"url": "https://hooks.test/r", **body}
    return client.post("/webhooks", json=payload)


def _legacy_failed_delivery(
    service: WebhookService, endpoint_id: str
) -> WebhookDelivery:
    record = WebhookDelivery(
        endpoint_id=endpoint_id,
        event_id="evt_1",
        event_type="a.b",
        tenant_id=_USER.tenant_id,
        url="https://rebound.example/hook",
        status=DeliveryStatus.FAILED,
        last_error=LEGACY_ERROR,
        payload={"data": {"k": 1}},
    )
    anyio.run(service.store.record_delivery, record)
    return record


def test_created_endpoint_view_masks_header_values(service: WebhookService) -> None:
    client = _client()
    created = _create(client, headers={"Authorization": TOKEN, "X-Env": "prod"})
    assert created.status_code == 201, created.text
    assert created.json()["endpoint"]["headers"] == {
        "Authorization": "***",
        "X-Env": "***",
    }
    assert TOKEN not in created.text
    # Delivery still uses the real values.
    stored = anyio.run(service.store.get_endpoint, created.json()["endpoint"]["id"])
    assert stored is not None
    assert stored.headers["Authorization"] == TOKEN


def test_listing_endpoints_masks_header_values(service: WebhookService) -> None:
    client = _client()
    _create(client, headers={"Authorization": TOKEN})
    listed = client.get("/webhooks")
    assert listed.status_code == 200
    assert listed.json()["endpoints"][0]["headers"] == {"Authorization": "***"}
    assert TOKEN not in listed.text


def test_listing_deliveries_cuts_a_legacy_guard_message(
    service: WebhookService,
) -> None:
    client = _client()
    endpoint_id = _create(client).json()["endpoint"]["id"]
    _legacy_failed_delivery(service, endpoint_id)
    listed = client.get("/webhooks/deliveries")
    assert listed.status_code == 200
    body = listed.json()["deliveries"][0]
    assert body["last_error"] == "ssrf_blocked"
    assert "10.1.2.3" not in listed.text
    assert "resolves" not in listed.text


def test_replay_response_is_sanitised_and_records_a_fixed_code(
    service: WebhookService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The replay answers with the *new* attempt; whatever the guard says about
    the host stays in the operator log."""
    import socket

    def fake(host, port, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.9.9.9", 0))]

    monkeypatch.setattr(socket, "getaddrinfo", fake)
    strict = WebhookConfig(WEBHOOKS_ENABLED=True, WEBHOOK_ALLOW_INTERNAL=False)
    service._config = strict
    service._dispatcher._config = strict
    # Added through the store: the registration guard would (rightly) refuse a
    # host that already resolves internally; this is the repointed-CNAME case.
    endpoint = WebhookEndpoint(
        tenant_id=_USER.tenant_id,
        url="https://rebound.example/hook",
        secret=SecretStr("whsec_x"),
    )
    anyio.run(service.store.add_endpoint, endpoint)
    record = _legacy_failed_delivery(service, endpoint.id)
    replayed = _client().post(f"/webhooks/deliveries/{record.id}/replay")
    assert replayed.status_code == 200, replayed.text
    assert replayed.json()["delivery"]["last_error"] == "ssrf_blocked"
    assert "10.9.9.9" not in replayed.text


def test_registration_refuses_a_credential_header_for_public_http(
    service: WebhookService,
) -> None:
    client = _client()
    refused = _create(
        client, url="http://hooks.test/r", headers={"Authorization": TOKEN}
    )
    assert refused.status_code == 422
    assert TOKEN not in refused.text
    assert "Authorization" in refused.text
    assert client.get("/webhooks").json()["endpoints"] == []
    # https and header-free http are accepted.
    assert (
        _create(
            client, url="https://hooks.test/r", headers={"Authorization": TOKEN}
        ).status_code
        == 201
    )
    assert _create(client, url="http://hooks.test/r").status_code == 201
