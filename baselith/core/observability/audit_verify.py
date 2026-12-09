"""Walking the audit chain, and making that walk cheap to ask for.

Split out of :mod:`baselith.core.observability.audit_chain` (module size cap).
:func:`walk_chain` recomputes every link and then holds the result against the
keyed checkpoint of :mod:`baselith.core.observability.audit_checkpoint`;
:class:`VerificationCache` makes concurrent and repeated verifications of an
unchanged trail cost one walk.

**Why a cache, and why it cannot hide an edit.** ``GET /compliance/audit/verify``
re-hashes the whole trail, so a handful of concurrent calls was a handful of
concurrent full scans. The verdict is now reused while the trail's *state key*
is unchanged. The key is the head hash and row count **plus the size and
modification time of the database files**: an in-place edit to a middle row
changes neither head nor count, but it does touch the file, so it is not served
from a cache that predates it. A hard time limit bounds the reuse regardless.
"""

from __future__ import annotations

import hmac
import json
import sqlite3
import threading
import time
from collections.abc import Callable, Hashable, Iterable, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

from baselith.core.observability._audit_models import (
    AUDIT_COLUMNS,
    ChainVerification,
    _ChainedRow,
)
from baselith.core.observability.audit_checkpoint import (
    AuditCheckpointStore,
    ChainCheckpoint,
)
from baselith.core.observability.audit_digest import GENESIS_HASH, compute_entry_hash
from baselith.core.observability.audit_purge import (
    PurgeReceipt,
    load_purge_receipts,
    purge_explains,
)

__all__ = [
    "ChainVerifier",
    "VerificationCache",
    "chained_row",
    "file_signature",
    "walk_chain",
]

_CHECKPOINT_NOT_AUTHENTIC = (
    "the audit checkpoint fails its tag (edited, or written under another "
    "AUDIT_CHAIN_HMAC_KEY): the trail cannot be shown complete"
)

#: Upper bound on how long a verdict is reused, whatever the state key says.
CACHE_TTL_SECONDS = 30.0


def chained_row(row: sqlite3.Row) -> _ChainedRow:
    """Rebuild the exact payload that was hashed at write time."""
    payload = {
        "event_id": row["event_id"],
        "timestamp": row["timestamp"],
        "event_type": row["event_type"],
        "user_id": row["user_id"],
        "tenant_id": row["tenant_id"],
        "session_id": row["session_id"],
        "resource": row["resource"],
        "action": row["action"],
        "details": json.loads(row["details"]),
        "success": bool(row["success"]),
        "ip_address": row["ip_address"],
    }
    return _ChainedRow(
        seq=int(row["seq"]),
        payload=payload,
        prev_hash=str(row["prev_hash"]),
        entry_hash=str(row["entry_hash"]),
    )


def walk_chain(
    rows: Iterable[sqlite3.Row],
    key: bytes | None,
    checkpoint: ChainCheckpoint | None = None,
    checkpoint_problem: str | None = None,
    purges: Sequence[PurgeReceipt] = (),
) -> ChainVerification:
    """Walk ``rows`` oldest first, report the first broken link, then compare.

    The earliest surviving row's ``prev_hash`` is the anchor: a retention purge
    legitimately removes older links and must not read as tampering. What the
    anchor cannot tell is whether *more* was removed than a purge accounts for,
    which is the checkpoint's job.

    Args:
        rows: ``audit_log`` rows in ``seq`` order.
        key: The chain's HMAC key, or ``None`` for the unkeyed chain.
        checkpoint: What the chain should hold, when one is recorded.
        checkpoint_problem: Set when the stored checkpoint failed its tag; the
            chain's links are still walked, and the verdict then fails with it.
        purges: The purge receipts of the chain database. They excuse a chain
            that starts later than the checkpoint says, and only when they
            account for exactly the records missing there.

    Returns:
        The verification outcome. ``checkpoint`` and ``observed`` are filled in
        whenever a checkpoint exists, so the two sets of numbers sit side by side.
    """
    anchor: str | None = None
    expected_prev = head = ""
    checked = 0
    first_seq = last_seq = 0
    up_to_checkpoint = 0
    hash_at_checkpoint: str | None = None
    for row in rows:
        chained = chained_row(row)
        if anchor is None:
            anchor = expected_prev = head = chained.prev_hash
            first_seq = chained.seq
        if chained.prev_hash != expected_prev:
            return ChainVerification(
                ok=False,
                checked=checked,
                broken_at=chained.seq,
                reason="prev_hash does not match the preceding entry_hash",
                anchor_hash=anchor,
                head_hash=head,
            )
        recomputed = compute_entry_hash(chained.prev_hash, chained.payload, key)
        if not hmac.compare_digest(recomputed, chained.entry_hash):
            return ChainVerification(
                ok=False,
                checked=checked,
                broken_at=chained.seq,
                reason=(
                    "record content does not match its stored entry_hash "
                    "(tampering, or the chain was written under a "
                    "different AUDIT_CHAIN_HMAC_KEY)"
                ),
                anchor_hash=anchor,
                head_hash=head,
            )
        expected_prev = head = chained.entry_hash
        last_seq = chained.seq
        checked += 1
        if checkpoint is not None and chained.seq <= checkpoint.max_seq:
            up_to_checkpoint += 1
            if chained.seq == checkpoint.max_seq:
                hash_at_checkpoint = chained.entry_hash

    base = (
        ChainVerification(ok=True, checked=0)
        if anchor is None
        else ChainVerification(
            ok=True, checked=checked, anchor_hash=anchor, head_hash=head
        )
    )
    observed = ChainCheckpoint(
        count=checked,
        min_seq=first_seq,
        max_seq=last_seq,
        head_hash=head if checked else GENESIS_HASH,
    )
    base = replace(base, observed=observed.to_dict())
    if checkpoint_problem is not None:
        return replace(base, ok=False, reason=checkpoint_problem)
    if checkpoint is None:
        return base

    def _purge_accounts_for(removed: int) -> bool:
        return purge_explains(
            purges,
            key,
            from_seq=checkpoint.min_seq,
            to_seq=first_seq,
            removed=removed,
            anchor=anchor or "",
        )

    verdict = _against_checkpoint(
        checkpoint, observed, up_to_checkpoint, hash_at_checkpoint, _purge_accounts_for
    )
    result = replace(base, checkpoint=checkpoint.to_dict())
    if verdict is None:
        return result
    truncated, reason = verdict
    return replace(result, ok=False, truncated=truncated, reason=reason)


