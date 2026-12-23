"""
Outbound webhook delivery with signing, retries, and dead-lettering.

The dispatcher owns the HTTP delivery of a single event to a single endpoint:
it serializes the envelope, signs it (HMAC), enforces the SSRF guard, POSTs with
bounded retries (exponential backoff + jitter), and records the resulting
:class:`WebhookDelivery`. A delivery that exhausts its attempts is persisted in
the FAILED state (the dead-letter equivalent) so it can be inspected and
replayed.
"""

from __future__ import annotations

import asyncio
import random
import time
import urllib.request
from http.cookiejar import Cookie, CookieJar, CookiePolicy

import httpx

from baselith.core.config.webhooks import WebhookConfig, get_webhook_config
from baselith.core.observability.logging import get_logger
from baselith.core.security.cleartext import (
    InsecureCredentialTransportError,
    assert_credentials_may_travel,
)
from baselith.core.security.ssrf import SsrfError, SsrfPolicy, resolve_pinned_target
from baselith.core.utils import jsoncodec
from baselith.core.utils.logsafe import sanitize_log_value
from baselith.core.webhooks.signing import (
    RESERVED_DELIVERY_HEADERS,
    SIGNATURE_HEADER,
    build_signature_header,
    build_standard_headers,
)
from baselith.core.webhooks.store import WebhookStore
from baselith.core.webhooks.types import (
    ERROR_INSECURE_CREDENTIAL,
    ERROR_SSRF_BLOCKED,
    ERROR_TIMEOUT,
    DeliveryStatus,
    WebhookDelivery,
    WebhookEndpoint,
    WebhookEvent,
)

logger = get_logger(__name__)


class _NoCookies(CookiePolicy):
    """A cookie policy that stores nothing and returns nothing."""

    netscape = True
    rfc2965 = False
    hide_cookie2 = False

    def set_ok(self, cookie: Cookie, request: urllib.request.Request) -> bool:
        return False

    def return_ok(self, cookie: Cookie, request: urllib.request.Request) -> bool:
        return False

    def domain_return_ok(self, domain: str, request: urllib.request.Request) -> bool:
        return False

    def path_return_ok(self, path: str, request: urllib.request.Request) -> bool:
        return False


#: Retry jitter only needs to desynchronise clients; SystemRandom keeps
#: the security scanners quiet without a suppression.
_JITTER = random.SystemRandom()

#: Delivery records written at the same time (see ``WebhookDispatcher._record``).
_RECORD_SLOTS = 4


