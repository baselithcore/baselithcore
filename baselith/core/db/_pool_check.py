"""Skip the pool's liveness probe for a connection that was in use moments ago.

``DB_POOL_CHECK`` makes the pool run a probe (``conn.execute("")``, one round
trip) on every checkout, so a database restart or failover is found by the pool
instead of by the first query of each pooled connection. On a busy service that is
one extra round trip per checkout, for connections that were used milliseconds
ago and are overwhelmingly fine.

:class:`RecentUseCheck` wraps the probe: a connection that answered it less than
``skip_seconds`` ago is trusted; anything older is probed again. A connection is so
probed at most once per window, however many checkouts it serves. The cost of the
shortcut is bounded by ``skip_seconds``: a connection that died in that window fails
its first query instead of the probe. The default is one second; with
``skip_seconds == 0`` nothing here is installed and every checkout is probed.

The wrapper needs nothing from the pool but ``check``. In particular it installs no
``reset`` hook: with one, psycopg returns a connection through a worker task of the
event loop that opened the pool, and once that loop has ended (a job calling
``asyncio.run`` twice) the connection never comes back.
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from typing import Any
from weakref import WeakKeyDictionary

__all__ = ["RecentUseCheck"]


class RecentUseCheck:
    """A liveness probe that trusts connections it verified within ``skip_seconds``.

    Args:
        probe: The pool's own probe (``ConnectionPool.check_connection`` or its
            async twin).
        skip_seconds: How recent the last successful probe must be to skip this one.
        clock: Monotonic clock (tests).
    """

    def __init__(
        self,
        probe: Callable[[Any], Any],
        skip_seconds: float,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._probe = probe
        self._skip = skip_seconds
        self._clock = clock
        self._verified: WeakKeyDictionary[Any, float] = WeakKeyDictionary()
        #: Probes skipped and run; read by tests and metrics.
        self.skipped = 0
        self.probed = 0

    def _recent(self, connection: Any) -> bool:
        verified = self._verified.get(connection)
        return verified is not None and (self._clock() - verified) < self._skip

    def check(self, connection: Any) -> None:
        """Probe ``connection`` unless it answered a probe moments ago."""
        if self._recent(connection):
            self.skipped += 1
            return
        self.probed += 1
        self._probe(connection)
        self._verified[connection] = self._clock()

    async def acheck(self, connection: Any) -> None:
        """Async form of :meth:`check`."""
        if self._recent(connection):
            self.skipped += 1
            return
        self.probed += 1
        result = self._probe(connection)
        if isinstance(result, Awaitable):
            await result
        self._verified[connection] = self._clock()
