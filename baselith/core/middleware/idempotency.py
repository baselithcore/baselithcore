"""Idempotency-Key middleware (pure ASGI).

Lets clients safely retry mutating requests (``POST``/``PUT``/``PATCH``/
``DELETE``) without duplicating side effects: a request carrying an
``Idempotency-Key`` header has its response captured and stored; a later request
with the same key replays that stored response instead of re-executing.

Design notes:

- **Pure ASGI** (no ``BaseHTTPMiddleware``) so it never wraps the request in an
  extra anyio task and stays streaming-safe.
- **Tee, not buffer**: EVERY response is forwarded frame by frame as the app
  produces it — the start frame and all non-final body chunks go out
  immediately, so time-to-first-byte never waits for the full body to be
  generated. A cacheable response is additionally accumulated on the side and
  only its FINAL chunk waits for the one Redis store round-trip (persisting
  before that last emit guarantees a client that saw the complete response a
  replay on retry). ``text/event-stream`` responses and bodies above the cap
  are never accumulated/cached at all — SSE endpoints are unaffected.
- **Fail-open**: if Redis is unavailable or anything goes wrong on the storage
  path, the request proceeds normally (idempotency is best-effort, never a
  hard dependency that can take the API down).
- **Credential-scoped, verified, and inert without a credential**: the
  storage key binds the stored response to the caller's raw
  ``Authorization``/``X-API-Key`` header, and nothing is replayed or stored
  unless that credential actually verifies (the per-request auth memo the
  tenant layer already filled, so no extra verification). An invalid or
  unsupported credential used to get its own bucket — any junk header value
  could fill Redis. A caller presenting no credential gets no idempotency at
  all unless ``BASELITH_IDEMPOTENCY_ALLOW_ANONYMOUS`` is set — see
  :meth:`IdempotencyMiddleware._identity_scope`.
- **Only routed, non-transient responses are cached**: nothing is stored
  unless the request matched a route, and ``404``/``405``, ``5xx`` plus the
  retryable ``4xx`` statuses (``401``/``403``/``408``/``425``/``429``) are
  never stored — so neither a scan of made-up paths nor a request throttled
  by an inner guard is frozen under a key. Deterministic client errors of a
  real route (``400``/``409``/``422``) are still cached.
- **Payload-bound**: the SHA-256 of the request body (hashed while the app
  streams it in, never buffered twice) and of the request target (path + query
  string) are stored with the response; a retry reusing the key with a
  *different* body or query gets ``422`` instead of the first request's
  response (``draft-ietf-httpapi-idempotency-key-header``).
- **Lock kept alive**: the in-flight lock (TTL capped at 300 s) is refreshed
  while the handler runs, so a long handler cannot lose it to a duplicate.
- **Encoding-safe replay**: compression runs inside this layer, so a stored
  body may be gzip; it is decompressed for a retry that does not accept gzip.

Follows the IETF ``Idempotency-Key`` header draft / the Stripe model. The
atomic replay-or-lock script and the ``exp`` reader live in
:mod:`baselith.core.middleware._idempotency_store`; body fingerprinting and entry
encode/decode in :mod:`baselith.core.middleware._idempotency_replay`.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import time
from typing import Any

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from baselith.core.cache.redis_cache import create_redis_client
from baselith.core.config.cache import get_redis_cache_config
from baselith.core.context import get_current_tenant_id
from baselith.core.middleware._idempotency_replay import (
    BodyFingerprint,
    credential_verified,
    decode_entry,
    encode_entry,
    idempotency_problem,
    replay_entry,
    request_target_digest,
)
from baselith.core.middleware._idempotency_store import (
    MAX_LOCK_TTL,
    REPLAY_OR_LOCK_LUA,
    jwt_exp,
    keep_lock_alive,
    replay_or_lock,
)
from baselith.core.observability.logging import get_logger

logger = get_logger(__name__)

_KEY_TOO_LONG = "Idempotency-Key exceeds maximum length."
_IN_FLIGHT = "A request with this Idempotency-Key is already in progress."

# Historical name, still imported by callers and tests.
_jwt_exp = jwt_exp

_MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_MAX_KEY_LENGTH = 255

# Retryable statuses whose outcome can legitimately differ on a client retry, so
# they must never be frozen under an Idempotency-Key: 401 Unauthorized,
# 403 Forbidden (e.g. CSRF), 408 Request Timeout, 425 Too Early, 429 Too Many
# Requests. Any 5xx is treated the same way (handled separately by range).
# 404/405 join them for a different reason: they mean no route did any work,
# and caching them let any caller mint Redis entries for made-up paths.
_NON_CACHEABLE_4XX = frozenset({401, 403, 404, 405, 408, 425, 429})


def _flag(name: str, default: bool) -> bool:
    # Lazy: ``baselith.core.utils`` sits on a less stable tier than this package.
    from baselith.core.utils.env_flags import env_bool

    return env_bool(name, default)


class IdempotencyMiddleware:
    """Replay stored responses for repeated ``Idempotency-Key`` requests."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        ttl_seconds: int | None = None,
        max_body_bytes: int | None = None,
    ) -> None:
        self.app = app
        self.enabled = _flag("BASELITH_IDEMPOTENCY_ENABLED", True)
        # Off by default: see _identity_scope for why an anonymous caller gets
        # no replay unless an operator explicitly opts in.
        self.allow_anonymous = _flag("BASELITH_IDEMPOTENCY_ALLOW_ANONYMOUS", False)
        self.ttl_seconds = ttl_seconds or int(
            os.getenv("BASELITH_IDEMPOTENCY_TTL_SECONDS", "86400")
        )
        self.max_body_bytes = max_body_bytes or int(
            os.getenv("BASELITH_IDEMPOTENCY_MAX_BODY_BYTES", str(1024 * 1024))
        )
        cache_config = get_redis_cache_config()
        self._prefix = cache_config.cache_prefix + ":idem:"
        self._lock_ttl = max(1, min(self.ttl_seconds, MAX_LOCK_TTL))
        self._token_lifetime: int | None = None
        self._redis: Any = None
        self._replay_or_lock_script: Any = None
        if self.enabled:
            try:
                self._redis = create_redis_client(cache_config.url)
                # A client without register_script (a minimal stand-in) keeps
                # the sequential GET + SET NX path in _replay_or_lock.
                if hasattr(self._redis, "register_script"):
                    self._replay_or_lock_script = self._redis.register_script(
                        REPLAY_OR_LOCK_LUA
                    )
            except Exception as e:  # pragma: no cover - defensive
                logger.warning(
                    "Idempotency Redis unavailable (%s); middleware disabled",
                    type(e).__name__,
                )
                self._redis = None

    def _header(self, scope: Scope, name: bytes) -> str | None:
        for key, value in scope.get("headers", []):
            if key == name:
                return str(value.decode("latin-1"))
        return None

    def _identity_scope(self, scope: Scope) -> str | None:
        """Bucket a request belongs to for replay, or ``None`` to skip replay.

        Replay runs *before* route auth executes, so the stored response must be
        bound to the caller's credential material: without this, a caller who
        guesses (or observes) another client's ``Idempotency-Key`` on the same
        path would be served that client's cached response. The raw
        ``Authorization``/``X-API-Key`` header is the only identity available at
        this layer; hashing it scopes replay per credential. A rotated token
        merely misses the cache, which is safe.
        """
        credential = self._header(scope, b"authorization") or self._header(
            scope, b"x-api-key"
        )
        if credential:
            return hashlib.sha256(credential.encode("utf-8")).hexdigest()[:32]

        # No credential. Every such caller used to land in one shared "anon"
        # bucket, which is precisely the cross-caller leak above with nothing
        # left to stop it — the key is the only secret, and an Idempotency-Key
        # is not a secret (clients log it, put it in retry metadata, and derive
        # it from request content). The safe default is therefore to serve no
        # replay at all to credential-less callers: idempotency degrades to a
        # no-op and the request executes normally. That costs nothing in the
        # real use case, which is an authenticated client retrying its own
        # request — it can always present the same credential.
        if not self.allow_anonymous:
            return None

        # Opt-in (BASELITH_IDEMPOTENCY_ALLOW_ANONYMOUS=true) for deployments
        # that intentionally run unauthenticated (AUTH_REQUIRED=false, a trusted
        # private network) and still want retry protection. The bucket is the
        # transport peer address — deliberately scope["client"], never
        # X-Forwarded-For, which the caller controls and could set to any value
        # to re-enter someone else's bucket. This is a WEAK discriminator:
        # callers sharing a NAT or sitting behind a reverse proxy share one
        # address and therefore one bucket. Hence: opt-in, never the default.
        client = scope.get("client")
        host = client[0] if client else None
        if not host:
            return None
        return "anonip-" + hashlib.sha256(str(host).encode("utf-8")).hexdigest()[:26]

    def _replay_ttl(self, scope: Scope) -> int:
        """How long the captured response may be replayed for this caller.

        Replay is served *before* route auth, keyed on the raw credential, so
        a stored response must not outlive the credential that earned it: a
        bearer token that expires or is revoked would otherwise keep replaying
        for the full ``BASELITH_IDEMPOTENCY_TTL_SECONDS`` (24h by default,
        against a 1h access token). Bearer replays are therefore capped by the
        token's own ``exp`` when it is a readable JWT, and by the configured
        access-token lifetime otherwise. API keys do not expire (revocation is
        a denylist the route enforces), so they keep the configured TTL.
        """
        auth = self._header(scope, b"authorization")
        if not auth or not auth.lower().startswith("bearer "):
            return self.ttl_seconds
        ttl = min(self.ttl_seconds, self._access_token_lifetime())
        exp = _jwt_exp(auth[7:].strip())
        if exp is not None:
            ttl = min(ttl, int(exp - time.time()))
        return max(1, ttl)

    def _access_token_lifetime(self) -> int:
        if self._token_lifetime is None:
            try:
                from baselith.core.config import get_security_config

                self._token_lifetime = int(get_security_config().access_token_lifetime)
            except Exception:  # pragma: no cover - config unavailable
                logger.debug("No security config; 3600s token lifetime", exc_info=True)
                self._token_lifetime = 3600
        return self._token_lifetime

    def _storage_key(self, scope: Scope, idem_key: str) -> str | None:
        # Best-effort tenant scoping. At the middleware layer the authenticated
        # tenant is usually not resolved yet (auth runs in the route
        # dependency), so this is defense-in-depth on top of the opaque,
        # client-unique key — never a correctness dependency. Fail safe under
        # strict tenant isolation rather than 500 the request.
        try:
            tenant = get_current_tenant_id() or "default"
        except Exception:
            logger.debug("Tenant unresolved for idempotency key scope", exc_info=True)
            tenant = "default"
        identity = self._identity_scope(scope)
        if identity is None:
            # No bucket this caller may safely own — no storage key, no replay.
            return None
        key_hash = hashlib.sha256(idem_key.encode("utf-8")).hexdigest()
        # The path is hashed, not embedded: a raw path let the caller choose
        # arbitrary (and arbitrarily long) Redis key material.
        path_hash = hashlib.sha256(str(scope["path"]).encode("utf-8")).hexdigest()[:32]
        return (
            f"{self._prefix}{tenant}:{identity}:"
            f"{scope['method']}:{path_hash}:{key_hash}"
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            not self.enabled
            or self._redis is None
            or scope["type"] != "http"
            or scope["method"] not in _MUTATING_METHODS
        ):
            await self.app(scope, receive, send)
            return

        idem_key = self._header(scope, b"idempotency-key")
        if not idem_key:
            await self.app(scope, receive, send)
            return
        if len(idem_key) > _MAX_KEY_LENGTH:
            await idempotency_problem(
                scope, receive, send, 400, "idempotency_key_invalid", _KEY_TOO_LONG
            )
            return

        has_credential = self._header(scope, b"authorization") or self._header(
            scope, b"x-api-key"
        )
        if has_credential and not await credential_verified(scope):
            # Unverifiable credential: no bucket, no replay, no storage. The
            # route's own auth dependency produces the 401.
            await self.app(scope, receive, send)
            return

        storage_key = self._storage_key(scope, idem_key)
        if storage_key is None:
            # Credential-less caller (and anonymous idempotency not enabled):
            # execute normally, store nothing, replay nothing. Failing OPEN
            # here rather than 400-ing keeps the header harmless for public
            # endpoints — the client just doesn't get replay protection.
            await self.app(scope, receive, send)
            return
        lock_key = storage_key + ":lock"

        # 1) Replay a stored result, or claim the in-flight lock — one atomic
        #    round trip. Fail-open on a storage error: the request simply runs.
        try:
            stored, acquired = await replay_or_lock(
                self._redis,
                self._replay_or_lock_script,
                storage_key,
                lock_key,
                self._lock_ttl,
            )
        except Exception:
            await self.app(scope, receive, send)
            return

        if stored is not None:
            await self._replay(scope, receive, send, stored)
            return

        # 2) Lock held by a duplicate still in flight.
        if not acquired:
            await idempotency_problem(
                scope, receive, send, 409, "idempotency_key_in_flight", _IN_FLIGHT
            )
            return

        # 3) Run the app, capturing the response unless it streams / is too big.
        await self._run_and_capture(
            scope, receive, send, storage_key, lock_key, ttl=self._replay_ttl(scope)
        )

    async def _replay(
        self, scope: Scope, receive: Receive, send: Send, stored: Any
    ) -> None:
        """Answer a retry from its stored entry — or refuse a changed payload."""
        entry = decode_entry(stored)
        if entry is None:
            # Undecodable entry: execute normally rather than 409 on a lock
            # that was never taken (the script returns before the SET).
            await self.app(scope, receive, send)
            return
        accept_encoding = self._header(scope, b"accept-encoding") or ""
        await replay_entry(entry, accept_encoding, scope, receive, send)

    async def _run_and_capture(
        self,
        scope: Scope,
        receive: Receive,
        send: Send,
        storage_key: str,
        lock_key: str,
        *,
        ttl: int | None = None,
    ) -> None:
        state: dict[str, Any] = {
            "status": 200,
            "headers": [],
            "chunks": [],
            "size": 0,
            "cacheable": True,
            "stored": False,
        }
        fingerprint = BodyFingerprint(receive)

        async def capture(message: Message) -> None:
            msg_type = message["type"]
            if msg_type == "http.response.start":
                state["status"] = message["status"]
                state["headers"] = message.get("headers", [])
                content_type = b""
                for k, v in state["headers"]:
                    if k.lower() == b"content-type":
                        content_type = v.lower()
                        break
                # Don't capture streams, server errors, or retryable client
                # errors (throttling/auth) — those must not be replayed for the
                # full TTL when a corrected retry could succeed.
                status = message["status"]
                # The router records the matched route on the shared scope
                # (FastAPI's "route", a Mount's "endpoint"); neither means no
                # route ran — nothing worth replaying, only key material.
                routed = (
                    scope.get("route") is not None or scope.get("endpoint") is not None
                )
                if (
                    not routed
                    or content_type.startswith(b"text/event-stream")
                    or status >= 500
                    or status in _NON_CACHEABLE_4XX
                ):
                    state["cacheable"] = False
                # Tee: the start frame goes out immediately in every case, so
                # the client's TTFB never waits for the full body to be
                # generated (the old code withheld it until the last chunk).
                await send(message)
                return

            if msg_type != "http.response.body":
                await send(message)
                return

            body = message.get("body", b"") or b""
            more = message.get("more_body", False)

            if not state["cacheable"]:
                await send(message)
                return

            state["chunks"].append(body)
            state["size"] += len(body)
            if state["size"] > self.max_body_bytes:
                # Too large to cache. Prior chunks were already forwarded
                # (tee), so just stop accumulating and pass the rest through.
                state["cacheable"] = False
                state["chunks"] = []
                await send(message)
                return

            if more:
                await send(message)
                return

            # Final chunk of a cacheable response: persist (and release the
            # lock, pipelined inside _store) BEFORE emitting it, so a client
            # that has seen the complete response is guaranteed a replay on
            # its next retry.
            full_body = b"".join(state["chunks"])
            state["stored"] = await self._store(
                storage_key,
                lock_key,
                state["status"],
                state["headers"],
                full_body,
                ttl=ttl,
                body_sha256=fingerprint.digest,
                target_sha256=request_target_digest(scope),
            )
            await send(message)

        keepalive = asyncio.create_task(
            keep_lock_alive(self._redis, lock_key, self._lock_ttl)
        )
        try:
            await self.app(scope, fingerprint, capture)
        except BaseException:
            # ``BaseException``: a client disconnect or a worker shutdown
            # arrives as ``CancelledError``, which ``except Exception`` let
            # through — leaving the lock for up to MAX_LOCK_TTL at exactly the
            # moment the client retries (and gets 409 for it).
            await self._release(lock_key)
            raise
        finally:
            keepalive.cancel()
        # Unless the response was persisted (which drops the lock in the same
        # pipeline), release it: streamed, oversized, a 5xx, a retryable 4xx,
        # a handler that never answered, or a store write that failed — none
        # of these may block a genuine retry for the full TTL.
        if not state["stored"]:
            await self._release(lock_key)

    async def _store(
        self,
        storage_key: str,
        lock_key: str,
        status: int,
        headers: list[Any],
        body: bytes,
        *,
        ttl: int | None = None,
        body_sha256: str | None = None,
        target_sha256: str | None = None,
    ) -> bool:
        """Persist the entry and drop the lock; ``False`` when nothing was stored."""
        ttl = ttl or self.ttl_seconds
        try:
            # The codec emits bytes — Redis accepts them directly, and decoding
            # replayed entries accepts bytes and str alike, so entries written
            # by the previous stdlib-json code still parse.
            payload = encode_entry(status, headers, body, body_sha256, target_sha256)
            # Store the response and drop the in-flight lock in a single round
            # trip (pipeline) rather than two sequential SET + DEL calls.
            if hasattr(self._redis, "pipeline"):
                pipe = self._redis.pipeline(transaction=False)
                pipe.set(storage_key, payload, ex=ttl)
                pipe.delete(lock_key)
                await pipe.execute()
            else:  # client without pipeline support (e.g. a test double)
                await self._redis.set(storage_key, payload, ex=ttl)
                await self._release(lock_key)
        except Exception:
            logger.warning("Idempotency store failed for %s", storage_key)
            return False
        return True

    async def _release(self, lock_key: str) -> None:
        try:
            await self._redis.delete(lock_key)
        except Exception:  # pragma: no cover
            logger.warning("Idempotency lock %s not released; held until TTL", lock_key)


__all__ = ["IdempotencyMiddleware"]
