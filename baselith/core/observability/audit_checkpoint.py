"""A keyed checkpoint beside the audit chain: what the trail *should* hold.

A hash chain proves the records that are *there* link to each other. It cannot
prove none are missing from the end: the newest rows can be deleted, or the whole
table wiped, and what remains still verifies, because every link points
backwards. This module keeps the other half of the evidence in a **second file**
next to the chain (``<audit db>.checkpoint``, mode ``0600``, one row)::

    count      records the chain held after the last recorded change
    min_seq    sequence number of the oldest surviving record
    max_seq    sequence number of the newest record
    head_hash  that record's ``entry_hash``
    mac        HMAC-SHA256 over the four fields under ``AUDIT_CHAIN_HMAC_KEY``
               (a plain SHA-256 when no key is configured, like the chain)

:func:`baselith.core.observability.audit_verify.walk_chain` compares the chain
against it, so a chain shorter than the checkpoint says, an oldest record gone
outside a retention purge, a wiped table or an older copy of the database put
back all fail verification with the two sets of numbers.

**Ordering.** Writers take this file's write lock *first*, then the chain's, and
update the checkpoint only after the chain's commit. A crash between the two
(or a checkpoint write that fails, or a power cut that costs this file's last
``synchronous=NORMAL`` commit) leaves the chain **ahead** of the checkpoint; it
can never leave the checkpoint ahead, so a crash is not mistaken for truncation.
A retention purge rewrites ``count`` and ``min_seq`` in the same locked section,
which is why a legitimate purge does not look like tampering.

**Recovery.** The next writer does not extend the stale numbers: inside the same
locked section it re-derives the checkpoint from the chain
(:meth:`ChainCheckpointer.reconcile`) and moves it forward, as does a successful
verification. It does so only when the stored checkpoint is a verifiable *prefix*
of the chain: the record at its ``max_seq`` carries the recorded head, the count
from its ``min_seq`` is what it recorded, and every newer record links back to
that head. A chain whose oldest records are gone is accepted only with the
authenticated receipt the purge left in the chain database
(:mod:`baselith.core.observability.audit_purge`); a raw deletion has none. Any
other disagreement leaves the stored numbers alone, for the verification to report.

**What this does not defend.** It is protection against casual truncation and
against restoring an old backup over a live trail. An attacker who can write
both files *and* knows the key can rewrite both consistently; one who can write
both files and the chain is unkeyed needs no key at all. Neither file is a
substitute for shipping :meth:`SQLiteAuditSink.head_hash` to storage the host
cannot write to.

A database that predates the checkpoint has none: the first append, or the first
successful verification, writes one from the chain as it stands. Whatever was
removed before that moment is unknowable.
"""

from __future__ import annotations

import hmac
import os
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from baselith.core.observability.audit_digest import GENESIS_HASH, keyed_digest
from baselith.core.observability.audit_purge import (
    load_purge_receipts,
    purge_explains,
)
from baselith.core.observability.logging import get_logger

logger = get_logger(__name__)

__all__ = [
    "CHECKPOINT_SUFFIX",
    "AuditCheckpointStore",
    "ChainCheckpoint",
    "ChainCheckpointer",
    "WriteTransaction",
    "checkpoint_mac",
]

#: Appended to the chain database's file name.
CHECKPOINT_SUFFIX = ".checkpoint"

# Other processes append too: wait for their (single-row) write lock.
_BUSY_TIMEOUT_MS = 10_000

_SCHEMA = """
CREATE TABLE IF NOT EXISTS chain_checkpoint (
    id        INTEGER PRIMARY KEY CHECK (id = 1),
    count     INTEGER NOT NULL,
    min_seq   INTEGER NOT NULL,
    max_seq   INTEGER NOT NULL,
    head_hash TEXT    NOT NULL,
    mac       TEXT    NOT NULL
);
"""


