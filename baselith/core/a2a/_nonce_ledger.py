"""Single-use nonce ledgers for A2A request signing.

Split out of :mod:`baselith.core.a2a.security` (500-line cap), which re-exports
:class:`_NonceLedger`, :class:`_RedisNonceLedger` and :func:`_build_nonce_ledger`.
The ledger is Redis-backed (``SET NX EX``) when the deployment's cache backend is
Redis, giving cross-replica single use, and per-process otherwise; a Redis outage
degrades to the per-process ledger with a warning, never to accepting replays.
"""

from __future__ import annotations

import asyncio
import threading
import time

from baselith.core.observability.logging import get_logger

logger = get_logger(__name__)


class _NonceLedger:
    """Process-local single-use ledger with lazy TTL pruning."""

    def __init__(self) -> None:
        self._seen: dict[str, float] = {}
        # The Redis ledger's degraded path reaches this from a worker thread
        # (``aregister_once``) while the event loop may use it too.
        self._lock = threading.Lock()

    def register_once(self, nonce: str, ttl_seconds: float) -> bool:
        """Record ``nonce``; False when it was already seen (replay)."""
        now = time.time()
        with self._lock:
            # Lazy prune: the ledger is bounded by the request rate × window.
            if len(self._seen) > 10_000:
                self._seen = {n: exp for n, exp in self._seen.items() if exp > now}
            if self._seen.get(nonce, 0.0) > now:
                return False
            self._seen[nonce] = now + ttl_seconds
            return True

    async def aregister_once(self, nonce: str, ttl_seconds: float) -> bool:
        """:meth:`register_once` for an async caller (no I/O, so no hop)."""
        return self.register_once(nonce, ttl_seconds)


_NONCE_KEY_PREFIX = "baselith:a2a:nonce:"


class _RedisNonceLedger:
    """Cross-replica single-use ledger backed by Redis ``SET NX EX``.

    Falls back to the process-local ledger for a call whose Redis round-trip
    fails: the per-replica posture is the documented degradation, and A2A
    availability must not hinge on the cache tier.
    """

    def __init__(self, client: object, fallback: _NonceLedger) -> None:
        self._client = client
        self._fallback = fallback
        self._warned = False

    def register_once(self, nonce: str, ttl_seconds: float) -> bool:
        try:
            created = self._client.set(  # type: ignore[attr-defined]
                f"{_NONCE_KEY_PREFIX}{nonce}",
                b"1",
                nx=True,
                ex=max(1, int(ttl_seconds) + 1),
            )
        except Exception as exc:
            if not self._warned:
                logger.warning(
                    "A2A nonce ledger: Redis unavailable (%s); degrading to "
                    "the per-process ledger (single-use per replica only).",
                    type(exc).__name__,
                )
                self._warned = True
            return self._fallback.register_once(nonce, ttl_seconds)
        # redis-py: True on a successful NX write, None when the key existed.
        return bool(created)

    async def aregister_once(self, nonce: str, ttl_seconds: float) -> bool:
        """:meth:`register_once` for an async caller.

        The client is synchronous, so the claim (and, on an outage, the
        degraded process-local one) runs in a worker thread instead of on the
        event loop. Same atomic ``SET NX EX``, same degradation.
        """
        return await asyncio.to_thread(self.register_once, nonce, ttl_seconds)


def _build_nonce_ledger() -> _NonceLedger | _RedisNonceLedger:
    """Pick the strongest nonce ledger the deployment supports.

    Same selection rule as the AP2 replay guard: Redis only when the cache
    backend is genuinely Redis (URL alone would match the stock default with
    no Redis deployed).
    """
    fallback = _NonceLedger()
    try:
        from baselith.core.config import get_storage_config

        storage = get_storage_config()
        if getattr(storage, "cache_backend", "") != "redis":
            return fallback
        redis_url = getattr(storage, "cache_redis_url", "") or ""
        if not redis_url:
            return fallback
        from baselith.core.cache.redis_sync import create_sync_redis_client

        return _RedisNonceLedger(create_sync_redis_client(redis_url), fallback=fallback)
    except Exception as exc:  # pragma: no cover - config/redis unavailable
        # Type name only: a Redis error message can echo the credentialed URL.
        logger.warning(
            "a2a_nonce_ledger_redis_unavailable: falling back to the "
            "process-local ledger (%s)",
            type(exc).__name__,
        )
        return fallback
