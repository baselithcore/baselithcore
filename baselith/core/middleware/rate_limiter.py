"""
Distributed rate limiting.

Redis-backed sliding-window rate limiter with an in-memory fallback, used by
``baselith.core.middleware.security.SecurityManager`` on every authenticated request.
Extracted from ``baselith/core/middleware/security.py`` to keep modules under the
500-line cap; the class is re-exported there for backward compatibility.

Window model
------------
A fixed window admits up to **twice** the limit across a boundary (N requests
at t=59s, N more at t=61s). This limiter keeps one counter per window *index*
(``floor(now / window)``) and weights the previous window by how much of it
still overlaps the trailing ``window`` seconds::

    estimate = previous * (window - elapsed) / window + current

The estimate is what is compared against the limit, so the boundary burst is
rejected while steady traffic at the limit is admitted. Both counters are
bumped/read in one atomic Lua round trip — the same per-request cost as the
old fixed window. Keys carry a Redis Cluster hash tag so both windows of one
identifier hash to the same slot.
"""

from __future__ import annotations

import asyncio
import math
import time
from typing import Any, Literal

from fastapi import HTTPException, status

from baselith.core.cache.redis_cache import create_redis_client
from baselith.core.config.cache import get_redis_cache_config
from baselith.core.config.security import get_security_config
from baselith.core.middleware._quiet_log import warn_at_most_once_a_minute
from baselith.core.middleware._security_env import _redis_backend_declared
from baselith.core.middleware._security_metrics import SECURITY_EVENTS
from baselith.core.middleware._sliding_window import (
    CHARGE_PAIR_LUA as _CHARGE_PAIR_LUA,
)
from baselith.core.middleware._sliding_window import (
    CIRCUIT_OPEN_SECONDS as _CIRCUIT_OPEN_SECONDS,
)
from baselith.core.middleware._sliding_window import (
    RATE_LIMIT_LUA as _RATE_LIMIT_LUA,
)
from baselith.core.middleware._sliding_window import (
    rate_limit_headers as _rate_limit_headers,
)
from baselith.core.middleware._sliding_window import (
    sliding_estimate as _sliding_estimate,
)
from baselith.core.middleware._sliding_window import (
    sliding_retry_after as _sliding_retry_after,
)
from baselith.core.observability.logging import get_logger

logger = get_logger(__name__)


def _raise_rate_limited(headers: dict[str, str]) -> None:
    """Emit the rate-limit metric and raise a 429 carrying standard headers."""
    SECURITY_EVENTS.labels(reason="rate_limited").inc()
    raise HTTPException(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        detail="Rate limit exceeded, please try again shortly.",
        headers=headers,
    )


def _resolve_fail_mode(configured: str | None) -> str:
    """Return the effective ``RATE_LIMIT_FAIL_MODE``.

    An explicit value wins. Unset means ``closed`` in production *when the
    deployment declared a Redis cache backend* — the limiter backs brute-force
    and cost controls, and an outage of the shared counter must not silently
    widen them to N x across replicas — and ``open`` everywhere else: outside
    production, and in a deployment that never configured Redis, where the
    per-process window is the design rather than a degraded state (same rule
    as the A2A nonce ledger and the AP2 replay guard).
    """
    if configured in ("open", "closed"):
        return configured
    from baselith.core.config.environment import is_production_env

    if not is_production_env():
        return "open"
    try:
        from baselith.core.config import get_storage_config

        redis_declared = getattr(get_storage_config(), "cache_backend", "") == "redis"
    except Exception:  # pragma: no cover - config unavailable in minimal envs
        logger.debug("Storage config unavailable; Redis not declared", exc_info=True)
        redis_declared = False
    return "closed" if redis_declared else "open"


