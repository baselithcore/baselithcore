"""What a delivery carries when ``WEBHOOK_STANDARD_HEADERS`` is on.

The dispatcher adds ``webhook-id``, ``webhook-timestamp`` and
``webhook-signature`` next to ``X-Baselith-Signature``. Pinned here: nothing
extra goes out while the setting is off; with it on the signature verifies
against a spec-derived reference, the id is the event id on every attempt, the
timestamp is fresh per attempt and equals the legacy ``t=``; the three names
belong to the dispatcher whatever the setting; a replay re-sends the original
envelope; and a failure while building the headers cannot cost a delivery.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
from itertools import count
from types import SimpleNamespace

import httpx
import pytest
from pydantic import SecretStr

from baselith.core.config.webhooks import WebhookConfig
from baselith.core.webhooks import signing
from baselith.core.webhooks.dispatcher import WebhookDispatcher
from baselith.core.webhooks.service import WebhookService
from baselith.core.webhooks.signing import (
    RESERVED_DELIVERY_HEADERS,
    SIGNATURE_HEADER,
    generate_signing_secret,
    parse_signature_header,
    reserved_header_names,
    verify_signature,
    verify_standard_webhook,
)
from baselith.core.webhooks.store import InMemoryWebhookStore
from baselith.core.webhooks.types import DeliveryStatus, WebhookEndpoint, WebhookEvent

HOOK_URL = "https://hooks.test/receiver"
WEBHOOK_NAMES = ("webhook-id", "webhook-timestamp", "webhook-signature")


def _spec_signature(secret: str, msg_id: str, timestamp: str, body: bytes) -> str:
    """The spec's v1 signature, written without the module under test."""
    key = base64.b64decode(secret.removeprefix("whsec_") + "==")
    signed = f"{msg_id}.{timestamp}.".encode() + body
    mac = hmac.new(key, signed, hashlib.sha256).digest()
    return "v1," + base64.b64encode(mac).decode()


def _config(**kw) -> WebhookConfig:
    base = dict(
        WEBHOOKS_ENABLED=True,
        WEBHOOK_ALLOW_INTERNAL=True,  # skip DNS in tests
        WEBHOOK_RETRY_BACKOFF_SECONDS=0,
        WEBHOOK_MAX_ATTEMPTS=3,
    )
    base.update(kw)
    return WebhookConfig(**base)


def _endpoint(secret: str | None = None, **kw) -> WebhookEndpoint:
    kw.setdefault("secret", SecretStr(secret or generate_signing_secret()))
    return WebhookEndpoint(url=HOOK_URL, **kw)


def _dispatcher(handler, config: WebhookConfig) -> WebhookDispatcher:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return WebhookDispatcher(InMemoryWebhookStore(), config, http_client=client)


class _Recorder:
    """A mock transport handler that remembers every request and fails ``fail`` times."""

    def __init__(self, fail: int = 0) -> None:
        self.requests: list[httpx.Request] = []
        self.fail = fail

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(500 if len(self.requests) <= self.fail else 200)


class TestSetting:
    def test_it_is_off_by_default(self) -> None:
        assert WebhookConfig().standard_headers is False

    def test_the_environment_variable_turns_it_on(self, monkeypatch) -> None:
        monkeypatch.setenv("WEBHOOK_STANDARD_HEADERS", "true")
        assert WebhookConfig().standard_headers is True


