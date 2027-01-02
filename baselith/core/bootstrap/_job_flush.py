"""How long the process of a job may wait for its telemetry to leave.

A collector that answers takes what a job recorded in a few milliseconds. One that
is down used to keep every job's process, and so the worker, for the whole of
:data:`FLUSH_TIMEOUT_S`: an outage of the monitoring slowed the queue down.

So the worker remembers. After a flush that did not finish, the jobs that follow
wait :data:`FLUSH_TIMEOUT_DOWN_S` at most. Each of them still tries, so the first one
to find the collector back puts things as they were. One job in
:data:`FULL_RETRY_AFTER_S` seconds gets the full time again: a collector that is back
but slow would otherwise never be seen.

What is remembered lives in memory shared with the jobs' processes, which are forked
from the worker and have no other way to tell it anything.
"""

from __future__ import annotations

import mmap
import struct
import time

__all__ = [
    "FLUSH_TIMEOUT_DOWN_S",
    "FLUSH_TIMEOUT_S",
    "FULL_RETRY_AFTER_S",
    "FlushMemory",
]

#: Longest a job's process waits for its last audit records and spans to leave.
FLUSH_TIMEOUT_S = 3.0
#: The same wait for spans, while the collector is known not to answer.
FLUSH_TIMEOUT_DOWN_S = 0.5
#: How often one job waits the full time all the same.
FULL_RETRY_AFTER_S = 60.0

_MOMENT = struct.Struct("d")


class FlushMemory:
    """What the last jobs of one worker found when they flushed.

    Created in the worker, before it forks. One job runs at a time in a worker, so
    nothing here needs a lock.
    """

    def __init__(self) -> None:
        self._shared = mmap.mmap(-1, _MOMENT.size)

    @property
    def _next_full_wait(self) -> float:
        """When a job waits the full time again; 0 while the collector answers."""
        moment: float = _MOMENT.unpack_from(self._shared)[0]
        return moment

    @_next_full_wait.setter
    def _next_full_wait(self, moment: float) -> None:
        _MOMENT.pack_into(self._shared, 0, moment)

    def timeout(self, full: float = FLUSH_TIMEOUT_S) -> float:
        """Seconds the job that is ending may wait for its spans to leave."""
        due = self._next_full_wait
        if due and time.monotonic() < due:
            return min(full, FLUSH_TIMEOUT_DOWN_S)
        return full

    def record(self, *, finished: bool, waited: float) -> None:
        """Remember how a flush went.

        Args:
            finished: Whether it ended within the time it was given.
            waited: That time. A short wait that was not enough says nothing new, so
                it does not put off the next full one.
        """
        if finished:
            self._next_full_wait = 0.0
        elif waited > FLUSH_TIMEOUT_DOWN_S or not self._next_full_wait:
            self._next_full_wait = time.monotonic() + FULL_RETRY_AFTER_S