def _against_checkpoint(
    expected: ChainCheckpoint,
    observed: ChainCheckpoint,
    up_to_checkpoint: int,
    hash_at_checkpoint: str | None,
    purge_accounts_for: Callable[[int], bool],
) -> tuple[bool, str] | None:
    """``(truncated, reason)`` when the chain contradicts ``expected``, else ``None``.

    A chain *ahead* of the checkpoint (records after ``expected.max_seq``) is
    accepted: it is what a crash between the chain's commit and the
    checkpoint's leaves behind. So is a chain that *starts later* when
    ``purge_accounts_for`` (given how many records are missing) says an
    authentic purge receipt explains exactly that; without a receipt the oldest
    records were deleted, which stays truncation. An empty checkpoint expects
    nothing.
    """
    if expected.count == 0:
        return None
    if observed.count == 0:
        return True, (
            f"the chain is empty but the checkpoint recorded {expected.count} "
            f"record(s) up to seq {expected.max_seq}: the trail was wiped"
        )
    if observed.max_seq < expected.max_seq:
        return True, (
            f"the chain ends at seq {observed.max_seq} ({observed.count} "
            f"record(s)) but the checkpoint recorded seq {expected.max_seq} "
            f"({expected.count} record(s)): the newest records are missing, or "
            "an older copy of the database was restored"
        )
    if hash_at_checkpoint is None or not hmac.compare_digest(
        hash_at_checkpoint, expected.head_hash
    ):
        return False, (
            f"the record at seq {expected.max_seq} is not the head the "
            "checkpoint recorded: the chain was rewritten"
        )
    if up_to_checkpoint == expected.count and observed.min_seq == expected.min_seq:
        return None
    missing = expected.count - up_to_checkpoint
    if (
        observed.min_seq > expected.min_seq
        and missing > 0
        and purge_accounts_for(missing)
    ):
        return None  # a purge committed; its checkpoint update did not
    return True, (
        f"the chain holds {up_to_checkpoint} record(s) from seq "
        f"{observed.min_seq} up to seq {expected.max_seq} but the checkpoint "
        f"recorded {expected.count} from seq {expected.min_seq}: records "
        "were removed outside a retention purge"
    )


class VerificationCache:
    """Single-flight, short-lived cache of the last verification verdict.

    One lock serialises computations, so concurrent callers wait for the walk
    in flight and then read its result instead of each starting their own. A
    verdict is reused only while ``state_key()`` is unchanged and younger than
    :data:`CACHE_TTL_SECONDS`.
    """

    def __init__(self, ttl: float = CACHE_TTL_SECONDS) -> None:
        self._ttl = ttl
        self._lock = threading.Lock()
        self._entry: tuple[Hashable, float, ChainVerification] | None = None

    def get_or_compute(
        self,
        state_key: Callable[[], Hashable],
        compute: Callable[[], ChainVerification],
    ) -> ChainVerification:
        """Return the cached verdict for the current state, or compute it once.

        Args:
            state_key: Cheap description of the trail's present state (read
                inside the lock, so a waiter sees what the leader saw).
            compute: The full verification.
        """
        with self._lock:
            key = state_key()
            now = time.monotonic()
            entry = self._entry
            if entry is not None and entry[0] == key and now - entry[1] < self._ttl:
                return replace(entry[2])
            result = compute()
            # Filed under the key read *before* the walk: a record appended
            # while it ran must not be vouched for by a verdict that never saw
            # it, and the next call will see a different key and walk again.
            self._entry = (key, time.monotonic(), result)
            return replace(result)

    def invalidate(self) -> None:
        """Forget the cached verdict."""
        with self._lock:
            self._entry = None