@dataclass(frozen=True, slots=True)
class ChainCheckpoint:
    """What the chain held after its last recorded change.

    The all-zero default is the empty chain: no record, ``head_hash`` the
    genesis value the first record will link to.
    """

    count: int = 0
    min_seq: int = 0
    max_seq: int = 0
    head_hash: str = GENESIS_HASH

    def after_append(self, seq: int, entry_hash: str) -> ChainCheckpoint:
        """The state once record ``seq`` (with ``entry_hash``) was appended."""
        return ChainCheckpoint(
            count=self.count + 1,
            min_seq=self.min_seq if self.count else seq,
            max_seq=seq,
            head_hash=entry_hash,
        )

    def after_purge(self, removed: int, boundary: int | None) -> ChainCheckpoint:
        """The state once a retention purge removed ``removed`` oldest records.

        Args:
            removed: Rows deleted.
            boundary: Sequence number of the oldest survivor, or ``None`` when
                the whole trail went (the chain is then empty again).
        """
        if boundary is None:
            return ChainCheckpoint()
        return ChainCheckpoint(
            count=max(self.count - removed, 0),
            min_seq=boundary,
            max_seq=self.max_seq,
            head_hash=self.head_hash,
        )

    def to_dict(self) -> dict[str, Any]:
        """The numbers as reported by ``verify_chain``."""
        return {
            "count": self.count,
            "min_seq": self.min_seq,
            "max_seq": self.max_seq,
            "head_hash": self.head_hash,
        }


def checkpoint_mac(checkpoint: ChainCheckpoint, key: bytes | None) -> str:
    """Authentication tag of ``checkpoint``: HMAC-SHA256 under ``key``, else SHA-256.

    The label separates it from a chain digest, so a chain record's hash can
    never be offered as a checkpoint tag or the other way round.
    """
    message = (
        f"audit-checkpoint/v1|{checkpoint.count}|{checkpoint.min_seq}|"
        f"{checkpoint.max_seq}|{checkpoint.head_hash}"
    ).encode()
    return keyed_digest(message, key)


class AuditCheckpointStore:
    """The one-row checkpoint file. Not thread-safe: the sink's lock guards it.

    Writers bracket their work with :meth:`begin` and :meth:`commit` /
    :meth:`rollback`; the sink calls :meth:`begin` *before* it opens its own
    write transaction, which is the lock order that keeps two processes from
    deadlocking.
    """

    def __init__(self, path: str | Path, key: bytes | None) -> None:
        self._path = Path(path)
        self._key = key
        self._conn = sqlite3.connect(
            str(self._path), check_same_thread=False, isolation_level=None
        )
        self._conn.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS};")
        # WAL + NORMAL: a commit is a log append, not an fsync. A power cut can
        # cost the last checkpoint update, which leaves the chain ahead of it —
        # the state verification already accepts — while the chain's own FULL
        # synchronous mode keeps the evidence itself durable.
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA synchronous=NORMAL;")
        self._conn.executescript(_SCHEMA)
        # Same privacy as the chain: the file names user-visible sequence
        # numbers and a head hash. WAL side files inherit this mode.
        os.chmod(self._path, 0o600)

    @property
    def path(self) -> Path:
        """The checkpoint file."""
        return self._path

    def begin(self) -> None:
        """Take the write lock (waiting for other processes)."""
        self._conn.execute("BEGIN IMMEDIATE")

    def commit(self) -> None:
        """Publish what :meth:`store` wrote."""
        self._conn.execute("COMMIT")

    def rollback(self) -> None:
        """Release the lock without publishing. Safe with no transaction open."""
        if self._conn.in_transaction:
            self._conn.execute("ROLLBACK")

    def load(self) -> tuple[ChainCheckpoint | None, bool]:
        """Read the stored checkpoint.

        Returns:
            ``(checkpoint, authentic)``: ``(None, True)`` when none was ever
            written, otherwise the stored numbers and whether their tag matches
            under the current key. A checkpoint that is not authentic must not
            be trusted *or* overwritten: it is evidence.
        """
        row = self._conn.execute(
            "SELECT count, min_seq, max_seq, head_hash, mac FROM chain_checkpoint "
            "WHERE id = 1"
        ).fetchone()
        if row is None:
            return None, True
        checkpoint = ChainCheckpoint(
            count=int(row[0]),
            min_seq=int(row[1]),
            max_seq=int(row[2]),
            head_hash=str(row[3]),
        )
        authentic = hmac.compare_digest(
            checkpoint_mac(checkpoint, self._key), str(row[4])
        )
        return checkpoint, authentic

    def store(self, checkpoint: ChainCheckpoint) -> None:
        """Replace the stored checkpoint (inside :meth:`begin` / :meth:`commit`)."""
        self._conn.execute(
            "INSERT OR REPLACE INTO chain_checkpoint "
            "(id, count, min_seq, max_seq, head_hash, mac) VALUES (1, ?, ?, ?, ?, ?)",
            (
                checkpoint.count,
                checkpoint.min_seq,
                checkpoint.max_seq,
                checkpoint.head_hash,
                checkpoint_mac(checkpoint, self._key),
            ),
        )

    def seed_if_absent(self, verified: ChainCheckpoint) -> None:
        """Write the first checkpoint of a database that predates them.

        Records what a verification just walked, and only if no append wrote
        one in the meantime. Never raises: a verdict is not lost to a seed
        that could not be written.
        """
        self.replace_if_unchanged(None, verified)

    def replace_if_unchanged(
        self, previous: ChainCheckpoint | None, verified: ChainCheckpoint
    ) -> None:
        """Move the checkpoint to what a verification walked, if nothing else did.

        Compare-and-set under the write lock: ``verified`` is stored only while
        the checkpoint still holds ``previous`` (``None``: still none) and still
        passes its tag. A writer that published in between wins, and a checkpoint
        kept as evidence is never overwritten. Never raises: a verdict is not
        lost to an update that could not be written.
        """
        self.begin()
        try:
            stored, authentic = self.load()
            if stored != previous or not authentic:
                self.rollback()
                return
            self.store(verified)
            self.commit()
        except sqlite3.Error:
            logger.error("audit_checkpoint_advance_failed", exc_info=True)
            self.rollback()

    def close(self) -> None:
        """Close the connection. Never raises."""
        try:
            self._conn.close()
        except sqlite3.Error:  # close must never raise
            logger.debug("Audit checkpoint connection close failed", exc_info=True)


