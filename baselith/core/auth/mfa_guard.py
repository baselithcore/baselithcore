"""Replay and brute-force guards for TOTP verification.

RFC 6238 §5.2 requires the verifier to reject a second use of the same OTP:
an accepted code stays valid for the whole acceptance window (period ±
``valid_window`` steps, ~90 s at the defaults), so without tracking the
consumed counter an observed/phished code can be replayed after the victim
logged in. RFC 4226 §7.3 likewise requires throttling to keep a 6-digit space
from being brute-forced online.

Two implementations of the :class:`TOTPGuard` protocol:

* :class:`InMemoryTOTPGuard` guards a single process. Its tables are bounded,
  and the bound is enforced by **refusing**, never by forgetting: an entry that
  is still inside its validity window is not evicted to make room, because a
  flood of other identities would otherwise be a way to reset a victim's
  lockout or re-open the code they just used.
* :class:`RedisTOTPGuard` shares the same state across workers and replicas
  (``SET NX EX`` per ``(identity, step)``, a per-identity high-water mark, and
  a fixed-window failure counter), so a code observed on one worker cannot be
  replayed on another. :func:`build_default_totp_guard` picks it when the
  deployment's cache backend is Redis, exactly as the A2A nonce ledger and the
  AP2 replay guard do, and degrades to the in-memory guard for a call Redis
  cannot answer.
"""

from __future__ import annotations

import math
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from typing import Any, Protocol, runtime_checkable

from baselith.core.observability.logging import get_logger
from baselith.core.security.replay_ledger import (
    DegradeNotice,
    key_for,
    shared_redis_client,
)

logger = get_logger(__name__)

#: Slack added to the acceptance window when sizing how long a consumed counter
#: is remembered, for clock drift between the verifier and its callers.
_RETENTION_MARGIN_SECONDS = 30
_SATURATION_WARNING_INTERVAL_S = 60.0


@runtime_checkable
class TOTPGuard(Protocol):
    """Contract for TOTP replay/brute-force guards.

    All methods key on ``identity`` — an opaque stable identifier for the
    enrolled principal (user id, admin account name, …).
    """

    def allow_attempt(self, identity: str) -> bool:
        """Return ``False`` while the identity is locked out from attempts."""
        ...

    def record_failure(self, identity: str) -> None:
        """Register a failed code attempt for the identity."""
        ...

    def consume(self, identity: str, counter: int) -> bool:
        """Atomically consume a matched time-step counter.

        Returns ``False`` when the counter (or a later one) was already
        consumed — i.e. the presented code is a replay.
        """
        ...


def retention_seconds_for(period: int, valid_window: int) -> float:
    """How long a consumed counter must be remembered.

    A code for step ``c`` verifies while the server's step is within
    ``valid_window`` of it, and the last counter accepted can itself be
    ``valid_window`` ahead of the server's step, so a replay stays possible for
    up to ``(2 * valid_window + 1)`` periods. Forgetting sooner re-opens it.
    """
    return float((2 * valid_window + 1) * period + _RETENTION_MARGIN_SECONDS)


