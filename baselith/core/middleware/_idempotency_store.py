"""Redis primitives behind :class:`baselith.core.middleware.idempotency.IdempotencyMiddleware`.

Extracted to keep the middleware module under the 500-line cap. Holds the
atomic replay-or-lock step, the in-flight lock keep-alive, the pause taken while
Redis is down, and the unverified
``exp`` reader the replay TTL is capped with; the middleware itself owns key derivation, capture and store.
"""

from __future__ import annotations

import asyncio
import base64
import time
from typing import Any

from baselith.core.middleware._quiet_log import warn_at_most_once_a_minute
from baselith.core.middleware._sliding_window import CIRCUIT_OPEN_SECONDS
from baselith.core.observability.logging import get_logger
from baselith.core.utils import jsoncodec

logger = get_logger(__name__)

#: Upper bound of the in-flight lock TTL (seconds). Short so a crashed worker
#: cannot block a key for long; :func:`keep_lock_alive` re-arms it every third
#: of that while the handler runs.
MAX_LOCK_TTL = 300

#: Consecutive storage failures before :class:`StoreOutage` pauses the asking. More
#: than one, unlike the rate limiter: a request that skips this layer may execute a
#: duplicate, so a single dropped connection must not switch the protection off.
FAILURES_TO_PAUSE = 3

# Atomic replay-or-lock step, ONE round trip: hand back the stored response if
# there is one, otherwise claim the in-flight lock (SET NX EX). This used to be
# two sequential calls — GET, then SET NX — i.e. two Redis latencies on the hot
# path of every keyed mutating request, plus a third GET whenever the lock was
# already held: the re-check that covered the gap between the GET and the SET,
# in which a concurrent duplicate could finish and store. Inside one script
# there is no gap — a stored response is seen first, and a missing one with
# the lock held means the duplicate is still running — so the 409 needs no
# re-check either. Single-node keys (no Cluster hash tag): the storage and lock
# keys of one request always live on the one Redis the cache client points at.
#   KEYS[1] storage key   KEYS[2] lock key   ARGV[1] lock TTL (seconds)
#   returns {1, payload} = replay | {2} = lock acquired | {3} = still in flight
REPLAY_OR_LOCK_LUA = """
local stored = redis.call('GET', KEYS[1])
if stored then
  return {1, stored}
end
if redis.call('SET', KEYS[2], '1', 'NX', 'EX', ARGV[1]) then
  return {2}
end
return {3}
"""


async def replay_or_lock(
    redis: Any,
    script: Any,
    storage_key: str,
    lock_key: str,
    lock_ttl: int,
) -> tuple[Any, bool]:
    """Return ``(stored_payload, lock_acquired)`` for one keyed request.

    ``script`` is the registered :data:`REPLAY_OR_LOCK_LUA` (one round trip).
    ``None`` — a client without ``register_script``, such as a minimal test
    double — falls back to the sequential GET + SET NX pair, which then also
    has to look once more after a failed SET (the duplicate may have stored
    in between) before the caller answers 409. Storage errors propagate; the
    middleware treats them as fail-open.
    """
    if script is not None:
        result = await script(keys=[storage_key, lock_key], args=[lock_ttl])
        code = int(result[0])
        if code == 1:
            return result[1], False
        return None, code == 2
    stored = await redis.get(storage_key)
    if stored:
        return stored, False
    acquired = await redis.set(lock_key, "1", nx=True, ex=lock_ttl)
    if not acquired:
        stored = await redis.get(storage_key)
        if stored:
            return stored, False
    return None, bool(acquired)


async def keep_lock_alive(redis: Any, lock_key: str, lock_ttl: int) -> None:
    """Re-arm the in-flight lock's TTL every third of it until cancelled.

    Without a refresh, a handler running longer than the capped lock TTL lost
    its lock and a duplicate retry executed concurrently. EXPIRE on a released
    (deleted) lock is a no-op, so a tick racing the release is harmless; a
    failed refresh is logged and retried on the next tick.
    """
    interval = max(lock_ttl / 3, 0.05)
    while True:
        await asyncio.sleep(interval)
        try:
            await redis.expire(lock_key, lock_ttl)
        except Exception as exc:
            logger.debug("idempotency_lock_refresh_failed: %s", type(exc).__name__)


class StoreOutage:
    """Leaves a dead Redis alone for a few seconds instead of asking every time.

    The layer is fail-open, but learning that Redis is gone costs a request its
    whole connect timeout. After :data:`FAILURES_TO_PAUSE` failures in a row the
    store is not asked for ``CIRCUIT_OPEN_SECONDS``; the next request then tries
    again, and one more failure starts another pause.
    """

    def __init__(self) -> None:
        self._failures = 0
        self._retry_at = 0.0

    @property
    def pausing(self) -> bool:
        """Whether the store should not be asked right now."""
        return time.monotonic() < self._retry_at

    def failed(self, exc: Exception) -> None:
        """Count a failure; from the third in a row, pause the asking."""
        self._failures += 1
        warn_at_most_once_a_minute(
            logger,
            "idempotency_redis_down",
            "Idempotency store unreachable (%s): keyed requests run without "
            "duplicate protection",
            type(exc).__name__,
        )
        if self._failures >= FAILURES_TO_PAUSE:
            self._retry_at = time.monotonic() + CIRCUIT_OPEN_SECONDS

    def over(self) -> None:
        """The store answered: start counting afresh."""
        self._failures = 0


def jwt_exp(token: str) -> float | None:
    """Read the ``exp`` claim of a compact JWS without verifying it.

    Only ever used to *shorten* a replay TTL, so an unverifiable or forged
    value cannot widen anything: the route's own verification already decided
    whether the credential was good when the response was stored. ``None``
    for anything that is not a three-part token with a numeric ``exp``.
    """
    parts = token.split(".")
    if len(parts) != 3:
        return None
    try:
        payload = parts[1] + "=" * (-len(parts[1]) % 4)
        claims = jsoncodec.loads(base64.urlsafe_b64decode(payload))
        exp = claims.get("exp") if isinstance(claims, dict) else None
        return float(exp) if isinstance(exp, (int, float)) else None
    # The marker must sit on the ``except`` line itself — the hygiene gate reads
    # that one line — so the reason is kept short enough to stay unwrapped.
    except Exception:  # silent-ok: unreadable token = no cap, never a longer one
        return None


__all__ = [
    "FAILURES_TO_PAUSE",
    "MAX_LOCK_TTL",
    "REPLAY_OR_LOCK_LUA",
    "StoreOutage",
    "jwt_exp",
    "keep_lock_alive",
    "replay_or_lock",
]