@dataclass(slots=True)
class WriteTransaction:
    """One chain write, as seen by the checkpoint.

    Attributes:
        before: The checkpoint this write extends: the stored one brought up to
            the chain (:meth:`ChainCheckpointer.reconcile`), or the chain's own
            state for a database that predates checkpoints. ``None`` when
            there is nothing to maintain (no chain, or a stored checkpoint that
            fails its tag, which is kept as evidence and not overwritten).
        after: What the checkpoint becomes; the caller sets it once the chain
            change is made. ``None`` leaves the checkpoint as it was.
    """

    before: ChainCheckpoint | None
    after: ChainCheckpoint | None = None


class ChainCheckpointer:
    """Orders the checkpoint's lock around the chain's own write transaction.

    The caller holds the sink's in-process lock; this class owns the *file*
    locks, in the one order that cannot deadlock two processes: checkpoint file
    first, chain database second, chain commit before checkpoint commit.
    """

    def __init__(
        self,
        conn: sqlite3.Connection,
        store: AuditCheckpointStore | None,
        head_hash: Callable[[], str],
        key: bytes | None = None,
    ) -> None:
        """Bind the chain's write connection and (optionally) its checkpoint.

        Args:
            conn: The chain database's writer connection (``sqlite3.Row`` rows).
            store: The checkpoint file, or ``None`` for an unchained trail.
            head_hash: Reads the chain head; called inside the chain's lock.
            key: The chain's HMAC key, which authenticates purge receipts.
        """
        self._conn = conn
        self._store = store
        self._head_hash = head_hash
        self._key = key
        self._warned = False

    @property
    def store(self) -> AuditCheckpointStore | None:
        """The checkpoint file, when the trail is chained."""
        return self._store

    @contextmanager
    def transaction(self) -> Iterator[WriteTransaction]:
        """Hold both locks around a chain write and publish the checkpoint after it.

        Yields:
            The transaction. Set ``after`` before leaving the block.

        Raises:
            Whatever the block raises, after both transactions are rolled back.
            A checkpoint that cannot be written *after* the chain committed is
            logged, not raised: the record is stored, and the chain being ahead
            of the checkpoint is a state verification accepts.
        """
        store = self._store
        if store is not None:
            store.begin()
        try:
            # Write lock before any read: other processes wait for COMMIT.
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                txn = WriteTransaction(before=self._extendable())
                yield txn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            self._conn.execute("COMMIT")
        except BaseException:
            if store is not None:
                store.rollback()
            raise
        self._publish(txn.after)

    def _extendable(self) -> ChainCheckpoint | None:
        if self._store is None:
            return None
        stored, authentic = self._store.load()
        if not authentic:
            if not self._warned:
                self._warned = True
                logger.error(
                    "audit_checkpoint_not_authentic: the checkpoint at %s fails its "
                    "tag (edited, or written under another AUDIT_CHAIN_HMAC_KEY); "
                    "it is kept as evidence and no longer updated.",
                    self._store.path,
                )
            return None
        return self.observed_state() if stored is None else self.reconcile(stored)

    def reconcile(self, stored: ChainCheckpoint) -> ChainCheckpoint:
        """``stored`` brought up to a chain that is ahead of it (inside both locks).

        Extending ``stored`` as it was would carry a lost update forward for
        good: the count one short, "truncated" from then on.

        Returns:
            The state ``stored`` is a verified prefix of, or ``stored`` itself
            when it already matches *or when the chain contradicts it*: those
            numbers stay as evidence for the next verification to report.
        """
        # Two scalar subqueries, one seek each: SQLite answers a lone MIN or
        # MAX from the end of the key, and reads every row when asked for both
        # in one aggregate. This runs on every group commit.
        bounds = self._conn.execute(
            "SELECT (SELECT MIN(seq) FROM audit_log) AS lo, "
            "(SELECT MAX(seq) FROM audit_log) AS hi"
        ).fetchone()
        if bounds["hi"] is None:
            return stored
        lo, hi = int(bounds["lo"]), int(bounds["hi"])
        kept = 0
        if stored.count:
            at_head = self._conn.execute(
                "SELECT entry_hash FROM audit_log WHERE seq = ?", (stored.max_seq,)
            ).fetchone()
            if at_head is None or not hmac.compare_digest(
                str(at_head["entry_hash"]), stored.head_hash
            ):
                return stored  # not a prefix of this chain: a deletion or a rewrite
            if (lo, hi) == (stored.min_seq, stored.max_seq):
                return stored  # in step: the ordinary append reads nothing more
            kept = int(
                self._conn.execute(
                    "SELECT COUNT(*) FROM audit_log WHERE seq BETWEEN ? AND ?",
                    (lo, stored.max_seq),
                ).fetchone()[0]
            )
            if not self._oldest_accounted_for(stored, lo, stored.count - kept):
                return stored
        newer = self._linked_tail(stored)
        if newer is None:
            return stored
        extra, head = newer
        return ChainCheckpoint(
            count=kept + extra, min_seq=lo, max_seq=hi, head_hash=head
        )

    def _oldest_accounted_for(
        self, stored: ChainCheckpoint, lo: int, missing: int
    ) -> bool:
        """The chain starts at ``lo`` and lacks ``missing`` records the checkpoint lists."""
        if lo == stored.min_seq:
            return missing == 0
        if lo < stored.min_seq or missing <= 0:
            return False
        anchor = self._conn.execute(
            "SELECT prev_hash FROM audit_log WHERE seq = ?", (lo,)
        ).fetchone()
        return anchor is not None and purge_explains(
            load_purge_receipts(self._conn),
            self._key,
            from_seq=stored.min_seq,
            to_seq=lo,
            removed=missing,
            anchor=str(anchor["prev_hash"]),
        )

    def _linked_tail(self, stored: ChainCheckpoint) -> tuple[int, str] | None:
        """``(records, head)`` after ``stored``, or ``None`` unless they link back to it.

        Links only: the digests are the verification's job.
        """
        expected, extra = stored.head_hash, 0
        newer = self._conn.execute(
            "SELECT prev_hash, entry_hash FROM audit_log WHERE seq > ? ORDER BY seq",
            (stored.max_seq,),
        )
        for row in newer:
            if str(row["prev_hash"]) != expected:
                return None
            expected, extra = str(row["entry_hash"]), extra + 1
        return extra, expected

    def observed_state(self) -> ChainCheckpoint:
        """What the chain holds right now (the baseline for an older database)."""
        row = self._conn.execute(
            "SELECT COUNT(*) AS n, MIN(seq) AS lo, MAX(seq) AS hi FROM audit_log"
        ).fetchone()
        if not int(row["n"]):
            return ChainCheckpoint()
        return ChainCheckpoint(
            count=int(row["n"]),
            min_seq=int(row["lo"]),
            max_seq=int(row["hi"]),
            head_hash=self._head_hash(),
        )

    def _publish(self, new: ChainCheckpoint | None) -> None:
        store = self._store
        if store is None:
            return
        try:
            if new is None:
                store.rollback()
                return
            store.store(new)
            store.commit()
        except sqlite3.Error:
            logger.error("audit_checkpoint_update_failed", exc_info=True)
            store.rollback()
