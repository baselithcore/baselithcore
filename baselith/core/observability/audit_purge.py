"""Receipts for retention purges: how a crashed purge differs from a deletion.

The keyed checkpoint (:mod:`baselith.core.observability.audit_checkpoint`) is
published *after* the chain commits. When a purge commits but its checkpoint
update is lost, the chain's oldest records are gone and the checkpoint still
lists them, which is exactly what an attacker who deletes the oldest records
leaves behind. The two must not look alike: the first is a crash, the second is
the tampering the checkpoint exists to catch.

What tells them apart is evidence the purge itself leaves **in the chain
database, in the same transaction as its ``DELETE``**: a receipt naming where the
chain started before, where it starts now, how many records went and the
``prev_hash`` the new oldest record carries, authenticated like the chain
(HMAC-SHA256 under ``AUDIT_CHAIN_HMAC_KEY``, plain SHA-256 without). It commits
with the deletion or not at all, so a crash cannot separate them, and without the
key nobody can write one.

A receipt excuses one thing: the oldest records between two sequence numbers.
:func:`purge_explains` follows receipts from the checkpoint's oldest record to the
chain's, and accepts only when their removal counts add up to exactly what is
missing and the last one names the record the chain now starts with. A raw
deletion has no receipt; a receipt for an earlier purge names a different
boundary; an edited receipt fails its tag.

**What this does not defend.** An unkeyed chain: anyone who can write the file
can compute the tag, as they can every other digest in it. A purge that removed
*every* record and lost its checkpoint update: nothing is left to anchor a receipt
to, and the result is indistinguishable from a wiped table, so it is reported as
one. Delete the ``.checkpoint`` file once you have confirmed it was a purge.
"""

from __future__ import annotations

import hmac
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass

from baselith.core.observability.audit_digest import keyed_digest
from baselith.core.observability.logging import get_logger

logger = get_logger(__name__)

__all__ = [
    "PURGE_SCHEMA",
    "PurgeReceipt",
    "load_purge_receipts",
    "purge_explains",
    "record_purge",
]

#: Created next to ``audit_log`` in the chain database. One small row per purge
#: that removed anything; nothing ever reads one except a verification.
PURGE_SCHEMA = """
CREATE TABLE IF NOT EXISTS audit_purge (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    from_seq  INTEGER NOT NULL,
    boundary  INTEGER NOT NULL,
    removed   INTEGER NOT NULL,
    anchor    TEXT    NOT NULL,
    mac       TEXT    NOT NULL
);
"""


def _tag(
    from_seq: int, boundary: int, removed: int, anchor: str, key: bytes | None
) -> str:
    # The label keeps a receipt's tag from ever being offered as a chain digest
    # or a checkpoint tag, and the other way round.
    message = f"audit-purge/v1|{from_seq}|{boundary}|{removed}|{anchor}".encode()
    return keyed_digest(message, key)


@dataclass(frozen=True, slots=True)
class PurgeReceipt:
    """One retention purge, as the chain database recorded it.

    Attributes:
        from_seq: Oldest sequence number the checkpoint listed before the purge.
        boundary: Oldest surviving sequence number after it.
        removed: Records the purge deleted.
        anchor: The ``prev_hash`` stored on the ``boundary`` record.
        mac: Tag over the four fields above.
    """

    from_seq: int
    boundary: int
    removed: int
    anchor: str
    mac: str

    @classmethod
    def issue(
        cls, from_seq: int, boundary: int, removed: int, anchor: str, key: bytes | None
    ) -> PurgeReceipt:
        """A receipt for the purge described, tagged under ``key``."""
        return cls(
            from_seq,
            boundary,
            removed,
            anchor,
            _tag(from_seq, boundary, removed, anchor, key),
        )

    def authentic(self, key: bytes | None) -> bool:
        """Whether the tag matches the fields under ``key``."""
        expected = _tag(self.from_seq, self.boundary, self.removed, self.anchor, key)
        return hmac.compare_digest(expected, self.mac)


def record_purge(conn: sqlite3.Connection, receipt: PurgeReceipt) -> None:
    """Write ``receipt`` inside the transaction that holds the purge's ``DELETE``."""
    conn.execute(
        "INSERT INTO audit_purge (from_seq, boundary, removed, anchor, mac) "
        "VALUES (?, ?, ?, ?, ?)",
        (
            receipt.from_seq,
            receipt.boundary,
            receipt.removed,
            receipt.anchor,
            receipt.mac,
        ),
    )


def load_purge_receipts(conn: sqlite3.Connection) -> list[PurgeReceipt]:
    """Every receipt in the chain database, oldest first.

    A database no sink has opened yet has no such table; that is "no receipts",
    not an error.
    """
    try:
        rows = conn.execute(
            "SELECT from_seq, boundary, removed, anchor, mac FROM audit_purge "
            "ORDER BY id"
        ).fetchall()
    except sqlite3.OperationalError:
        logger.debug("The audit database has no purge receipts table", exc_info=True)
        return []
    return [
        PurgeReceipt(int(r[0]), int(r[1]), int(r[2]), str(r[3]), str(r[4]))
        for r in rows
    ]


def purge_explains(
    receipts: Iterable[PurgeReceipt],
    key: bytes | None,
    *,
    from_seq: int,
    to_seq: int,
    removed: int,
    anchor: str,
) -> bool:
    """Whether authentic receipts account for the chain now starting at ``to_seq``.

    Args:
        receipts: What :func:`load_purge_receipts` returned.
        key: The chain's HMAC key, or ``None`` for the unkeyed chain.
        from_seq: The oldest sequence number the checkpoint recorded.
        to_seq: The oldest sequence number the chain holds now.
        removed: How many records are missing between the two.
        anchor: The ``prev_hash`` of the chain's oldest record.

    Returns:
        ``True`` only for an unbroken run of authentic receipts from ``from_seq``
        to ``to_seq`` whose removal counts sum to ``removed`` and whose last one
        names ``anchor``. Anything short of that is ``False``: when in doubt, the
        caller reports truncation.
    """
    by_start = {r.from_seq: r for r in receipts}
    position, total = from_seq, 0
    last: PurgeReceipt | None = None
    for _ in range(len(by_start)):
        if position >= to_seq:
            break
        step = by_start.get(position)
        if (
            step is None
            or step.boundary <= position
            or step.boundary > to_seq
            or not step.authentic(key)
        ):
            return False
        total += step.removed
        position, last = step.boundary, step
    return (
        last is not None
        and position == to_seq
        and total == removed
        and hmac.compare_digest(last.anchor, anchor)
    )
