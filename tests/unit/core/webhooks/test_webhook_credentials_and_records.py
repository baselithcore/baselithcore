"""Webhook credentials stay off plain http; delivery records stay oracle-free.

* An endpoint whose static headers carry a credential (a receiver's bearer
  token, an API key) is refused when registered and, for a record stored before
  that check existed, at dispatch: nothing is sent and the record carries a
  fixed code.
* The SSRF guard's wording names what a host resolved to. It goes to the
  operator log; the delivery record keeps a fixed ``ssrf_blocked`` code, and a
  record written by an older build is cut back to that code when it is shown.
* Endpoint header values are never part of an API view.
"""

from __future__ import annotations

import socket
from unittest.mock import MagicMock

import httpx
import pytest
from pydantic import SecretStr

from baselith.core.config.webhooks import WebhookConfig
from baselith.core.security.cleartext import InsecureCredentialTransportError
from baselith.core.webhooks.dispatcher import WebhookDispatcher
from baselith.core.webhooks.service import WebhookService
from baselith.core.webhooks.store import InMemoryWebhookStore
from baselith.core.webhooks.types import (
    DeliveryStatus,
    WebhookDelivery,
    WebhookEndpoint,
    WebhookEvent,
)

TOKEN = "Bearer s3cr3t-receiver-token"


def _config(**kw) -> WebhookConfig:
    base = dict(
        WEBHOOKS_ENABLED=True,
        WEBHOOK_ALLOW_INTERNAL=True,  # skip DNS in tests
        WEBHOOK_RETRY_BACKOFF_SECONDS=0,
        WEBHOOK_MAX_ATTEMPTS=3,
    )
    base.update(kw)
    return WebhookConfig(**base)


def _endpoint(**kw) -> WebhookEndpoint:
    defaults = dict(url="https://hooks.test/r", secret=SecretStr("whsec_test"))
    defaults.update(kw)
    return WebhookEndpoint(**defaults)


def _dispatcher(handler, config=None) -> WebhookDispatcher:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return WebhookDispatcher(
        InMemoryWebhookStore(), config or _config(), http_client=client
    )


# --- credentials over plain http ------------------------------------------


@pytest.mark.asyncio
async def test_stored_credential_header_is_not_sent_over_public_http():
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200)

    disp = _dispatcher(handler)
    endpoint = _endpoint(url="http://hooks.test/r", headers={"Authorization": TOKEN})
    delivery = await disp.deliver(endpoint, WebhookEvent(type="chat.done"))
    assert calls == []  # no connection, no retry
    assert delivery.status == DeliveryStatus.FAILED
    assert delivery.last_error == "insecure_credential_transport"
    assert delivery.attempts == 0
    assert TOKEN not in delivery.model_dump_json()
    await disp.aclose()


@pytest.mark.asyncio
async def test_credential_header_over_https_and_plain_header_over_http_still_deliver():
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200)

    disp = _dispatcher(handler)
    event = WebhookEvent(type="chat.done")
    secure = await disp.deliver(
        _endpoint(url="https://hooks.test/r", headers={"Authorization": TOKEN}), event
    )
    plain = await disp.deliver(
        _endpoint(url="http://hooks.test/r", headers={"X-Env": "prod"}), event
    )
    assert secure.status == plain.status == DeliveryStatus.SUCCESS
    assert len(calls) == 2
    await disp.aclose()


@pytest.mark.asyncio
async def test_loopback_http_keeps_working_with_a_credential_header():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200)

    disp = _dispatcher(handler)
    endpoint = _endpoint(url="http://localhost:9000/r", headers={"X-Api-Key": "k-1"})
    delivery = await disp.deliver(endpoint, WebhookEvent(type="e"))
    assert delivery.status == DeliveryStatus.SUCCESS
    assert seen[0].headers["x-api-key"] == "k-1"
    await disp.aclose()


@pytest.mark.asyncio
async def test_private_literal_needs_the_internal_allowance():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200)

    endpoint = _endpoint(url="http://10.0.0.5/r", headers={"Authorization": TOKEN})
    allowed = _dispatcher(handler, _config(WEBHOOK_ALLOW_INTERNAL=True))
    assert (await allowed.deliver(endpoint, WebhookEvent(type="e"))).status == (
        DeliveryStatus.SUCCESS
    )
    await allowed.aclose()
    strict = _dispatcher(handler, _config(WEBHOOK_ALLOW_INTERNAL=False))
    refused = await strict.deliver(endpoint, WebhookEvent(type="e"))
    assert refused.last_error == "insecure_credential_transport"
    await strict.aclose()


