"""Sliding-window arithmetic and the Redis scripts of the rate limiter.

Split out of :mod:`baselith.core.middleware.rate_limiter` (500-line cap). Pure
functions and constants: no state, no I/O.
"""

from __future__ import annotations

import math

# Atomic sliding-window step: INCR the current window (EXPIRE on first hit,
# sized to TWO windows so the key is still readable as the *previous* window
# during the next one) and read the previous window's count. One round trip;
# the script runs atomically server-side, so the TTL is always set together
# with the first increment (no TOCTOU window).
RATE_LIMIT_LUA = """
local current = redis.call('INCR', KEYS[1])
if current == 1 then
  redis.call('EXPIRE', KEYS[1], ARGV[1])
end
local previous = redis.call('GET', KEYS[2])
return {current, tonumber(previous) or 0}
"""


# Atomic two-budget step for an audit row: charge the per-source window, and only
# when it admits the row charge the shared ceiling too. One round trip where two
# were made in series. All four keys carry ONE hash tag (the caller's), so the
# script is single-slot. The per-source window is charged first, exactly as it
# was when the two charges were made one after the other.
#   KEYS: source current, source previous, ceiling current, ceiling previous
#   ARGV: ttl, weight of the previous window (float), source limit
# Returns {source_current, source_previous, ceiling_current, ceiling_previous,
# ceiling_charged}; the ceiling fields are 0 when the source was refused.
CHARGE_PAIR_LUA = """
local weight = tonumber(ARGV[2])
local a = redis.call('INCR', KEYS[1])
if a == 1 then
  redis.call('EXPIRE', KEYS[1], ARGV[1])
end
local ap = tonumber(redis.call('GET', KEYS[2])) or 0
if ap * weight + a > tonumber(ARGV[3]) then
  return {a, ap, 0, 0, 0}
end
local b = redis.call('INCR', KEYS[3])
if b == 1 then
  redis.call('EXPIRE', KEYS[3], ARGV[1])
end
local bp = tonumber(redis.call('GET', KEYS[4])) or 0
return {a, ap, b, bp, 1}
"""

#: After a Redis failure the shared counter is not asked again for this long:
#: every request in the window gets the answer the failure would have given
#: (the process-local window, or the configured fail-closed 503) without dialing
#: a Redis that just refused. Short, so recovery is noticed within seconds.
CIRCUIT_OPEN_SECONDS = 3.0


def sliding_estimate(
    prev: int, current: int, window_seconds: int, elapsed: float
) -> float:
    """Weighted request count over the trailing ``window_seconds``.

    ``elapsed`` is how far into the current window ``now`` sits; the previous
    window contributes proportionally to the part of it still inside the
    trailing interval.
    """
    weight = max(0.0, window_seconds - elapsed) / window_seconds
    return prev * weight + current


def sliding_retry_after(
    prev: int, current: int, limit: int, window_seconds: int, elapsed: float
) -> int:
    """Seconds until one more request fits under ``limit`` (assuming no traffic).

    Solves the estimate inequality for the admission time, first inside the
    current window (only the previous window's weight decays) and, when the
    current window is already full, after the rollover — at which point the
    current count becomes the decaying previous window.
    """
    headroom = limit - current - 1
    if headroom >= 0:
        if prev <= 0:
            return 0
        admit_at = window_seconds * (1.0 - headroom / prev)
        return max(0, math.ceil(round(admit_at - elapsed, 6)))
    to_rollover = window_seconds - elapsed
    decay = window_seconds * (1.0 - (limit - 1) / current)
    return max(0, math.ceil(round(to_rollover + decay, 6)))


def rate_limit_headers(limit: int, current: int, reset_seconds: int) -> dict[str, str]:
    """Build the ``RateLimit-*`` (pre-standard names) + ``Retry-After`` headers for a 429."""
    reset = max(0, reset_seconds)
    return {
        "Retry-After": str(reset),
        "RateLimit-Limit": str(limit),
        "RateLimit-Remaining": str(max(0, limit - current)),
        "RateLimit-Reset": str(reset),
    }


__all__ = [
    "CIRCUIT_OPEN_SECONDS",
    "CHARGE_PAIR_LUA",
    "RATE_LIMIT_LUA",
    "rate_limit_headers",
    "sliding_estimate",
    "sliding_retry_after",
]
