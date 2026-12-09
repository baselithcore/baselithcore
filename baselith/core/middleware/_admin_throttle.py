"""A global soft ceiling on admin Basic-auth failures.

The admin lockout (:mod:`baselith.core.middleware._admin_lockout`) counts failures
**per source**: five wrong guesses from an address lock that address for 15
minutes. A guesser with many addresses never meets it. Every address is a fresh
budget, so the guess rate scales with the number of addresses and nothing bounds
the total.

:class:`AdminGlobalThrottle` adds the bound that is missing. Every *failed*
verification, from any source, is charged to one shared window; a correct
credential is never charged. Once the window holds more than
``ceiling`` failures (the per-source threshold times :data:`GLOBAL_FAILURE_FACTOR`)
the throttle trips for one window, and while it is tripped:

* a source that **authenticated as admin within** :data:`KNOWN_SOURCE_TTL_SECONDS`
  is untouched: it keeps being verified under its own per-source budget, so the
  real operator's console, polls and scrapes carry on through an attack;
* every other source is answered with the lockout's own ``429``, **before** its
  credential is looked at, so the refusal reveals nothing about the guess and
  costs nothing to give.

What this protects: the distributed guesser's total rate, which falls from
"per-source budget times addresses" to about ``ceiling`` per window. What it does
not: a guesser who shares an address with the operator (that is the per-source
lock's business), a password weak enough to fall within ``ceiling`` guesses a
minute (use ``ADMIN_PASS_HASHED`` and a long secret), or the API-key and bearer
paths, which never come here. Its cost is that, while it is tripped, an
operator signing in from an address that has never succeeded before is told to
try again later. State is the rate limiter's (Redis, shared across replicas;
the per-process window when Redis is down), plus a small per-process memory of
known sources; the ceiling is "soft" because the trip is decided on the
limiter's sliding estimate.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any

from baselith.core.middleware._quiet_log import warn_at_most_once_a_minute
from baselith.core.middleware._security_metrics import SECURITY_EVENTS
from baselith.core.observability.logging import get_logger

if TYPE_CHECKING:
    from baselith.core.middleware.rate_limiter import RateLimiter

logger = get_logger(__name__)

#: The global ceiling is the per-source failure threshold times this. Derived,
#: not configured: an operator who sized the per-source lockout sized this too.
GLOBAL_FAILURE_FACTOR = 10

#: How long a source stays "known" after it last authenticated as admin.
KNOWN_SOURCE_TTL_SECONDS = 12 * 3600

#: Known sources kept in this process. Past it the oldest are forgotten (the
#: shared copy in Redis, when there is one, is not).
KNOWN_SOURCES_MAX = 1024

_WINDOW_KEY = "admin_fail_all"
_TRIPPED_KEY = "admin_global_throttle"
_KNOWN_KEY = "admin_known_source:"


def _present(answer: Any) -> bool:
    """A Redis ``EXISTS`` answer, read strictly: only a positive integer counts."""
    return isinstance(answer, int) and not isinstance(answer, bool) and answer > 0


class AdminGlobalThrottle:
    """Shared failure window plus the memory of sources known to be the operator.

    One instance lives on each ``SecurityManager`` (created on first use by
    :class:`~baselith.core.middleware._admin_lockout.AdminLockoutMixin`). The
    limiter is passed to each call, so a swapped limiter (a test, a reload) is
    always the one in force.

    Args:
        ceiling: Failures allowed per window across all sources.
        window_seconds: The window the ceiling is counted in (the lockout's
            failure window).
    """

    def __init__(self, *, ceiling: int, window_seconds: int) -> None:
        self.ceiling = ceiling
        self.window_seconds = window_seconds
        self._tripped_until = 0.0
        self._known: dict[str, float] = {}

    @staticmethod
    def tripped_key(limiter: RateLimiter) -> str:
        """The shared key whose presence means "the ceiling is tripped"."""
        return f"{limiter._prefix}{_TRIPPED_KEY}"

    async def tripped(
        self, limiter: RateLimiter, *, shared: bool | None = None
    ) -> bool:
        """Whether the ceiling is currently exceeded (this process or any replica).

        Args:
            limiter: The rate limiter holding the shared state.
            shared: The shared answer when the caller already read it together
                with other keys (:meth:`tripped_key`): ``True`` when the key
                exists, ``False`` when it does not or could not be read. ``None``
                (default) reads it here.
        """
        if time.monotonic() < self._tripped_until:
            return True
        if shared is not None:
            return shared
        redis = limiter._redis
        if redis is None:
            return False
        try:
            return _present(await redis.exists(self.tripped_key(limiter)))
        except Exception as exc:
            self._outage("read the throttle", exc)
            return False

    async def record_failure(self, limiter: RateLimiter) -> bool:
        """Charge one failed verification; trip the throttle when over the ceiling.

        Args:
            limiter: The rate limiter holding the shared window.

        Returns:
            ``True`` when this failure left the window over the ceiling.
        """
        if await limiter.charge(_WINDOW_KEY, self.ceiling, self.window_seconds):
            return False
        already = time.monotonic() < self._tripped_until
        self._tripped_until = time.monotonic() + self.window_seconds
        if limiter._redis is not None:
            try:
                await limiter._redis.set(
                    f"{limiter._prefix}{_TRIPPED_KEY}",
                    "1",
                    ex=self.window_seconds,
                    nx=True,
                )
            except Exception as exc:
                self._outage("share the throttle", exc)
        if not already:
            SECURITY_EVENTS.labels(reason="admin_global_ceiling").inc()
            logger.error(
                "Admin Basic-auth failures exceeded %d in %ds across all sources: "
                "sources that have not signed in as admin recently are refused "
                "for the next %ds. Distributed password guessing is the "
                "likely cause.",
                self.ceiling,
                self.window_seconds,
                self.window_seconds,
            )
        return True

    async def is_known(self, limiter: RateLimiter, source: str) -> bool:
        """Whether ``source`` authenticated as admin within the known-source TTL."""
        expiry = self._known.get(source)
        if expiry is not None:
            if expiry > time.monotonic():
                return True
            self._known.pop(source, None)
        redis = limiter._redis
        if redis is None:
            return False
        try:
            return _present(
                await redis.exists(f"{limiter._prefix}{_KNOWN_KEY}{source}")
            )
        except Exception as exc:
            self._outage("read the known sources", exc)
            return False

    async def remember(self, limiter: RateLimiter, source: str) -> None:
        """Record that ``source`` just authenticated as admin.

        Cheap on the hot path: a source already known with most of its TTL left
        is not written again.
        """
        now = time.monotonic()
        expiry = self._known.get(source)
        if expiry is not None and expiry - now > KNOWN_SOURCE_TTL_SECONDS / 2:
            return
        self._known.pop(source, None)
        self._known[source] = now + KNOWN_SOURCE_TTL_SECONDS
        while len(self._known) > KNOWN_SOURCES_MAX:
            self._known.pop(next(iter(self._known)))
        if limiter._redis is None:
            return
        try:
            await limiter._redis.set(
                f"{limiter._prefix}{_KNOWN_KEY}{source}",
                "1",
                ex=KNOWN_SOURCE_TTL_SECONDS,
            )
        except Exception as exc:
            self._outage("record the known source", exc)

    @staticmethod
    def _outage(what: str, exc: Exception) -> None:
        """Say, at most once a minute, that the shared store failed us."""
        warn_at_most_once_a_minute(
            logger,
            "admin_throttle.redis",
            "Redis failure while trying to %s for the admin failure ceiling "
            "(%s); using this process's memory",
            what,
            type(exc).__name__,
        )


__all__ = [
    "GLOBAL_FAILURE_FACTOR",
    "KNOWN_SOURCES_MAX",
    "KNOWN_SOURCE_TTL_SECONDS",
    "AdminGlobalThrottle",
]