class InMemoryTOTPGuard:
    """Single-process :class:`TOTPGuard`, bounded without ever forgetting.

    Replay: keeps the highest accepted counter per identity and accepts only
    strictly greater counters — a re-presented (or older in-window) code is
    rejected even though its HMAC still matches. An entry is kept for
    ``retention_seconds``, after which no code it could still refuse is valid
    anyway.

    Brute force: a fixed window of failed attempts per identity; once
    ``max_failures`` accumulate within ``lockout_seconds``, further attempts
    are refused until the window expires. A successful verification clears
    the failure state.

    Bounds: each table holds at most ``max_identities`` *live* entries; expired
    ones are swept first. When both are live and full:

    * a **new** identity's :meth:`consume` is refused (its single use cannot be
      remembered, and an unrememberable acceptance is a replay waiting to
      happen);
    * a **new** identity's failures share one overflow bucket allowing
      ``max_failures`` per window across all of them, so a flood of throwaway
      identities cannot be used to guess someone else's code unthrottled.

    Identities already tracked are never affected. Not shared across processes —
    use :class:`RedisTOTPGuard` for multi-instance deployments.

    Args:
        max_failures: Failed attempts allowed per window.
        lockout_seconds: Length of the failure window.
        max_identities: Live entries per table.
        retention_seconds: How long a consumed counter is remembered. Size it
            with :func:`retention_seconds_for` if the provider uses anything
            but the default period and window.
        clock: Monotonic time source (injectable for tests).
    """

    def __init__(
        self,
        *,
        max_failures: int = 5,
        lockout_seconds: float = 300.0,
        max_identities: int = 10_000,
        retention_seconds: float = 300.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if max_failures <= 0:
            raise ValueError("max_failures must be positive.")
        if lockout_seconds <= 0:
            raise ValueError("lockout_seconds must be positive.")
        if max_identities <= 0:
            raise ValueError("max_identities must be positive.")
        if retention_seconds <= 0:
            raise ValueError("retention_seconds must be positive.")
        self._max_failures = max_failures
        self._lockout_seconds = lockout_seconds
        self._max_identities = max_identities
        self._retention_seconds = retention_seconds
        self._clock = clock
        self._lock = threading.Lock()
        # identity -> (highest accepted counter, remembered-until). Insertion
        # order is expiry order: every write re-appends with a later deadline.
        self._last_counter: OrderedDict[str, tuple[int, float]] = OrderedDict()
        # identity -> (window_start, failures_in_window). Insertion order is
        # window-start order: an increment keeps its position, a new window is
        # appended.
        self._failures: OrderedDict[str, tuple[float, int]] = OrderedDict()
        # Shared (window_start, failures) of identities that did not fit.
        self._overflow: tuple[float, int] | None = None
        self._last_saturation_warning = -_SATURATION_WARNING_INTERVAL_S

    # -- helpers (call with the lock held) ---------------------------------- #

    def _sweep(self, now: float) -> None:
        """Drop every entry whose window has elapsed (front of each table)."""
        while self._last_counter:
            _, (_, until) = next(iter(self._last_counter.items()))
            if until > now:
                break
            self._last_counter.popitem(last=False)
        while self._failures:
            _, (started, _) = next(iter(self._failures.items()))
            if now - started < self._lockout_seconds:
                break
            self._failures.popitem(last=False)

    def _warn_saturated(self, table: str, now: float) -> None:
        if now - self._last_saturation_warning < _SATURATION_WARNING_INTERVAL_S:
            return
        self._last_saturation_warning = now
        logger.warning(
            "totp_guard_saturated",
            table=table,
            max_identities=self._max_identities,
            hint=(
                "every slot holds an identity still inside its window; new "
                "identities are refused rather than an active one forgotten. "
                "Use the Redis-backed guard (CACHE_BACKEND=redis) at this scale."
            ),
        )

    def _overflow_failures(self, now: float) -> int:
        if self._overflow is None or now - self._overflow[0] >= self._lockout_seconds:
            return 0
        return self._overflow[1]

    # -- TOTPGuard ---------------------------------------------------------- #

    def allow_attempt(self, identity: str) -> bool:
        """Return ``False`` while the identity is locked out."""
        now = self._clock()
        with self._lock:
            entry = self._failures.get(identity)
            if entry is not None:
                if now - entry[0] >= self._lockout_seconds:
                    # Window elapsed — reset lazily.
                    del self._failures[identity]
                    return True
                return entry[1] < self._max_failures
            if len(self._failures) < self._max_identities:
                return True
            self._sweep(now)
            if len(self._failures) < self._max_identities:
                return True
            return self._overflow_failures(now) < self._max_failures

    def record_failure(self, identity: str) -> None:
        """Count a failed attempt inside the current fixed window."""
        now = self._clock()
        with self._lock:
            entry = self._failures.get(identity)
            if entry is not None and now - entry[0] < self._lockout_seconds:
                # Same window: the position (window-start order) is unchanged.
                self._failures[identity] = (entry[0], entry[1] + 1)
                return
            if entry is not None:
                del self._failures[identity]
            if len(self._failures) >= self._max_identities:
                self._sweep(now)
            if len(self._failures) >= self._max_identities:
                started = self._overflow[0] if self._overflow else now
                if self._overflow is None or now - started >= self._lockout_seconds:
                    self._overflow = (now, 1)
                else:
                    self._overflow = (started, self._overflow[1] + 1)
                self._warn_saturated("failures", now)
                return
            self._failures[identity] = (now, 1)

    def consume(self, identity: str, counter: int) -> bool:
        """Accept ``counter`` only if strictly newer than the last accepted."""
        now = self._clock()
        with self._lock:
            entry = self._last_counter.get(identity)
            if entry is not None and entry[1] > now:
                if counter <= entry[0]:
                    return False
            elif len(self._last_counter) >= self._max_identities:
                self._sweep(now)
                if (
                    identity not in self._last_counter
                    and len(self._last_counter) >= self._max_identities
                ):
                    self._warn_saturated("consumed_counters", now)
                    return False
            self._last_counter.pop(identity, None)
            self._last_counter[identity] = (counter, now + self._retention_seconds)
            # Success clears the brute-force window.
            self._failures.pop(identity, None)
            return True


class RedisTOTPGuard:
    """:class:`TOTPGuard` whose state lives in Redis, shared by every worker.

    * **Replay:** ``SET NX EX`` on ``(identity, step)`` makes each step single
      use across the fleet, and a per-identity high-water mark rejects a code
      older than one already consumed (the in-memory guard's strictly-newer
      rule). The two together are atomic per step and monotonic in sequence.
    * **Brute force:** a fixed-window counter per identity.

    Identities and counters are hashed into the key (see
    :func:`~baselith.core.security.replay_ledger.key_for`).

    A call Redis cannot answer is answered by ``fallback`` — the in-memory
    guard — and a rate-limited warning says so: the per-process protection the
    deployment had before is the floor, and a cache outage does not become a
    login outage.

    Args:
        client: A **synchronous** Redis client.
        fallback: The guard used while Redis cannot answer.
        max_failures: Failed attempts allowed per window.
        lockout_seconds: Length of the failure window.
        retention_seconds: How long a consumed step is remembered.
    """

    def __init__(
        self,
        client: Any,
        *,
        fallback: TOTPGuard | None = None,
        max_failures: int = 5,
        lockout_seconds: float = 300.0,
        retention_seconds: float = 300.0,
    ) -> None:
        if max_failures <= 0:
            raise ValueError("max_failures must be positive.")
        if lockout_seconds <= 0:
            raise ValueError("lockout_seconds must be positive.")
        if retention_seconds <= 0:
            raise ValueError("retention_seconds must be positive.")
        self._client = client
        self._max_failures = max_failures
        self._lockout = math.ceil(lockout_seconds)
        self._retention = math.ceil(retention_seconds)
        self._fallback: TOTPGuard = fallback or InMemoryTOTPGuard(
            max_failures=max_failures,
            lockout_seconds=lockout_seconds,
            retention_seconds=retention_seconds,
        )
        self._degraded = DegradeNotice("TOTP guard")

    def allow_attempt(self, identity: str) -> bool:
        """Return ``False`` while the identity is locked out."""
        try:
            raw = self._client.get(key_for("totp-fail", identity))
            return int(raw or 0) < self._max_failures
        except Exception as exc:
            self._degraded(exc)
            return self._fallback.allow_attempt(identity)

    def record_failure(self, identity: str) -> None:
        """Count a failed attempt inside the current fixed window."""
        key = key_for("totp-fail", identity)
        try:
            # Create-with-TTL first, so the INCR below can never leave a
            # counter that outlives its window (a permanent lockout).
            self._client.set(key, 0, nx=True, ex=self._lockout)
            if int(self._client.incr(key)) == 1:
                # The key expired between the two calls and INCR re-created it
                # without a TTL.
                self._client.expire(key, self._lockout)
        except Exception as exc:
            self._degraded(exc)
            self._fallback.record_failure(identity)

    def consume(self, identity: str, counter: int) -> bool:
        """Accept ``counter`` once, and only if newer than any accepted."""
        try:
            if not self._client.set(
                key_for("totp-used", identity, str(counter)),
                b"1",
                nx=True,
                ex=self._retention,
            ):
                return False  # this exact step was already used
            high_key = key_for("totp-high", identity)
            high = self._client.get(high_key)
            if high is not None and int(high) > counter:
                return False  # an older code than one already consumed
            self._client.set(high_key, max(counter, int(high or 0)), ex=self._retention)
            self._client.delete(key_for("totp-fail", identity))
            return True
        except Exception as exc:
            self._degraded(exc)
            return self._fallback.consume(identity, counter)


def build_default_totp_guard(*, period: int = 30, valid_window: int = 1) -> TOTPGuard:
    """The strongest guard the deployment supports.

    :class:`RedisTOTPGuard` when ``CACHE_BACKEND=redis`` (state shared across
    workers and replicas), otherwise :class:`InMemoryTOTPGuard`. Either way the
    consumed-counter memory is sized for ``period`` and ``valid_window``.
    """
    retention = retention_seconds_for(period, valid_window)
    memory = InMemoryTOTPGuard(retention_seconds=retention)
    client = shared_redis_client()
    if client is None:
        return memory
    return RedisTOTPGuard(client, fallback=memory, retention_seconds=retention)


__all__ = [
    "InMemoryTOTPGuard",
    "RedisTOTPGuard",
    "TOTPGuard",
    "build_default_totp_guard",
    "retention_seconds_for",
]