def file_signature(path: Path) -> tuple[tuple[int, int] | None, ...]:
    """``(mtime_ns, size)`` of a SQLite file and its WAL, ``None`` where absent.

    A committed write to a WAL-mode database lands in the ``-wal`` file first,
    so its signature moves on every write, an in-place edit included.
    """
    out: list[tuple[int, int] | None] = []
    for candidate in (path, path.with_name(path.name + "-wal")):
        try:
            stat = candidate.stat()
            out.append((stat.st_mtime_ns, stat.st_size))
        except OSError:
            out.append(None)
    return tuple(out)


class ChainVerifier:
    """Verify one chain database against its checkpoint, single-flight and cached.

    Takes **no in-process lock**: it reads through connections of its own, so a
    verification never waits for an append in flight on another thread, and an
    append never waits for a walk. The two files' SQLite locks still order it
    against writers in other processes.
    """

    def __init__(
        self,
        *,
        path: Path,
        checkpoint_path: Path,
        key: bytes | None,
        busy_timeout_ms: int,
    ) -> None:
        """Bind to a chain database and its checkpoint file.

        Args:
            path: The chain database file.
            checkpoint_path: Its checkpoint file.
            key: The chain's HMAC key, or ``None``.
            busy_timeout_ms: How long a connection waits for another's lock.
        """
        self._path = path
        self._checkpoint_path = checkpoint_path
        self._key = key
        self._busy_timeout_ms = busy_timeout_ms
        self._cache = VerificationCache()

    def verify(self) -> ChainVerification:
        """The verdict for the trail as it stands (see :class:`VerificationCache`)."""
        return self._cache.get_or_compute(self._state_key, self._verify_now)

    def _reader(self) -> sqlite3.Connection:
        reader = sqlite3.connect(
            f"{self._path.resolve().as_uri()}?mode=ro",
            uri=True,
            timeout=self._busy_timeout_ms / 1000,
        )
        reader.row_factory = sqlite3.Row
        return reader

    def _state_key(self) -> tuple[Any, ...]:
        reader = self._reader()
        try:
            head = reader.execute(
                "SELECT entry_hash FROM audit_log ORDER BY seq DESC LIMIT 1"
            ).fetchone()
            count = reader.execute("SELECT COUNT(*) AS n FROM audit_log").fetchone()
        finally:
            reader.close()
        return (
            head["entry_hash"] if head is not None else None,
            int(count["n"]),
            file_signature(self._path),
            file_signature(self._checkpoint_path),
        )

    @staticmethod
    def _catch_up(
        store: AuditCheckpointStore,
        stored: ChainCheckpoint | None,
        authentic: bool,
        result: ChainVerification,
    ) -> None:
        """Record what a *successful* walk saw, when the checkpoint is missing or behind.

        A database that predates checkpoints gets its first one; a checkpoint a
        crash left behind the chain (or behind a purge) is moved forward, only
        if nobody else has moved it since. A failed verdict writes nothing: the
        stored numbers are the evidence.
        """
        if not (result.ok and authentic and result.observed is not None):
            return
        observed = ChainCheckpoint(**result.observed)
        if stored != observed:
            store.replace_if_unchanged(stored, observed)

    def _verify_now(self) -> ChainVerification:
        # The checkpoint is read, and the chain's read snapshot opened, while the
        # checkpoint file's write lock is held: no append or purge is half done
        # in between, so the pair is consistent. In WAL mode the snapshot then
        # stays put while the walk streams the rows without any lock.
        store = AuditCheckpointStore(self._checkpoint_path, self._key)
        reader = self._reader()
        try:
            store.begin()
            try:
                stored, authentic = store.load()
                rows = reader.execute(
                    f"SELECT {AUDIT_COLUMNS} FROM audit_log ORDER BY seq ASC"  # noqa: S608  # nosec B608 - fixed columns
                )
            finally:
                store.rollback()
            receipts = load_purge_receipts(reader)
            result = walk_chain(
                rows,
                self._key,
                stored if authentic else None,
                None if authentic else _CHECKPOINT_NOT_AUTHENTIC,
                receipts,
            )
            self._catch_up(store, stored, authentic, result)
            return result
        finally:
            reader.close()
            store.close()
