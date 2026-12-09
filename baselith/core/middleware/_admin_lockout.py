"""Admin Basic-auth lockout state and checks.

Extracted from :mod:`baselith.core.middleware.security` to keep that module under the
500-line cap. Provides :class:`AdminLockoutMixin`, mixed into ``SecurityManager``
so the public API (``manager.check_admin_lockout`` / ``record_admin_failure`` /
``clear_admin_failures`` and the module-level wrappers) is unchanged.

The mixin relies on two attributes set by ``SecurityManager.__init__``:
``self.rate_limiter`` (for the shared Redis client) and ``self._lockout_fallback``
(the per-process in-memory fallback used when Redis is unavailable).
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException, status

from baselith.core.middleware._admin_throttle import (
    GLOBAL_FAILURE_FACTOR,
    AdminGlobalThrottle,
)
from baselith.core.middleware._security_env import (
    _is_production_env,
    _lockout_fail_open,
    _redis_backend_declared,
)
from baselith.core.middleware._security_metrics import SECURITY_EVENTS
from baselith.core.observability.logging import get_logger

if TYPE_CHECKING:
    from baselith.core.middleware.rate_limiter import RateLimiter

logger = get_logger(__name__)

#: The 429 body of every lockout refusal. The per-source lock and the global
#: ceiling answer with the same one, so a refusal does not say which fired.
LOCKED_DETAIL = "Account temporarily locked. Try again later."

# Atomic failure step: INCR the per-IP counter, arm the failure window on the
# first hit, and stretch the TTL to the full lockout once the threshold is
# reached — one round trip, no gap between the increment and its expiry.
# The previous INCR-then-EXPIRE pair had two failure modes: two extra round
# trips per bad login, and a counter left WITHOUT a TTL whenever the process
# died (or Redis dropped the connection) between the two calls — that IP then
# stayed locked out forever, since nothing ever expired the key. The `TTL < 0`
# branch also heals any such immortal key left behind by the old sequence.
#   KEYS[1] counter key
#   ARGV[1] failure-window seconds, ARGV[2] lockout seconds, ARGV[3] threshold
_RECORD_FAILURE_LUA = """
local count = redis.call('INCR', KEYS[1])
if count == 1 or redis.call('TTL', KEYS[1]) < 0 then
  redis.call('EXPIRE', KEYS[1], ARGV[1])
end
if count >= tonumber(ARGV[3]) then
  redis.call('EXPIRE', KEYS[1], ARGV[2])
