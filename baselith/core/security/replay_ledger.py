"""Cross-worker single-use claims for replay guards.

A replay guard that lives in one process guards one process: with
``WEB_CONCURRENCY > 1`` or several replicas, a captured request or one-time code
is accepted once *per worker*. The fix is to claim it in the cache Redis with
``SET key NX EX ttl``, which is atomic server-side, so two workers racing on one
value can never both observe "first use".

This module is the small shared part: how a deployment decides it has a shared
store (the same rule the A2A nonce ledger and the AP2 replay guard use), the
claim primitive, and the one fail mode these guards share. A guard that cannot
reach Redis **degrades to its process-local behaviour** for that call, and says
so (rate-limited): that is exactly the protection the deployment had before a
shared store was selected, so a cache outage costs replay scope, not logins or
trigger deliveries. Guards that gate a *payment* fail closed instead and live in
:mod:`baselith.core.ap2.replay_guard`.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from baselith.core.observability.logging import get_logger
from baselith.core.security.digest import credential_digest

logger = get_logger(__name__)

_DEGRADE_WARNING_INTERVAL_S = 60.0


class ReplayLedgerUnavailableError(RuntimeError):
    """The shared store could not answer a claim.

    Carries only the exception *type*: a Redis error message can echo the
    credentialed connection URL.
    """


def shared_redis_client() -> Any | None:
    """A synchronous Redis client when the deployment really runs on Redis.

    Selected like the A2A nonce ledger and the AP2 replay guard select theirs:
    ``CACHE_BACKEND=redis`` *and* a URL. The URL alone is not a signal, because
    ``CACHE_REDIS_URL`` ships with a non-empty default while ``CACHE_BACKEND``
    defaults to ``local``: a URL-only test would pick Redis on a stock config
    with none deployed.

    Returns:
        The shared-pool client, or ``None`` when the cache backend is not Redis
        or its client could not be built (logged; the caller keeps its
        process-local guard).
    """
    try:
        from baselith.core.config import get_storage_config

        storage = get_storage_config()
        if getattr(storage, "cache_backend", "") != "redis":
            return None
        url = getattr(storage, "cache_redis_url", "") or ""
        if not url:
            return None
        from baselith.core.cache.redis_sync import create_sync_redis_client

        return create_sync_redis_client(url)
    except Exception as exc:
        logger.warning(
            "replay_ledger_redis_unavailable: falling back to the process-local "
            "guard (%s)",
            type(exc).__name__,
        )
        return None


def key_for(namespace: str, *parts: str) -> str:
    """Redis key for ``parts`` under ``namespace``.

    The parts are hashed: identities and signatures are caller-chosen text, and
    keeping them out of the key space keeps delimiters from being ambiguous and
    user ids out of ``KEYS``/``MONITOR`` output.
    """
    digest = credential_digest("\0".join(parts).encode())
    return f"baselith:replay:{namespace}:{digest}"


class DegradeNotice:
    """Rate-limited warning that a guard fell back to its process-local mode."""

    def __init__(self, component: str) -> None:
        self._component = component
        self._last = -_DEGRADE_WARNING_INTERVAL_S

    def __call__(self, error: BaseException) -> None:
        now = time.monotonic()
        if now - self._last < _DEGRADE_WARNING_INTERVAL_S:
            return
        self._last = now
        logger.warning(
            "%s: Redis unavailable (%s); degrading to the per-process guard "
            "(single use per worker only) until it answers again.",
            self._component,
            type(error).__name__,
        )


class RedisClaimLedger:
    """Atomic single-use claims in Redis (``SET NX EX``).

    Args:
        client: A **synchronous** Redis client (``redis.Redis``); the callers
            are synchronous.
        namespace: Key namespace, so unrelated guards cannot collide.
    """

    def __init__(self, client: Any, namespace: str) -> None:
        self._client = client
        self._namespace = namespace

    def claim(self, value: str, ttl_seconds: int) -> bool:
        """Claim ``value`` for ``ttl_seconds``; ``True`` on first use.

        Raises:
            ReplayLedgerUnavailableError: Redis could not answer. The caller
                decides how to degrade.
        """
        try:
            created = self._client.set(
                key_for(self._namespace, value),
                b"1",
                nx=True,
                ex=max(1, int(ttl_seconds)),
            )
        except Exception as exc:
            raise ReplayLedgerUnavailableError(type(exc).__name__) from exc
        # redis-py: True on a successful NX write, None when the key existed.
        return bool(created)

    async def aclaim(self, value: str, ttl_seconds: int) -> bool:
        """:meth:`claim` for an async caller.

        The client is synchronous, so a call made on the event loop would stall
        every other request for the round trip. This runs the very same atomic
        ``SET NX EX`` in a worker thread; the decision and the failure mode are
        :meth:`claim`'s.

        Raises:
            ReplayLedgerUnavailableError: Redis could not answer.
        """
        return await asyncio.to_thread(self.claim, value, ttl_seconds)


__all__ = [
    "DegradeNotice",
    "RedisClaimLedger",
    "ReplayLedgerUnavailableError",
    "key_for",
    "shared_redis_client",
]