@pytest.mark.asyncio
async def test_registration_refuses_a_credential_header_over_public_http():
    svc = WebhookService(InMemoryWebhookStore(), _config())
    with pytest.raises(InsecureCredentialTransportError) as info:
        await svc.register_endpoint(
            "http://hooks.test/r", "s", headers={"Authorization": TOKEN}
        )
    assert TOKEN not in str(info.value)
    assert await svc.list_endpoints() == []
    # The same headers over https, and plain http without them, register.
    await svc.register_endpoint(
        "https://hooks.test/r", "s", headers={"Authorization": TOKEN}
    )
    await svc.register_endpoint("http://hooks.test/r", "s", headers={"X-Env": "prod"})
    assert len(await svc.list_endpoints()) == 2


# --- the SSRF guard's wording ---------------------------------------------


def _resolve_to(monkeypatch, mapping: dict[str, str]) -> None:
    def fake(host, port, *args, **kwargs):
        if host not in mapping:
            raise socket.gaierror(f"unknown host {host}")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (mapping[host], 0))]

    monkeypatch.setattr(socket, "getaddrinfo", fake)


@pytest.mark.asyncio
async def test_ssrf_block_is_recorded_as_a_fixed_code_and_logged_in_detail(
    monkeypatch,
):
    import baselith.core.webhooks.dispatcher as dispatcher_module

    _resolve_to(monkeypatch, {"rebound.example": "10.1.2.3"})
    log = MagicMock()
    monkeypatch.setattr(dispatcher_module, "logger", log)

    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover
        raise AssertionError("a blocked delivery must not connect")

    disp = _dispatcher(handler, _config(WEBHOOK_ALLOW_INTERNAL=False))
    delivery = await disp.deliver(
        _endpoint(url="https://rebound.example/hook"), WebhookEvent(type="e")
    )
    assert delivery.status == DeliveryStatus.FAILED
    assert delivery.last_error == "ssrf_blocked"
    assert "10.1.2.3" not in delivery.model_dump_json()
    logged = " ".join(str(c) for c in log.warning.call_args_list)
    assert "10.1.2.3" in logged  # the operator keeps the reason
    await disp.aclose()


@pytest.mark.asyncio
async def test_unresolvable_host_is_the_same_fixed_code(monkeypatch):
    _resolve_to(monkeypatch, {})
    disp = _dispatcher(
        lambda r: httpx.Response(200), _config(WEBHOOK_ALLOW_INTERNAL=False)
    )
    delivery = await disp.deliver(
        _endpoint(url="https://does-not-exist.example/h"), WebhookEvent(type="e")
    )
    assert delivery.last_error == "ssrf_blocked"
    await disp.aclose()


# --- what an API view shows ------------------------------------------------


def _delivery(error: str | None) -> WebhookDelivery:
    return WebhookDelivery(
        endpoint_id="whe_1",
        event_id="evt_1",
        event_type="e",
        url="https://hooks.test/r",
        status=DeliveryStatus.FAILED,
        last_error=error,
    )


@pytest.mark.parametrize(
    ("stored", "shown"),
    [
        (
            "ssrf_blocked: Host 'a.example' resolves to a blocked address (10.1.2.3)",
            "ssrf_blocked",
        ),
        ("ssrf_blocked: Could not resolve host 'a.example'", "ssrf_blocked"),
        ("ssrf_blocked", "ssrf_blocked"),
        ("insecure_credential_transport", "insecure_credential_transport"),
        ("http_503", "http_503"),
        ("ConnectTimeout: ", "ConnectTimeout"),
        ("ReadError: connection reset by peer", "ReadError: connection reset by peer"),
        (None, None),
    ],
)
def test_delivery_view_cuts_a_legacy_error_back_to_its_code(stored, shown):
    view = _delivery(stored).public_view()
    assert view["last_error"] == shown
    # Everything else is the record, unchanged.
    assert view["endpoint_id"] == "whe_1"
    assert view["status"] == DeliveryStatus.FAILED


def test_delivery_view_bounds_an_unrecognised_error():
    view = _delivery("Boom: " + "x" * 5000).public_view()
    assert len(view["last_error"]) <= 200


def test_delivery_view_does_not_touch_the_stored_record():
    record = _delivery(
        "ssrf_blocked: Host 'a' resolves to a blocked address (10.1.2.3)"
    )
    record.public_view()
    assert "10.1.2.3" in (record.last_error or "")


def test_endpoint_view_masks_header_values_and_keeps_names():
    endpoint = _endpoint(headers={"Authorization": TOKEN, "X-Env": "prod"})
    view = endpoint.redacted()
    assert view["headers"] == {"Authorization": "***", "X-Env": "***"}
    assert "secret" not in view
    assert view["has_secret"] is True
    # The stored endpoint keeps the real values: the dispatcher needs them.
    assert endpoint.headers["Authorization"] == TOKEN
