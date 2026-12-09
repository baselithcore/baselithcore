"""A few seconds of memory for a token that just verified.

Verifying a federated token costs a signing-key lookup (a worker-thread hop), a
signature check and a read of the revocation store. A client that sends the same
token on every request pays that on every request. :class:`VerifiedTokenCache`
remembers the verdict for at most ``AUTH_REVOCATION_CACHE_SECONDS`` and never
past the token's own ``exp``, which makes that window the longest a revocation
made on *another* worker can go unnoticed.

What it will not do, by construction:

* remember a failure: only a fully verified token is stored, so a store outage or
  a rejected token is re-judged on the next request;
* outlive a local revocation: :meth:`clear` and :meth:`discard` evict at once, and
  a verification that was already in flight when one ran is not stored
  afterwards (:meth:`begin` / the ``began`` argument of :meth:`put`);
* grow without bound: the oldest entries go first once the cap is reached.

The key is a digest of the token, never the token.
"""

from __future__ import annotations

import time
from collections import OrderedDict
from collections.abc import Callable

from baselith.core.auth.types import AuthUser

#: Entries kept. A burst of distinct valid tokens within the window is bounded.
MAX_ENTRIES = 8192


class VerifiedTokenCache:
    """Short-lived, bounded memory of verified tokens.

    Args:
        seconds: Longest an entry is served; ``0`` or less disables the cache.
        max_entries: Cap on live entries (oldest evicted first).
        clock: Monotonic clock, injectable for tests.
        wall_clock: Wall clock compared with the token's ``exp``.
    """

    def __init__(
        self,
        seconds: float,
        *,
        max_entries: int = MAX_ENTRIES,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        self._seconds = seconds
        self._max_entries = max_entries
        self._clock = clock
        self._wall_clock = wall_clock
        self._entries: OrderedDict[str, tuple[AuthUser, float]] = OrderedDict()
        self._generation = 0

    def __len__(self) -> int:
        return len(self._entries)

    def get(self, digest: str) -> AuthUser | None:
        """The remembered user for ``digest``, or ``None`` (miss or expired)."""
        entry = self._entries.get(digest)
        if entry is None:
            return None
        user, deadline = entry
        if deadline > self._clock():
            self._entries.move_to_end(digest)
            return user
        del self._entries[digest]
        return None

    def begin(self) -> int:
        """Mark the start of a verification; pass the result to :meth:`put`."""
        return self._generation

    def put(self, digest: str, user: AuthUser, exp: float, began: int) -> None:
        """Remember a fully verified token until the window or ``exp`` ends.

        Not stored when the cache is off, the token is about to expire, or a
        revocation was recorded since ``began``.
        """
        if self._seconds <= 0 or began != self._generation:
            return
        ttl = min(self._seconds, float(exp) - self._wall_clock())
        if ttl <= 0:
            return
        self._entries[digest] = (user, self._clock() + ttl)
        self._entries.move_to_end(digest)
        while len(self._entries) > self._max_entries:
            self._entries.popitem(last=False)

    def discard(self, digest: str) -> None:
        """Forget one token (a local revocation of exactly that token)."""
        self._generation += 1
        self._entries.pop(digest, None)

    def clear(self) -> None:
        """Forget every token (a local revocation that names a user, not a token)."""
        self._generation += 1
        self._entries.clear()


__all__ = ["MAX_ENTRIES", "VerifiedTokenCache"]
