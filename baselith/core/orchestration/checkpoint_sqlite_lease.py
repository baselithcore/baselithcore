"""Lease operations of the SQLite checkpoint store, and how it reads a row.

Split out of :mod:`baselith.core.orchestration.checkpoint_sqlite` for the module
size cap, and mixed into :class:`SQLiteCheckpointStore`. Each statement is one
conditional ``UPDATE``, so of two processes racing on the file exactly one matches.
Expiry is measured on the process clock: an SQLite file belongs to one host.
"""

from __future__ import annotations

import json
import time
from sqlite3 import Connection, Row
from threading import RLock
from typing import Any

from baselith.core.orchestration.checkpoint import Checkpoint
from baselith.core.orchestration.checkpoint_errors import CheckpointLeaseHeldError

__all__ = ["SELECT_ROW", "SQLiteLeaseOps", "row_to_checkpoint"]

SELECT_ROW = (
    "SELECT data, version, owner, lease_expires_at, resume_attempts"
    " FROM checkpoints WHERE run_id = ?"
)


def row_to_checkpoint(row: Row) -> Checkpoint:
    """The JSON document with the authoritative columns laid over it.

    Lease operations update only the columns, so the document's copies of
    ``version`` / ``owner`` / ``lease_expires_at`` / ``resume_attempts`` may lag
    behind.
    """
    data = json.loads(row["data"])
    for column in ("version", "owner", "lease_expires_at", "resume_attempts"):
        data[column] = row[column]
    return Checkpoint.from_dict(data)


class SQLiteLeaseOps:
    """Mixin: claim, renew and release a run's lease."""

    _conn: Connection
    _lock: RLock

    async def _run(self, fn: Any, *args: Any) -> Any:
        raise NotImplementedError  # pragma: no cover - provided by the store

    async def claim(
        self,
        run_id: str,
        owner: str,
        lease_seconds: float,
        *,
        now: float | None = None,
    ) -> Checkpoint | None:
        """Take the run's lease (see ``checkpoint_lease``); None when absent.

        Raises:
            CheckpointLeaseHeldError: Another owner's lease is still live.
        """
        return await self._claim(run_id, owner, lease_seconds, now, counted=0)

    async def claim_resume(
        self,
        run_id: str,
        owner: str,
        lease_seconds: float,
        *,
        now: float | None = None,
    ) -> Checkpoint | None:
        """:meth:`claim` that also adds one to ``resume_attempts``, in one update."""
        return await self._claim(run_id, owner, lease_seconds, now, counted=1)

    async def _claim(
        self,
        run_id: str,
        owner: str,
        lease_seconds: float,
        now: float | None,
        *,
        counted: int,
    ) -> Checkpoint | None:
        current = time.time() if now is None else now

        def _take() -> Checkpoint | None:
            with self._lock:
                # Taking over from another owner bumps the version (fencing).
                claimed = self._conn.execute(
                    "UPDATE checkpoints SET"
                    " version = version + (CASE WHEN owner IS ? THEN 0 ELSE 1 END),"
                    " owner = ?, lease_expires_at = ?,"
                    " resume_attempts = resume_attempts + ?"
                    " WHERE run_id = ? AND (owner IS NULL OR owner = ?"
                    " OR lease_expires_at IS NULL OR lease_expires_at <= ?)",
                    (
                        owner,
                        owner,
                        current + lease_seconds,
                        counted,
                        run_id,
                        owner,
                        current,
                    ),
                ).rowcount
                row = self._conn.execute(SELECT_ROW, (run_id,)).fetchone()
            if row is None:
                return None
            if not claimed:
                raise CheckpointLeaseHeldError(
                    run_id, row["owner"], row["lease_expires_at"]
                )
            return row_to_checkpoint(row)

        result: Checkpoint | None = await self._run(_take)
        return result

    async def renew_lease(
        self,
        run_id: str,
        owner: str,
        lease_seconds: float,
        *,
        now: float | None = None,
    ) -> bool:
        """Extend ``owner``'s lease; False when the run is no longer theirs."""
        expires = (time.time() if now is None else now) + lease_seconds

        def _renew() -> bool:
            with self._lock:
                return bool(
                    self._conn.execute(
                        "UPDATE checkpoints SET lease_expires_at = ?"
                        " WHERE run_id = ? AND owner = ?",
                        (expires, run_id, owner),
                    ).rowcount
                )

        result: bool = await self._run(_renew)
        return result

    async def release_lease(self, run_id: str, owner: str) -> None:
        """Clear the lease if ``owner`` still holds it."""

        def _release() -> None:
            with self._lock:
                self._conn.execute(
                    "UPDATE checkpoints SET owner = NULL, lease_expires_at = NULL"
                    " WHERE run_id = ? AND owner = ?",
                    (run_id, owner),
                )

        await self._run(_release)

    async def cancel_resume(self, run_id: str, owner: str) -> None:
        """Undo ``owner``'s :meth:`claim_resume`: the count and the lease."""

        def _cancel() -> None:
            with self._lock:
                self._conn.execute(
                    "UPDATE checkpoints SET owner = NULL, lease_expires_at = NULL,"
                    " resume_attempts = MAX(resume_attempts - 1, 0)"
                    " WHERE run_id = ? AND owner = ?",
                    (run_id, owner),
                )

        await self._run(_cancel)
