"""A delivery attempt is bounded in time and memory, and records no transport text.

An endpoint is registered by any holder of the write scope, so what it answers is
untrusted: it may stream a body without end, hold the connection open, or fail with
a message that says what the relay could reach.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator

import httpx
import pytest
from pydantic import SecretStr

from baselith.core.config.webhooks import WebhookConfig
from baselith.core.webhooks.dispatcher import WebhookDispatcher
from baselith.core.webhooks.store import InMemoryWebhookStore
from baselith.core.webhooks.types import (
    ERROR_TIMEOUT,
    DeliveryStatus,
    WebhookDelivery,
    WebhookEndpoint,
    WebhookEvent,
)

_CHUNK = b"x" * 65536


def _config(**kw: object) -> WebhookConfig:
    base: dict[str, object] = {
        "WEBHOOKS_ENABLED": True,
        "WEBHOOK_ALLOW_INTERNAL": True,
        "WEBHOOK_RETRY_BACKOFF_SECONDS": 0,
        "WEBHOOK_MAX_ATTEMPTS": 2,
    }
    base.update(kw)
    return WebhookConfig(**base)


def _dispatcher(handler: object, config: WebhookConfig) -> WebhookDispatcher:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))  # type: ignore[arg-type]
    return WebhookDispatcher(InMemoryWebhookStore(), config, http_client=client)


def _endpoint() -> WebhookEndpoint:
    return WebhookEndpoint(url="https://hooks.test/in", secret=SecretStr("whsec_t"))


def _event() -> WebhookEvent:
    return WebhookEvent(type="demo.happened", tenant_id="t1", data={"k": "v"})


class _EndlessBody(httpx.AsyncByteStream):
    """A response body that never ends, and counts what was pulled from it."""

    def __init__(self) -> None:
        self.pulled = 0

    async def __aiter__(self) -> AsyncIterator[bytes]:
        while True:
            self.pulled += 1
            yield _CHUNK
            # Yield to the loop, so a reader that never stops is cut by the
            # test's timeout instead of freezing the whole run.
            await asyncio.sleep(0)


class TestResponseBody:
    async def test_the_body_is_not_read_to_the_end(self) -> None:
        body = _EndlessBody()

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, stream=body)

        dispatcher = _dispatcher(handler, _config())
        delivery = await asyncio.wait_for(
            dispatcher.deliver(_endpoint(), _event()), timeout=5
        )

        assert delivery.status is DeliveryStatus.SUCCESS
        assert body.pulled <= 1, "the relay must not buffer what the endpoint sends"

    async def test_a_failing_status_with_an_endless_body_still_ends(self) -> None:
        body = _EndlessBody()

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(503, stream=body)

        dispatcher = _dispatcher(handler, _config())
        delivery = await asyncio.wait_for(
            dispatcher.deliver(_endpoint(), _event()), timeout=5
        )

        assert delivery.status is DeliveryStatus.FAILED
        assert delivery.last_error == "http_503"
        assert body.pulled <= 2


class TestDeadline:
    async def test_an_endpoint_that_never_answers_is_cut_per_attempt(self) -> None:
        async def handler(request: httpx.Request) -> httpx.Response:
            await asyncio.sleep(3600)
            return httpx.Response(200)

        dispatcher = _dispatcher(handler, _config(WEBHOOK_TIMEOUT_SECONDS=0.2))
        started = time.monotonic()
        delivery = await asyncio.wait_for(
            dispatcher.deliver(_endpoint(), _event()), timeout=5
        )

        assert delivery.status is DeliveryStatus.FAILED
        assert delivery.attempts == 2
        assert delivery.last_error == ERROR_TIMEOUT
        assert time.monotonic() - started < 3

    async def test_a_prompt_answer_is_not_cut(self) -> None:
        async def handler(request: httpx.Request) -> httpx.Response:
            await asyncio.sleep(0.05)
            return httpx.Response(204)

        dispatcher = _dispatcher(handler, _config(WEBHOOK_TIMEOUT_SECONDS=2))
        delivery = await dispatcher.deliver(_endpoint(), _event())

        assert delivery.status is DeliveryStatus.SUCCESS
        assert delivery.attempts == 1


class TestRecordedError:
    async def test_a_transport_failure_stores_its_class_only(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("[Errno 111] refused by 203.0.113.9:8443")

        dispatcher = _dispatcher(handler, _config())
        delivery = await dispatcher.deliver(_endpoint(), _event())

        assert delivery.status is DeliveryStatus.FAILED
        assert delivery.last_error == "ConnectError"
        assert "203.0.113.9" not in (delivery.last_error or "")
        assert "Errno" not in (delivery.last_error or "")


class TestOwnClient:
    async def test_the_relay_keeps_no_cookie_from_a_receiver(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """One client serves every tenant: a ``Set-Cookie`` must be neither kept
        (memory the receiver controls) nor sent back to the next receiver."""
        seen: list[bool] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append("cookie" in request.headers)
            return httpx.Response(
                204,
                headers=[
                    ("set-cookie", f"sid{len(seen)}=v; Path=/; Max-Age=31536000"),
                ],
            )

        real = httpx.AsyncClient

        def factory(**kwargs: object) -> httpx.AsyncClient:
            return real(transport=httpx.MockTransport(handler), **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(
            "baselith.core.webhooks.dispatcher.httpx.AsyncClient", factory
        )
        dispatcher = WebhookDispatcher(InMemoryWebhookStore(), _config())

        for _ in range(3):
            await dispatcher.deliver(_endpoint(), _event())

        assert seen == [False, False, False]
        assert len(dispatcher._get_client().cookies.jar) == 0
        await dispatcher.aclose()


class _StoreThatTimesOut(InMemoryWebhookStore):
    async def record_delivery(self, delivery: WebhookDelivery) -> WebhookDelivery:
        raise TimeoutError("the store is busy")


class TestStoreFailureIsNotAnEndpointTimeout:
    async def test_a_store_timeout_after_a_success_does_not_send_again(self) -> None:
        posts: list[int] = []

        def handler(request: httpx.Request) -> httpx.Response:
            posts.append(1)
            return httpx.Response(204)

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        dispatcher = WebhookDispatcher(
            _StoreThatTimesOut(), _config(WEBHOOK_MAX_ATTEMPTS=3), http_client=client
        )

        with pytest.raises(TimeoutError):
            await dispatcher.deliver(_endpoint(), _event())

        assert len(posts) == 1, "the receiver was sent the event once, not retried"