end
return count
"""


class AdminLockoutMixin:
    """Redis-backed (with in-memory fallback) lockout for admin Basic-auth.

    Keys on the client **IP**, not the attacker-supplied username: keying on the
    username lets anyone lock out the real admin by hammering the (guessable)
    admin name; keying on the source IP throttles the attacker instead.

    A global soft ceiling on failures (:class:`AdminGlobalThrottle`) backs the
    per-source lock for the guesser who has many sources: see
    :meth:`check_admin_lockout`.
    """

    # Populated by SecurityManager.__init__; declared here for the type checker.
    rate_limiter: RateLimiter
    _lockout_fallback: dict[str, tuple[int, float]]

    # Admin lockout constants
    _LOCKOUT_MAX_FAILURES: int = 5
    _LOCKOUT_WINDOW_SECONDS: int = 60  # failures window
    _LOCKOUT_DURATION_SECONDS: int = 900  # 15 min lock
    _LOCKOUT_FALLBACK_MAX_ENTRIES: int = 10_000

    def _refuse_without_shared_counter(self) -> None:
        """Fail closed in production when no shared lockout counter exists.

        In production the Redis counter *is* the control: per-replica memory is
        defeated by rotating replicas, so an attacker able to keep Redis
        unreachable would otherwise get unthrottled brute force against
        privileged auth. Only applies when the deployment actually declared a
        Redis backend — one that never configured Redis runs the in-process
        counter by design, and 503-ing it would be a self-inflicted outage.
        ``BASELITH_LOCKOUT_FAIL_OPEN=true`` remains the explicit opt-out.
        """
        if not (_is_production_env() and _redis_backend_declared()):
            return
        if _lockout_fail_open():
            return
        SECURITY_EVENTS.labels(reason="admin_lockout_store_down").inc()
        logger.error(
            "Redis is configured but unavailable for admin lockout in "
            "production — refusing privileged auth (fail closed). Set "
            "BASELITH_LOCKOUT_FAIL_OPEN=true to prefer availability."
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Authentication temporarily unavailable.",
        )

    def _global_throttle(self) -> AdminGlobalThrottle:
        """The global failure ceiling, built on first use (the mixin has no ``__init__``)."""
        throttle: AdminGlobalThrottle | None = getattr(
            self, "_admin_global_throttle", None
        )
        if throttle is None:
            throttle = AdminGlobalThrottle(
                ceiling=self._LOCKOUT_MAX_FAILURES * GLOBAL_FAILURE_FACTOR,
                window_seconds=self._LOCKOUT_WINDOW_SECONDS,
            )
            self._admin_global_throttle = throttle
        return throttle

    async def check_admin_lockout(self, identifier: str) -> int | None:
        """
        Raise HTTP 429 if this source is currently locked out.

        Two things lock a source out: its own failures (five in a minute lock it
        for 15), and the **global ceiling** — failures across every source past
        ``5 x 10`` in a minute — which, while it holds, refuses every source that
        has not authenticated as admin recently. Both answer the same 429,
        before any credential is compared, so neither can be used to confirm a
        guess.

        Args:
            identifier: Lockout key — the client **IP**, not the attacker-supplied
                username. Keying on the username lets anyone lock out the real
                admin by hammering the (guessable) admin name; keying on the
                source IP throttles the attacker instead.

        Returns:
            The source's failure counter as read from the shared store (``0``:
            none on record), or ``None`` when it was not read there (no shared
            store, or it failed). A caller that then succeeds uses it to skip
            clearing a counter that does not exist.
        """
        throttle = self._global_throttle()
        failures, shared_tripped = await self._check_source_lockout(identifier)
        if await throttle.tripped(
            self.rate_limiter, shared=shared_tripped
        ) and not await throttle.is_known(self.rate_limiter, identifier):
            SECURITY_EVENTS.labels(reason="admin_global_throttle").inc()
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail=LOCKED_DETAIL
            )
        return failures

    async def remember_admin_source(self, identifier: str) -> None:
        """Record that ``identifier`` just authenticated as admin.

        Such a source keeps being verified while the global ceiling is tripped.
        """
        await self._global_throttle().remember(self.rate_limiter, identifier)

    async def _check_source_lockout(
        self, identifier: str
    ) -> tuple[int | None, bool | None]:
        """The per-source half of :meth:`check_admin_lockout`.

        The source's counter and the global throttle's flag are read in ONE
        round trip (``MGET``), since a lockout check always needs both.

        Returns:
            ``(failures, throttle_flag)``: the counter (``0`` when absent) and
            whether the shared throttle key exists. ``(None, None)`` when the
            shared store was not read; ``(None, False)`` when the read failed
            (an unreadable flag counts as "not tripped", as it always has).
        """
        key = f"{self.rate_limiter._prefix}admin_lockout:{identifier}"
        redis_client = self.rate_limiter._redis
        unreadable = False

        if redis_client is None:
            # The counter was never built. Redis unreachable at limiter
            # construction leaves ``_redis`` None for the process's whole life,
            # so this is not a transient blip the except-branch below would
            # catch — it is the same loss of the shared control, permanently,
            # and it used to drop silently to per-replica memory.
            self._refuse_without_shared_counter()

        if redis_client:
            try:
                failures, flag = await redis_client.mget(
                    [key, self._global_throttle().tripped_key(self.rate_limiter)]
                )
                if failures and int(failures) >= self._LOCKOUT_MAX_FAILURES:
                    SECURITY_EVENTS.labels(reason="admin_lockout").inc()
                    raise HTTPException(
                        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                        detail=LOCKED_DETAIL,
                    )
                return int(failures or 0), flag is not None
            except HTTPException:
                raise
            except Exception:
                # Same rule as a counter that was never built: fail closed in
                # production only when the deployment declared a Redis
                # backend. The client connects lazily, so one exists (and
                # fails here) even where Redis was never configured, and
                # 503-ing every admin login there is a self-inflicted outage.
                self._refuse_without_shared_counter()
                logger.warning(
                    "Redis failure during admin lockout check — using in-memory fallback"
                )
                unreadable = True

        # Fallback
        count, deadline = self._lockout_fallback.get(identifier, (0, 0.0))
        if count >= self._LOCKOUT_MAX_FAILURES and time.time() < deadline:
            SECURITY_EVENTS.labels(reason="admin_lockout").inc()
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=LOCKED_DETAIL,
            )
        return None, (False if unreadable else None)

    async def record_admin_failure(self, identifier: str) -> None:
        """
        Increment the failure counter for a failed admin login.

        The failure is also charged to the global ceiling. Only failed
        verifications are: a correct credential never moves it.

        Args:
            identifier: Lockout key — the client **IP** (see
                :meth:`check_admin_lockout`).
        """
        await self._record_source_failure(identifier)
        await self._global_throttle().record_failure(self.rate_limiter)

    async def _record_source_failure(self, identifier: str) -> None:
        """The per-source half of :meth:`record_admin_failure`."""
        key = f"{self.rate_limiter._prefix}admin_lockout:{identifier}"
        redis_client = self.rate_limiter._redis

        if redis_client:
            try:
                await self._record_failure_atomic(redis_client, key)
                return
            except Exception as exc:
                # Fall through to the in-process counter, but say so: a silently
                # dropped increment is a brute-force attempt that never counted,
                # and nothing else in the path would reveal it.
                SECURITY_EVENTS.labels(reason="admin_lockout_store_down").inc()
                logger.warning(
                    "Redis failure while recording an admin auth failure (%s) — "
                    "counting in process memory instead",
                    type(exc).__name__,
                )

        # Fallback. Each entry is ``(count, deadline)``: while below the
        # threshold the deadline closes the failure window (same semantics as
        # the Redis key's TTL), once at/over it the deadline ends the lock.
        # Past its deadline an entry is dead: counting restarts from zero, so
        # a lock that has expired is not re-armed by a single later typo, and
        # every such entry is evictable.
        now = time.time()
        count, deadline = self._lockout_fallback.get(identifier, (0, 0.0))
        if now >= deadline:
            count, deadline = 0, now + self._LOCKOUT_WINDOW_SECONDS
        count += 1
        if count >= self._LOCKOUT_MAX_FAILURES:
            deadline = now + self._LOCKOUT_DURATION_SECONDS
        self._lockout_fallback[identifier] = (count, deadline)
        # Bound the map while Redis is down: an address-rotating client
        # otherwise grows it forever. Dead entries go first; if live ones
        # alone exceed the ceiling, the oldest insertions are dropped.
        if len(self._lockout_fallback) > self._LOCKOUT_FALLBACK_MAX_ENTRIES:
            live = {k: v for k, v in self._lockout_fallback.items() if v[1] > now}
            while len(live) > self._LOCKOUT_FALLBACK_MAX_ENTRIES:
                live.pop(next(iter(live)))
            self._lockout_fallback.clear()
            self._lockout_fallback.update(live)

    async def _record_failure_atomic(self, redis_client: Any, key: str) -> int:
        """Run :data:`_RECORD_FAILURE_LUA` for ``key`` and return the new count.

        The script handle is registered lazily on first use (the mixin has no
        ``__init__``) and cached on the instance; ``register_script`` returns a
        wrapper that sends ``EVALSHA`` and falls back to ``EVAL`` when the
        server has not seen the script yet. A client without
        ``register_script`` (a bare test double) gets a plain ``EVAL``.
        """
        args = (
            self._LOCKOUT_WINDOW_SECONDS,
            self._LOCKOUT_DURATION_SECONDS,
            self._LOCKOUT_MAX_FAILURES,
        )
        register = getattr(redis_client, "register_script", None)
        if register is None:
            return int(await redis_client.eval(_RECORD_FAILURE_LUA, 1, key, *args))
        script = getattr(self, "_lockout_script", None)
        if (
            script is None
            or getattr(self, "_lockout_script_client", None) is not redis_client
        ):
            script = register(_RECORD_FAILURE_LUA)
            self._lockout_script = script
            self._lockout_script_client = redis_client
        return int(await script(keys=[key], args=list(args)))

    async def clear_admin_failures(
        self, identifier: str, *, known_clean: bool = False
    ) -> None:
        """Clear failure counter after a successful admin login.

        Args:
            identifier: Lockout key — the client **IP**.
            known_clean: The caller just read the shared counter and it was
                absent (:meth:`check_admin_lockout` returned ``0``), so there
                is nothing to delete and the round trip is skipped. The
                process-local counter is cleared regardless.
        """
        key = f"{self.rate_limiter._prefix}admin_lockout:{identifier}"
        self._lockout_fallback.pop(identifier, None)
        redis_client = self.rate_limiter._redis
        if redis_client and not known_clean:
            try:
                await redis_client.delete(key)
            except Exception:
                # The in-process counter is already cleared; the shared one
                # expires on its own TTL. Identifier omitted (user/IP).
                logger.warning(
                    "Failed to clear the shared admin lockout counter", exc_info=True
                )


__all__ = ["LOCKED_DETAIL", "AdminLockoutMixin"]