class TestDelivery:
    async def test_off_sends_only_the_legacy_header(self) -> None:
        rec = _Recorder()
        disp = _dispatcher(rec, _config())
        out = await disp.deliver(_endpoint(), WebhookEvent(type="chat.done"))
        assert out.status is DeliveryStatus.SUCCESS
        headers = rec.requests[0].headers
        assert SIGNATURE_HEADER in headers
        assert not [n for n in WEBHOOK_NAMES if n in headers]

    async def test_on_adds_headers_that_verify_against_the_spec(self) -> None:
        rec = _Recorder()
        secret = generate_signing_secret()
        disp = _dispatcher(rec, _config(WEBHOOK_STANDARD_HEADERS=True))
        event = WebhookEvent(type="chat.done", data={"n": 1, "t": "héllo"})
        out = await disp.deliver(_endpoint(secret), event)
        assert out.status is DeliveryStatus.SUCCESS

        request = rec.requests[0]
        assert request.headers["webhook-id"] == event.id
        got = request.headers["webhook-signature"]
        want = _spec_signature(
            secret, event.id, request.headers["webhook-timestamp"], request.content
        )
        assert got == want
        assert verify_standard_webhook(
            secret, dict(request.headers), request.content, tolerance_seconds=300
        )
        # The signed bytes are the delivered envelope.
        assert json.loads(request.content)["id"] == event.id

    async def test_the_legacy_header_is_unchanged_and_shares_the_timestamp(
        self,
    ) -> None:
        rec = _Recorder()
        secret = generate_signing_secret()
        disp = _dispatcher(rec, _config(WEBHOOK_STANDARD_HEADERS=True))
        await disp.deliver(_endpoint(secret), WebhookEvent(type="e"))
        request = rec.requests[0]
        legacy = request.headers[SIGNATURE_HEADER]
        assert verify_signature(secret, request.content, legacy, tolerance_seconds=300)
        ts, _ = parse_signature_header(legacy)
        assert str(ts) == request.headers["webhook-timestamp"]

    async def test_a_legacy_format_secret_signs_and_verifies(self) -> None:
        rec = _Recorder()
        secret = "whsec_" + "Ab-_9" * 9 + "x"  # gitleaks:allow (fake fixture)
        assert signing.signing_key(secret) == secret.encode()
        disp = _dispatcher(rec, _config(WEBHOOK_STANDARD_HEADERS=True))
        await disp.deliver(_endpoint(secret), WebhookEvent(type="e"))
        request = rec.requests[0]
        wrapped = signing.standard_webhooks_secret(secret)
        msg_id = request.headers["webhook-id"]
        stamp = request.headers["webhook-timestamp"]
        assert request.headers["webhook-signature"] == _spec_signature(
            wrapped, msg_id, stamp, request.content
        )
        assert verify_signature(
            secret,
            request.content,
            request.headers[SIGNATURE_HEADER],
            tolerance_seconds=300,
        )

    async def test_the_id_is_stable_and_the_timestamp_fresh_across_attempts(
        self, monkeypatch
    ) -> None:
        ticks = count(1_700_000_000, 7)
        monkeypatch.setattr(
            "baselith.core.webhooks.dispatcher.time",
            SimpleNamespace(time=lambda: float(next(ticks))),
        )
        rec = _Recorder(fail=2)
        disp = _dispatcher(rec, _config(WEBHOOK_STANDARD_HEADERS=True))
        out = await disp.deliver(_endpoint(), WebhookEvent(type="e"))
        assert out.attempts == 3
        ids = {r.headers["webhook-id"] for r in rec.requests}
        stamps = [r.headers["webhook-timestamp"] for r in rec.requests]
        assert len(ids) == 1
        assert len(set(stamps)) == 3
        for r in rec.requests:
            ts, _ = parse_signature_header(r.headers[SIGNATURE_HEADER])
            assert str(ts) == r.headers["webhook-timestamp"]

    @pytest.mark.parametrize("flag", [False, True])
    async def test_a_stored_endpoint_cannot_forge_the_reserved_names(
        self, flag: bool
    ) -> None:
        rec = _Recorder()
        disp = _dispatcher(rec, _config(WEBHOOK_STANDARD_HEADERS=flag))
        secret = generate_signing_secret()
        # Stored before the names were reserved: bypass registration.
        endpoint = _endpoint(
            secret,
            headers={
                "Webhook-Id": "forged",
                "WEBHOOK-TIMESTAMP": "1",
                "webhook-signature": "v1,forged",
                "X-Custom": "kept",
            },
        )
        event = WebhookEvent(type="e")
        await disp.deliver(endpoint, event)
        request = rec.requests[0]
        assert request.headers["x-custom"] == "kept"
        if flag:
            assert request.headers.get_list("webhook-id") == [event.id]
            assert request.headers["webhook-timestamp"] != "1"
            assert verify_standard_webhook(
                secret, dict(request.headers), request.content, tolerance_seconds=300
            )
        else:
            assert not [n for n in WEBHOOK_NAMES if n in request.headers]

    async def test_a_failure_building_the_headers_does_not_cost_the_delivery(
        self, monkeypatch, caplog
    ) -> None:
        secret = generate_signing_secret()

        def boom(*_a, **_k):
            raise RuntimeError(f"cannot sign with {secret}")

        monkeypatch.setattr(
            "baselith.core.webhooks.dispatcher.build_standard_headers", boom
        )
        rec = _Recorder()
        disp = _dispatcher(rec, _config(WEBHOOK_STANDARD_HEADERS=True))
        with caplog.at_level(logging.DEBUG):
            out = await disp.deliver(_endpoint(secret), WebhookEvent(type="e"))
        assert out.status is DeliveryStatus.SUCCESS
        headers = rec.requests[0].headers
        assert SIGNATURE_HEADER in headers
        assert not [n for n in WEBHOOK_NAMES if n in headers]
        assert "webhook_standard_headers_failed" in caplog.text
        assert secret not in caplog.text