class WebhookDispatcher:
    """Delivers signed events to endpoints with retry and dead-lettering."""

    def __init__(
        self,
        store: WebhookStore,
        config: WebhookConfig | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._store = store
        self._config = config or get_webhook_config()
        self._client = http_client
        self._owns_client = http_client is None
        self._recording = asyncio.Semaphore(_RECORD_SLOTS)

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            # follow_redirects=False: a 3xx must not let httpx re-resolve and
            # follow a redirect to an unvetted (internal) host, bypassing the
            # pinned connection. Redirects surface as non-2xx and fail closed.
            # Bounded fan-out, no keep-alive: every delivery targets a pinned
            # IP with Host/SNI set per request, and httpx pools connections by
            # (scheme, host, port) alone — so a kept-alive TLS session validated
            # for one hostname could be reused for a different hostname that
            # resolves to the same address (shared CDN edge). One handshake per
            # delivery is the price of never mixing them up.
            # No cookie jar either: this one client serves every tenant, so a
            # receiver's ``Set-Cookie`` would be kept for good (memory it
            # controls) and sent back to whichever receiver shares the pinned IP.
            self._client = httpx.AsyncClient(
                timeout=self._config.timeout_seconds,
                follow_redirects=False,
                # The bare jar: httpx copies a ``Cookies`` into a default one.
                cookies=CookieJar(policy=_NoCookies()),
                limits=httpx.Limits(
                    max_connections=self._config.max_connections,
                    max_keepalive_connections=0,
                ),
            )
        return self._client

    async def aclose(self) -> None:
        """Close the pooled HTTP client if this dispatcher created it."""
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None

    async def deliver(
        self, endpoint: WebhookEndpoint, event: WebhookEvent
    ) -> WebhookDelivery:
        """Deliver ``event`` to ``endpoint``, retrying on failure.

        Always returns a recorded :class:`WebhookDelivery` (SUCCESS or FAILED);
        it does not raise on delivery failure — the outcome is on the record.
        """
        body = jsoncodec.dumps(event.envelope())
        delivery = WebhookDelivery(
            endpoint_id=endpoint.id,
            event_id=event.id,
            event_type=event.type,
            tenant_id=event.tenant_id,
            url=endpoint.url,
            payload=event.envelope(),
        )

        # A credential in the endpoint's static headers is never sent over
        # plain http to a host that may be public. Offline and before any DNS:
        # a record stored before registration enforced this ends here, with a
        # fixed code and nothing on the wire.
        try:
            assert_credentials_may_travel(
                endpoint.url,
                self._static_headers(endpoint),
                internal_allowed=self._config.allow_internal,
            )
        except InsecureCredentialTransportError as e:
            logger.warning(
                "webhook_delivery_refused_cleartext_credentials",
                extra={
                    "endpoint_id": endpoint.id,
                    "tenant_id": endpoint.tenant_id,
                    "reason": sanitize_log_value(str(e)),
                },
            )
            return await self._finalize_failure(
                delivery, error=ERROR_INSECURE_CREDENTIAL
            )

        # SSRF is checked once up front and the connection is PINNED to the
        # verified IP: the address we validate here is the exact address we
        # connect to on every attempt, so a DNS rebind between validation and
        # delivery cannot redirect the POST to an internal host. A blocked URL
        # fails closed without any network call.
        try:
            pinned_url, pin_host = await asyncio.to_thread(
                resolve_pinned_target,
                endpoint.url,
                SsrfPolicy(allow_internal=self._config.allow_internal),
            )
        except SsrfError as e:
            # The guard says what the host resolved to; that is an oracle for
            # the internal network, so the record keeps a fixed code and the
            # reason stays here, in the operator log.
            logger.warning(
                "webhook_delivery_blocked_ssrf",
                extra={
                    "endpoint_id": endpoint.id,
                    "tenant_id": endpoint.tenant_id,
                    "reason": sanitize_log_value(str(e)),
                },
            )
            return await self._finalize_failure(delivery, error=ERROR_SSRF_BLOCKED)

        last_error: str | None = None
        for attempt in range(1, self._config.max_attempts + 1):
            delivery.attempts = attempt
            status_code, failure = await self._attempt(
                endpoint, body, pinned_url, pin_host, attempt, event.id
            )
            if status_code is None:
                last_error = failure
            else:
                delivery.last_status_code = status_code
                if 200 <= status_code < 300:
                    delivery.status = DeliveryStatus.SUCCESS
                    delivery.completed_at = time.time()
                    return await self._record(delivery)
                last_error = f"http_{status_code}"
                # Deterministic client errors (bad signature config, revoked
                # endpoint, 404) fail identically on every attempt — retrying
                # burns the whole backoff budget against an endpoint that can
                # never accept the delivery. Only 408/429 are transient 4xx.
                if 400 <= status_code < 500 and status_code not in (408, 429):
                    break

            if attempt < self._config.max_attempts:
                await asyncio.sleep(self._backoff(attempt))

        return await self._finalize_failure(delivery, error=last_error or "unknown")

    async def _attempt(
        self,
        endpoint: WebhookEndpoint,
        body: bytes,
        pinned_url: str,
        pin_host: str,
        attempt: int,
        event_id: str,
    ) -> tuple[int | None, str | None]:
        """One POST: ``(status, None)``, or ``(None, error code)`` when it failed.

        Only the network call is inside the ``try``: a ``TimeoutError`` raised
        by the store while recording a delivery is the store's, not the
        endpoint's, and must not turn a delivered event into a retry.
        """
        try:
            return (
                await self._post(endpoint, body, pinned_url, pin_host, event_id),
                None,
            )
        except TimeoutError:
            logger.info(
                "webhook_delivery_attempt_timed_out",
                extra={
                    "endpoint_id": endpoint.id,
                    "tenant_id": endpoint.tenant_id,
                    "attempt": attempt,
                },
            )
            return None, ERROR_TIMEOUT
        except httpx.HTTPError as e:
            # The record keeps the class; the message names the address that
            # was tried and why it failed, which is for the operator log.
            logger.info(
                "webhook_delivery_attempt_failed",
                extra={
                    "endpoint_id": endpoint.id,
                    "tenant_id": endpoint.tenant_id,
                    "attempt": attempt,
                    "error": type(e).__name__,
                    "reason": sanitize_log_value(str(e)),
                },
            )
            return None, type(e).__name__

    @staticmethod
    def _static_headers(endpoint: WebhookEndpoint) -> dict[str, str]:
        """The endpoint's own headers, minus every name the dispatcher owns."""
        return {
            k: v
            for k, v in endpoint.headers.items()
            if k.lower() not in RESERVED_DELIVERY_HEADERS
        }

    def _standard_headers(
        self,
        endpoint: WebhookEndpoint,
        secret: str,
        event_id: str,
        body: bytes,
        timestamp: int,
    ) -> dict[str, str]:
        """The Standard Webhooks headers, or ``{}`` when off or on any failure.

        They are additive: should building them ever fail, the delivery still
        goes out with ``X-Baselith-Signature`` and the operator log says so
        (the class name only; the secret is never logged).
        """
        if not self._config.standard_headers:
            return {}
        try:
            return build_standard_headers(secret, event_id, body, timestamp=timestamp)
        except Exception as e:
            logger.warning(
                "webhook_standard_headers_failed",
                extra={
                    "endpoint_id": endpoint.id,
                    "tenant_id": endpoint.tenant_id,
                    "error": type(e).__name__,
                },
            )
            return {}

    async def _post(
        self,
        endpoint: WebhookEndpoint,
        body: bytes,
        pinned_url: str,
        pin_host: str,
        event_id: str,
    ) -> int:
        """Send one signed POST to the pinned IP and return the HTTP status.

        Raises:
            TimeoutError: The attempt ran past ``timeout_seconds`` in total.
            httpx.HTTPError: The transport failed.

        The request targets ``pinned_url`` (host replaced by the validated IP)
        while ``Host`` and the TLS SNI are set to the original hostname, so the
        connection lands on the exact address vetted by the SSRF guard.
        """
        # Endpoint-supplied headers go first and are filtered case-insensitively
        # against the reserved set, so a stored record can neither override the
        # signature/Host/framing nor smuggle a second, differently-cased copy.
        # One timestamp per attempt feeds both signature schemes.
        timestamp = int(time.time())
        secret = endpoint.secret.get_secret_value()
        headers = {
            **self._static_headers(endpoint),
            "Content-Type": "application/json",
            "User-Agent": "baselith-webhooks/1.0",
            SIGNATURE_HEADER: build_signature_header(secret, body, timestamp=timestamp),
            **self._standard_headers(endpoint, secret, event_id, body, timestamp),
            "Host": pin_host,
        }
        # The status line is all a delivery needs, so the body is never read:
        # leaving the ``stream`` block closes the connection with whatever the
        # endpoint was still sending. ``post`` would buffer it all, and httpx's
        # timeouts are per read, so an endpoint dripping bytes would also pin
        # the relay. One deadline covers connect, TLS, request and headers.
        async with asyncio.timeout(self._config.timeout_seconds):
            async with self._get_client().stream(
                "POST",
                pinned_url,
                content=body,
                headers=headers,
                extensions={"sni_hostname": pin_host},
            ) as resp:
                status_code: int = resp.status_code
        return status_code

    def _backoff(self, attempt: int) -> float:
        base: float = self._config.retry_backoff_seconds
        return min(base * (2.0 ** (attempt - 1)), 60.0) + _JITTER.uniform(0, base)

    async def _finalize_failure(
        self, delivery: WebhookDelivery, *, error: str
    ) -> WebhookDelivery:
        delivery.status = DeliveryStatus.FAILED
        delivery.last_error = error
        delivery.completed_at = time.time()
        logger.warning(
            "webhook_delivery_failed",
            extra={
                "endpoint_id": delivery.endpoint_id,
                "event_type": delivery.event_type,
                "attempts": delivery.attempts,
                "error": error,
            },
        )
        return await self._record(delivery)

    async def _record(self, delivery: WebhookDelivery) -> WebhookDelivery:
        """Write the delivery record, a few at a time.

        The HTTP fan-out is bounded by ``max_connections``; the records it
        produces were not. A relay batch whose receivers all answer quickly
        finishes at once, and one database connection per record then filled the
        pool's waiting queue: the records were refused after the POST had gone
        out, and the API requests sharing the pool were refused with them.
        """
        async with self._recording:
            return await self._store.record_delivery(delivery)