def _window_position(window_seconds: int) -> tuple[int, float]:
    """Return ``(window_index, seconds_elapsed_in_window)`` for *now*."""
    now = time.time()
    index = int(now // window_seconds)
    return index, now - index * window_seconds


class RateLimiter:
    """
    Distributed sliding-window rate limiter by role/key/IP, using Redis.
    """

    #: Hard ceiling on the in-process fallback map. Stale windows are pruned
    #: amortised below, but within one window an address-rotating client is
    #: bounded by nothing else; past the cap the oldest entries go first.
    _FALLBACK_MAX_ENTRIES: int = 10_000

    def __init__(self) -> None:
        cache_config = get_redis_cache_config()
        self._prefix = cache_config.cache_prefix + ":ratelimit:"
        self._redis = None
        self._rate_limit_script: Any = None
        self._charge_pair_script: Any = None
        self._charge_pair_client: Any = None
        # Monotonic instant before which Redis is not asked again (see
        # ``_CIRCUIT_OPEN_SECONDS``); 0 = closed circuit.
        self._redis_retry_at = 0.0
        # identifier -> (count_in_current_window, window_index, previous_count)
        self._fallback: dict[str, tuple[int, int, int]] = {}
        self._fallback_lock = asyncio.Lock()
        # Amortizes the fallback prune: without it the O(n) sweep ran on
        # EVERY check past 1000 entries — under one global lock, exactly when
        # Redis is down and load is worst.
        self._fallback_checks_since_prune = 0
        # "open": degrade to per-process memory on Redis loss (limit becomes
        # ~N x across replicas). "closed": 503 instead — the limit is treated
        # as a security control that must not silently widen. Unset resolves
        # here, not at config load: the production posture can still be armed
        # after SecurityConfig is built (assume_production_when_undeclared).
        self._fail_mode = _resolve_fail_mode(get_security_config().rate_limit_fail_mode)
        if not _redis_backend_declared():
            # No shared store declared (CACHE_BACKEND is not ``redis``): the
            # per-process window is the design here, and a client built anyway
            # would dial an address nothing listens on, on every check.
            logger.info(
                "rate_limiter_process_local", reason="CACHE_BACKEND is not redis"
            )
            return
        try:
            redis_client = create_redis_client(cache_config.url)
            self._redis = redis_client
            self._rate_limit_script = redis_client.register_script(_RATE_LIMIT_LUA)
        except Exception as e:
            logger.warning(
                "Redis rate limiter unavailable during initialization (%s), using in-memory fallback",
                type(e).__name__,
            )

    async def close(self) -> None:
        """Close the underlying Redis connection."""
        if self._redis is not None:
            await self._redis.close()

    def _degraded(self, window_seconds: int) -> None:
        """Fail-closed guard: in ``closed`` mode a missing/failed Redis backend
        rejects the request with 503 instead of silently widening the limit to
        N x across replicas."""
        if self._fail_mode != "closed":
            return
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=(
                "Rate limiting backend unavailable and RATE_LIMIT_FAIL_MODE="
                "closed; request rejected."
            ),
            headers={"Retry-After": str(window_seconds)},
        )

    @staticmethod
    def _enforce(
        prev: int, current: int, limit: int, window_seconds: int, elapsed: float
    ) -> None:
        """Raise 429 when the weighted estimate exceeds ``limit``."""
        estimate = _sliding_estimate(prev, current, window_seconds, elapsed)
        if estimate > limit:
            reset = _sliding_retry_after(prev, current, limit, window_seconds, elapsed)
            _raise_rate_limited(_rate_limit_headers(limit, math.ceil(estimate), reset))

    async def _count_fallback(
        self, identifier: str, window_seconds: int
    ) -> tuple[int, int, float]:
        """Count one event in the local window: ``(previous, current, elapsed)``."""
        async with self._fallback_lock:
            index, elapsed = _window_position(window_seconds)
            count, stored_index, prev = self._fallback.get(identifier, (0, index, 0))
            if stored_index != index:
                # Roll the window: the old current count becomes the previous
                # window only if it was the immediately preceding one.
                prev = count if stored_index == index - 1 else 0
                count = 0
            count += 1
            self._fallback[identifier] = (count, index, prev)

            # Prune entries older than the previous window to prevent unbounded
            # memory growth. Amortized: at most one O(n) sweep per 100 checks,
            # and only once the map is large — never on every request under
            # the global lock.
            self._fallback_checks_since_prune += 1
            if len(self._fallback) > 1000 and self._fallback_checks_since_prune >= 100:
                self._fallback_checks_since_prune = 0
                self._fallback = {
                    k: v for k, v in self._fallback.items() if v[1] >= index - 1
                }
            # Live entries alone can exceed the ceiling: evict oldest-first
            # (insertion order) so the map is bounded whatever the churn.
            while len(self._fallback) > self._FALLBACK_MAX_ENTRIES:
                self._fallback.pop(next(iter(self._fallback)))
            return prev, count, elapsed

    async def _check_fallback(
        self, identifier: str, limit: int, window_seconds: int
    ) -> None:
        """Best-effort local sliding-window fallback when Redis is unavailable."""
        prev, count, elapsed = await self._count_fallback(identifier, window_seconds)
        self._enforce(prev, count, limit, window_seconds, elapsed)

    def _redis_usable(self) -> bool:
        """Whether Redis should be asked: there is a client and it is not cooling off."""
        return self._redis is not None and time.monotonic() >= self._redis_retry_at

    def _open_circuit(self) -> None:
        """Stop asking Redis for ``_CIRCUIT_OPEN_SECONDS`` after a failure."""
        self._redis_retry_at = time.monotonic() + _CIRCUIT_OPEN_SECONDS

    async def _count_redis(
        self, identifier: str, window_seconds: int
    ) -> tuple[int, int, float]:
        """Count one event in Redis: ``(previous, current, elapsed)``.

        Raises whatever the client raises; the caller decides what an outage
        means (a request gate and an audit budget answer it differently).
        """
        index, elapsed = _window_position(window_seconds)
        # ``{...}`` is a Redis Cluster hash tag: both window keys of one
        # identifier land on the same slot, which a multi-key script requires.
        base = f"{{{self._prefix}{identifier}}}"
        keys = [f"{base}:{index}", f"{base}:{index - 1}"]
        # Single atomic Lua round trip: INCR the current window (EXPIRE on
        # first hit) and read the previous one, at the same per-request
        # Redis latency as a plain fixed-window INCR.
        result = await self._rate_limit_script(keys=keys, args=[window_seconds * 2])
        return int(result[1]), int(result[0]), elapsed

    async def check(
        self, identifier: str, limit: int | None, window_seconds: int
    ) -> None:
        """
        Check if identifier is within rate limit.

        Args:
            identifier: Unique identifier (role:key format)
            limit: Maximum requests per window
            window_seconds: Time window in seconds

        Raises:
            HTTPException: 429 if rate limit exceeded
        """
        if limit is None or limit <= 0:
            return

        if not self._redis_usable():
            # No client, or Redis refused a moment ago: the answer is the one a
            # failure gives (the configured fail mode, else the local window).
            self._degraded(window_seconds)
            await self._check_fallback(identifier, limit, window_seconds)
            return

        try:
            prev, current, elapsed = await self._count_redis(identifier, window_seconds)
        except Exception as e:
            self._open_circuit()
            warn_at_most_once_a_minute(
                logger,
                "rate_limiter.check_redis",
                "Redis rate limit check failed (%s), fail mode: %s",
                type(e).__name__,
                self._fail_mode,
            )
            self._degraded(window_seconds)
            await self._check_fallback(identifier, limit, window_seconds)
            return

        self._enforce(prev, current, limit, window_seconds, elapsed)

    async def charge(self, identifier: str, limit: int, window_seconds: int) -> bool:
        """Count one event against ``identifier`` and say whether it fits.

        For a caller that needs an *answer* rather than a response: it is what
        an audit budget asks, where being over the limit means "fold this row
        into a summary", not "reject this request". So, unlike :meth:`check`:

        * it never raises 429/503 and never moves
          ``security_events_total{reason="rate_limited"}``, which an operator
          alerts on as real throttling;
        * it ignores ``RATE_LIMIT_FAIL_MODE``: with Redis missing or failing it
          counts in the per-process window (the bound still holds, the answer
          is still an answer);
        * an outage is logged at most once a minute, not once per call.

        The window and the counting are :meth:`check`'s, so the two agree about
        what "over the limit" is.

        Args:
            identifier: Unique identifier.
            limit: Events allowed per window; ``0`` or less means unlimited.
            window_seconds: Window length in seconds.

        Returns:
            ``True`` while the identifier is within ``limit``, ``False`` once
            this event is over it.
        """
        if limit <= 0:
            return True
        counts: tuple[int, int, float] | None = None
        if self._redis_usable():
            try:
                counts = await self._count_redis(identifier, window_seconds)
            except Exception as e:
                self._open_circuit()
                warn_at_most_once_a_minute(
                    logger,
                    "rate_limiter.charge_redis",
                    "Redis rate limit budget check failed (%s), "
                    "counting in the per-process window",
                    type(e).__name__,
                )
        if counts is None:
            counts = await self._count_fallback(identifier, window_seconds)
        prev, current, elapsed = counts
        return _sliding_estimate(prev, current, window_seconds, elapsed) <= limit

    async def charge_pair(
        self,
        first: tuple[str, int],
        second: tuple[str, int],
        window_seconds: int,
        *,
        tag: str,
    ) -> Literal["admitted", "first_over", "second_over"]:
        """Charge ``first``; only when it fits, charge ``second`` as well.

        :meth:`charge` twice in series, in one Redis round trip. It is what an
        audit budget asks: a row is held against its own source's budget first,
        and only a row that source admits is charged to the shared ceiling, so
        one noisy source cannot spend everyone's. Everything :meth:`charge` says
        about answers rather than responses holds here too: nothing raises, the
        fail mode is ignored, an outage is logged at most once a minute and
        counts in the process-local windows.

        Args:
            first: ``(identifier, limit)`` charged unconditionally.
            second: ``(identifier, limit)`` charged only when ``first`` fits.
            window_seconds: Window length in seconds.
            tag: Redis Cluster hash tag shared by both identifiers' keys (so the
                script touches one slot). Not part of either identifier.

        Returns:
            ``"admitted"`` when both fit, ``"first_over"`` when ``first`` was
            over (``second`` was not charged), ``"second_over"`` otherwise.
        """
        (first_id, first_limit), (second_id, second_limit) = first, second
        counts: tuple[int, int, float, int, int, bool] | None = None
        if self._redis_usable():
            try:
                counts = await self._count_pair_redis(
                    first_id, second_id, first_limit, window_seconds, tag
                )
            except Exception as e:
                self._open_circuit()
                warn_at_most_once_a_minute(
                    logger,
                    "rate_limiter.charge_redis",
                    "Redis rate limit budget check failed (%s), "
                    "counting in the per-process window",
                    type(e).__name__,
                )
        if counts is None:
            prev, current, elapsed = await self._count_fallback(
                first_id, window_seconds
            )
            if _sliding_estimate(prev, current, window_seconds, elapsed) > first_limit:
                return "first_over"
            prev2, current2, elapsed2 = await self._count_fallback(
                second_id, window_seconds
            )
            over = _sliding_estimate(prev2, current2, window_seconds, elapsed2)
            return "second_over" if over > second_limit else "admitted"
        prev, current, elapsed, prev2, current2, charged = counts
        if not charged:
            return "first_over"
        over = _sliding_estimate(prev2, current2, window_seconds, elapsed)
        return "second_over" if over > second_limit else "admitted"

    def _pair_script(self) -> Any:
        """The registered :data:`_CHARGE_PAIR_LUA`, built on first use.

        Registered lazily (and again if the client was swapped), so only a
        deployment whose audit budget actually runs pays for it.
        """
        client = self._redis
        if client is None:
            raise RuntimeError("no Redis client to register the script on")
        if self._charge_pair_script is None or self._charge_pair_client is not client:
            self._charge_pair_script = client.register_script(_CHARGE_PAIR_LUA)
            self._charge_pair_client = client
        return self._charge_pair_script

    async def _count_pair_redis(
        self,
        first_id: str,
        second_id: str,
        first_limit: int,
        window_seconds: int,
        tag: str,
    ) -> tuple[int, int, float, int, int, bool]:
        """Run :data:`_CHARGE_PAIR_LUA`: both windows' counts in one round trip.

        Returns:
            ``(first_prev, first_current, elapsed, second_prev, second_current,
            second_charged)``.
        """
        index, elapsed = _window_position(window_seconds)
        base = f"{{{self._prefix}{tag}}}"
        one, two = f"{base}:{first_id}", f"{base}:{second_id}"
        weight = max(0.0, window_seconds - elapsed) / window_seconds
        result = await self._pair_script()(
            keys=[
                f"{one}:{index}",
                f"{one}:{index - 1}",
                f"{two}:{index}",
                f"{two}:{index - 1}",
            ],
            args=[window_seconds * 2, repr(weight), first_limit],
        )
        return (
            int(result[1]),
            int(result[0]),
            elapsed,
            int(result[3]),
            int(result[2]),
            bool(int(result[4])),
        )


__all__ = ["RateLimiter"]
