"""Retention of the durable audit chain: purging its expired prefix.

Split out of :mod:`baselith.core.observability.audit_chain` for the module size
cap and mixed into :class:`~baselith.core.observability.audit_chain.SQLiteAuditSink`;
the chain, its checkpoint and its purge receipts are described there.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from threading import RLock

from baselith.core.observability.audit_checkpoint import ChainCheckpointer
from baselith.core.observability.audit_purge import PurgeReceipt, record_purge

__all__ = ["ChainRetention"]


class ChainRetention:
    """Mixin: ``purge_older_than`` for the SQLite audit sink."""

    _lock: RLock
    _conn: sqlite3.Connection
    _checkpointer: ChainCheckpointer
    _hmac_key: bytes | None

    def purge_older_than(self, days: int) -> int:
        """Delete the expired *prefix* of the chain; returns how many were removed.

        The chain links by ``seq``, but timestamps are not monotonic in ``seq``:
        an event is stamped before its worker wins the write lock, and worker
        clocks drift. Deleting ``WHERE timestamp < cutoff`` could therefore
        remove a link from the middle of the chain, which ``verify_chain``
        would report as tampering forever after. Only the contiguous run of
        rows *below the first unexpired one* is removed; an expired row that
        follows a fresh one is retained until the prefix catches up (kept
        longer, never shorter, than the horizon). Boundary read and delete run
        in one ``BEGIN IMMEDIATE`` transaction, so a concurrent append cannot
        slip between them.

        ``days <= 0`` is a no-op (retain forever). Never call this with a
        horizon below the statutory floor for a deployment in scope of the AI
        Act — see :data:`baselith.core.config.audit.MIN_RETENTION_DAYS`.
        """
        if days <= 0:
            return 0
        cutoff = (datetime.now(UTC) - timedelta(days=days)).isoformat()
        with self._lock, self._checkpointer.transaction() as txn:
            row = self._conn.execute(
                "SELECT MIN(seq) AS boundary FROM audit_log WHERE timestamp >= ?",
                (cutoff,),
            ).fetchone()
            boundary = row["boundary"] if row is not None else None
            if boundary is None:
                # Every surviving record is expired: the whole trail goes.
                cur = self._conn.execute("DELETE FROM audit_log")
            else:
                cur = self._conn.execute(
                    "DELETE FROM audit_log WHERE seq < ?", (int(boundary),)
                )
            removed = max(cur.rowcount, 0)
            # Nothing removed: the checkpoint already says what the chain holds.
            if txn.before is not None and removed:
                txn.after = txn.before.after_purge(
                    removed, None if boundary is None else int(boundary)
                )
                if boundary is not None:
                    self._write_purge_receipt(
                        txn.before.min_seq, int(boundary), removed
                    )
            return removed

    def _write_purge_receipt(self, from_seq: int, boundary: int, removed: int) -> None:
        """Leave the evidence that this purge, not a deletion, moved the chain's start.

        Written inside the purge's own transaction, so it commits with the
        ``DELETE`` or not at all. A purge that took *every* record has no
        surviving record to anchor one to and leaves none.
        """
        row = self._conn.execute(
            "SELECT prev_hash FROM audit_log WHERE seq = ?", (boundary,)
        ).fetchone()
        if row is not None:
            receipt = PurgeReceipt.issue(
                from_seq, boundary, removed, str(row["prev_hash"]), self._hmac_key
            )
            record_purge(self._conn, receipt)
