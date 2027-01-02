"""Time limit set for a dependency, as opposed to a deadline of the caller.

``asyncio`` delivers both the same way: the awaiting code sees a
``CancelledError`` and cannot tell a provider that took too long from a client
that disconnected. The circuit breaker has to: the first is evidence against
the dependency, the second says nothing about it. Wrapping the call in
:func:`dependency_timeout` declares the limit to be the dependency's.

The limit is on silence. Code that reads a streamed answer reports what
arrives (:func:`restart_dependency_timeout`) and, once the caller has received
part of the answer, ends the limit (:func:`lift_dependency_timeout`), so a
dependency that is producing is never cut off. Both do nothing outside a limit.
"""

from __future__ import annotations

import asyncio
import math
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass

__all__ = [
    "dependency_timed_out",
    "dependency_timeout",
    "lift_dependency_timeout",
    "restart_dependency_timeout",
]


@dataclass(frozen=True, slots=True)
class _Limit:
    timer: asyncio.Timeout
    seconds: float | None
    counts: bool
    #: Loop time a restart cannot pass.
    latest: float


_limits: ContextVar[tuple[_Limit, ...]] = ContextVar("dependency_timeouts", default=())


@asynccontextmanager
async def dependency_timeout(
    seconds: float | None, *, counts: bool = True, at_most: float | None = None
) -> AsyncIterator[None]:
    """Bound the enclosed call; running over is the dependency's failure.

    Behaves as :func:`asyncio.timeout`. In addition, a
    :class:`~baselith.core.resilience.circuit_breaker.CircuitBreaker` guarding
    the enclosed call records a failure when this limit cuts it off. Use plain
    ``asyncio.timeout`` for a deadline of the caller.

    Args:
        seconds: The limit, or ``None`` for no limit.
        counts: Whether running over is evidence against the dependency. False
            when it was given less time than it can be expected to need.
        at_most: Seconds the block may take in all, restarts included.
            ``None`` lets a dependency that keeps producing run on.

    Raises:
        TimeoutError: The limit expired before the block finished.
    """
    latest = math.inf
    if at_most is not None:
        latest = asyncio.get_running_loop().time() + at_most
    async with asyncio.timeout(seconds) as timer:
        limit = _Limit(timer, seconds, counts, latest)
        token = _limits.set((*_limits.get(), limit))
        try:
            yield
        finally:
            _limits.reset(token)


def dependency_timed_out() -> bool:
    """Whether a cancellation seen here comes from a dependency's own limit."""
    return any(limit.counts and limit.timer.expired() for limit in _limits.get())


def restart_dependency_timeout() -> None:
    """The dependency sent something: count its silence from now."""
    for limit in _limits.get():
        if limit.timer.when() is not None and not limit.timer.expired():
            restarted = asyncio.get_running_loop().time() + (limit.seconds or 0.0)
            limit.timer.reschedule(min(restarted, limit.latest))


def lift_dependency_timeout() -> None:
    """The caller holds part of the answer: let the dependency finish it."""
    for limit in _limits.get():
        if not limit.timer.expired():
            limit.timer.reschedule(None)