class TestReservedNames:
    def test_the_three_names_are_reserved_whatever_the_case(self) -> None:
        assert set(WEBHOOK_NAMES) <= RESERVED_DELIVERY_HEADERS
        found = reserved_header_names(
            {"Webhook-ID": "1", "webhook-Timestamp": "2", "WEBHOOK-SIGNATURE": "3"}
        )
        assert len(found) == 3

    async def test_registration_refuses_them(self) -> None:
        service = WebhookService(
            InMemoryWebhookStore(), _config(), _dispatcher(_Recorder(), _config())
        )
        for name in WEBHOOK_NAMES:
            with pytest.raises(ValueError, match="reserved"):
                await service.register_endpoint(
                    HOOK_URL, generate_signing_secret(), headers={name: "x"}
                )


class TestReplay:
    async def _failed_then_replayed(self, config: WebhookConfig):
        rec = _Recorder(fail=1)
        store = InMemoryWebhookStore()
        client = httpx.AsyncClient(transport=httpx.MockTransport(rec))
        disp = WebhookDispatcher(store, config, http_client=client)
        service = WebhookService(store, config, disp)
        secret = generate_signing_secret()
        await service.register_endpoint(HOOK_URL, secret)
        first = (await service.emit("chat.done", {"k": "v"}))[0]
        assert first.status is DeliveryStatus.FAILED
        replayed = await service.replay_delivery(first.id)
        assert replayed is not None
        assert replayed.status is DeliveryStatus.SUCCESS
        return rec, secret

    async def test_a_replay_re_sends_the_original_envelope(self) -> None:
        rec, _ = await self._failed_then_replayed(_config(WEBHOOK_MAX_ATTEMPTS=1))
        original, replay = (json.loads(r.content) for r in rec.requests)
        assert replay == original
        assert replay["created_at"] == original["created_at"]

    async def test_a_replay_keeps_the_webhook_id(self) -> None:
        rec, secret = await self._failed_then_replayed(
            _config(WEBHOOK_MAX_ATTEMPTS=1, WEBHOOK_STANDARD_HEADERS=True)
        )
        first, replay = rec.requests
        assert first.headers["webhook-id"] == replay.headers["webhook-id"]
        assert verify_standard_webhook(
            secret, dict(replay.headers), replay.content, tolerance_seconds=300
        )

    @pytest.mark.parametrize("stored", [None, "yesterday", True, [1]])
    async def test_a_record_without_a_usable_timestamp_still_replays(
        self, stored
    ) -> None:
        rec = _Recorder()
        store = InMemoryWebhookStore()
        config = _config()
        client = httpx.AsyncClient(transport=httpx.MockTransport(rec))
        service = WebhookService(
            store, config, WebhookDispatcher(store, config, http_client=client)
        )
        endpoint = await service.register_endpoint(HOOK_URL, generate_signing_secret())
        envelope = WebhookEvent(type="e", data={"a": 1}).envelope()
        if stored is None:
            del envelope["created_at"]
        else:
            envelope["created_at"] = stored
        from baselith.core.webhooks.types import WebhookDelivery

        delivery = WebhookDelivery(
            endpoint_id=endpoint.id,
            event_id=envelope["id"],
            event_type="e",
            url=HOOK_URL,
            status=DeliveryStatus.FAILED,
            payload=envelope,
        )
        await store.record_delivery(delivery)
        replayed = await service.replay_delivery(delivery.id)
        assert replayed is not None and replayed.status is DeliveryStatus.SUCCESS
        sent = json.loads(rec.requests[0].content)
        assert sent["id"] == envelope["id"]
        assert isinstance(sent["created_at"], float)
