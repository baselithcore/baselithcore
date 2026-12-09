"""A bounded cache of scan verdicts, keyed by what was scanned and by the policy.

The indirect-injection scan is a pure function of the text and of the pattern
set, and the same text is scanned again and again: a tool called twice in a
loop, the same document retrieved for two questions, one MCP payload re-read by
a retry, a skill body on every turn. The verdict (suspicious or not, and the
findings) is a few hundred bytes; the scan is milliseconds.

* The key is the SHA-256 of the text plus a **policy signature**: the source and
  flags of every pattern the verdict depends on and the limits that bound it.
  A changed pattern set therefore never answers from an old verdict, and no
  entry has to be invalidated by hand.
* The cache is **bounded** (least recently used out) and **thread-safe** (the
  scanner is reached from worker threads as well as the loop).
* Only a verdict is stored, never the text, and what is returned is a copy: a
  caller that edits its result cannot change what the next caller reads.
* A text shorter than :data:`MIN_CACHED_CHARS` is not cached: hashing it costs
  about what scanning it does, and short strings churn the cache.
"""

from __future__ import annotations

import hashlib
import threading
from collections import OrderedDict
from collections.abc import Hashable
from typing import Final

__all__ = ["MAX_ENTRIES", "MIN_CACHED_CHARS", "VerdictCache", "digest_of"]

#: Verdicts kept (each is a few hundred bytes at most).
MAX_ENTRIES: Final = 4096
#: A text shorter than this is scanned each time.
MIN_CACHED_CHARS: Final = 64


def digest_of(text: str) -> bytes:
    """SHA-256 of ``text`` (lone surrogates included, as the scanner accepts them)."""
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).digest()


class VerdictCache[V]:
    """Least-recently-used map from ``(text digest, policy)`` to a verdict.

    Args:
        max_entries: Verdicts to keep.
    """

    def __init__(self, max_entries: int = MAX_ENTRIES) -> None:
        self._max = max(1, max_entries)
        self._entries: OrderedDict[tuple[bytes, Hashable], V] = OrderedDict()
        self._lock = threading.Lock()

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

    def get(self, digest: bytes, policy: Hashable) -> V | None:
        """The verdict for this text under this policy, if one is held."""
        key = (digest, policy)
        with self._lock:
            verdict = self._entries.get(key)
            if verdict is not None:
                self._entries.move_to_end(key)
            return verdict

    def put(self, digest: bytes, policy: Hashable, verdict: V) -> None:
        """Remember a verdict, evicting the least recently used when full."""
        key = (digest, policy)
        with self._lock:
            self._entries[key] = verdict
            self._entries.move_to_end(key)
            while len(self._entries) > self._max:
                self._entries.popitem(last=False)

    def clear(self) -> None:
        """Forget every verdict."""
        with self._lock:
            self._entries.clear()
