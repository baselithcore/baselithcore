"""Fan-out of independent units that never outlive the call that started them.

``asyncio.gather(*coroutines)`` has two properties a durable runtime cannot
afford. When one unit fails, ``gather`` re-raises at once and **leaves the
others running**: the caller reports a failed run while its siblings keep
calling tools, spending budget and writing checkpoint steps nobody is
waiting for. And it has no notion of a *pause*: a unit that stops because a
person has to approve something is not a failure, and the siblings already in
flight must not be killed halfway through a step (the step would be unrecorded
and run again on resume) nor must new ones be started.

:func:`run_fanout` runs the units concurrently (optionally bounded) and:

* on the first **failure**, cancels every other unit and *awaits* them before
  re-raising, so nothing is running when the caller sees the error;
* on a **pause** (an exception type named in ``drain``), lets the units in
  flight finish, starts none of the queued ones, then raises the pause of the
  first unit (in submission order) that paused. A unit made of several steps
  checks :class:`Halt` between steps and stops there.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

__all__ = ["FanoutHalted", "Halt", "run_fanout"]


class FanoutHalted(Exception):
    """A unit stopped between steps because the fan-out it belongs to paused.

    Not an error: it is how a unit says "I did not start the next step". It
    only ever surfaces next to the pause that caused it, which is what the
    caller of :func:`run_fanout` receives.
    """


class Halt:
    """A cooperative stop flag, chained to the flag of an enclosing fan-out.

    Attributes:
        parent: The enclosing fan-out's flag, or ``None``.
    """

    __slots__ = ("_set", "parent")

    def __init__(self, parent: Halt | None = None) -> None:
        self._set = False
        self.parent = parent

    def set(self) -> None:
        """Ask every unit that checks this flag to stop at its next step."""
        self._set = True

    def is_set(self) -> bool:
        """Whether this fan-out, or one enclosing it, has paused."""
        node: Halt | None = self
        while node is not None:
            if node._set:
                return True
            node = node.parent
        return False


class _Skipped:
    """Marker result of a unit that never started because the fan-out paused."""


_SKIPPED = _Skipped()


async def _settle(tasks: Sequence[asyncio.Future[Any]]) -> None:
    """Cancel what is still running and wait until everything is done."""
    for task in tasks:
        if not task.done():
            task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


async def run_fanout[T](
    factories: Sequence[Callable[[Halt], Awaitable[T]]],
    *,
    limit: int | None = None,
    drain: tuple[type[BaseException], ...] = (),
    parent: Halt | None = None,
) -> list[T]:
    """Run the units concurrently and return their results in order.

    Units are started in submission order, so work that draws something
    (a replay cursor, a step occurrence) before its first ``await`` draws it
    in a deterministic order.

    Args:
        factories: One callable per unit; each receives this fan-out's
            :class:`Halt` and returns the awaitable doing the work.
        limit: At most this many units run at once (``None``: all).
        drain: Exception types that mean "pause", not "fail".
        parent: The enclosing fan-out's flag, so a unit nested in another
            fan-out stops when that one pauses.

    Returns:
        Each unit's result, in submission order.

    Raises:
        Exception: The first failure, after every sibling was cancelled and
            awaited.
        BaseException: The pause (one of ``drain``) of the first unit that
            paused, after every unit in flight finished.
        FanoutHalted: ``parent`` paused before a unit began.
    """
    if not factories:
        return []
    halt = Halt(parent)
    gate = asyncio.Semaphore(limit) if limit is not None and limit > 0 else None
    drained: tuple[type[BaseException], ...] = (*drain, FanoutHalted)

    async def _run(factory: Callable[[Halt], Awaitable[T]]) -> T | _Skipped:
        if halt.is_set():
            return _SKIPPED
        try:
            return await factory(halt)
        except drained:
            # Before the unit gives its slot back: a queued unit that wakes up
            # on that slot must already see the pause.
            halt.set()
            raise

    async def _job(factory: Callable[[Halt], Awaitable[T]]) -> T | _Skipped:
        if gate is None:
            return await _run(factory)
        async with gate:
            return await _run(factory)

    tasks = [asyncio.ensure_future(_job(factory)) for factory in factories]
    try:
        pending: set[asyncio.Future[T | _Skipped]] = set(tasks)
        while pending:
            done, pending = await asyncio.wait(
                pending, return_when=asyncio.FIRST_EXCEPTION
            )
            for task in tasks:
                if task not in done:
                    continue
                if task.cancelled():
                    raise asyncio.CancelledError
                error = task.exception()
                if error is None:
                    continue
                if isinstance(error, drained):
                    halt.set()
                    continue
                raise error
    except BaseException:
        await _settle(tasks)
        raise

    results: list[T] = []
    pauses: list[BaseException] = []
    skipped = False
    for task in tasks:
        error = task.exception()
        if error is not None:
            pauses.append(error)
            continue
        value = task.result()
        if isinstance(value, _Skipped):
            skipped = True
        else:
            results.append(value)
    if pauses:
        # The first real pause; ``FanoutHalted`` only when nothing else paused.
        raise next((e for e in pauses if not isinstance(e, FanoutHalted)), pauses[0])
    if skipped:
        raise FanoutHalted
    return results
