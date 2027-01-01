"""Lease operations of the Postgres checkpoint store.

Split out of :mod:`baselith.core.orchestration.checkpoint_postgres` for the module
size cap, and mixed into :class:`PostgresCheckpointStore`. Every statement is one
conditional ``UPDATE`` on the run's row, so of two racing callers exactly one
matches, and expiry is measured on the database clock (see
:mod:`~baselith.core.orchestration.checkpoint_postgres_sql`).
"""

from __future__ import annotations

import time

from psycopg.rows import dict_row

from baselith.core.orchestration.checkpoint import Checkpoint
from baselith.core.orchestration.checkpoint_errors import CheckpointLeaseHeldError
from baselith.core.orchestration.checkpoint_postgres_ops import _cursor
from baselith.core.orchestration.checkpoint_postgres_sql import (
    _CANCEL_RESUME,
    _CLAIM,
    _LOAD,
    _RELEASE,
    _RENEW,
)

__all__ = ["CheckpointLeaseOps"]


def _clock_shift(now: float | None) -> float:
    """Offset of a caller-supplied ``now`` from the local clock (0 when unset).

    The lease methods keep their injectable ``now`` (tests drive expiry with
    it); it is applied to the database clock as a shift, never as an absolute
    time, so production calls (``now=None``) use the server clock unaltered.
    """
    return 0.0 if now is None else now - time.time()


class CheckpointLeaseOps:
    """Mixin: claim, renew and release a run's lease."""

    async def claim(
        self,
        run_id: str,
        owner: str,
        lease_seconds: float,
        *,
        now: float | None = None,
    ) -> Checkpoint | None:
        """Take the run's lease (see ``checkpoint_lease``); None when absent.

        One conditional ``UPDATE ... RETURNING``: exactly one of two racing
        claimants matches. Only a refused claim pays the second round trip
        that tells "held" from "absent".

        Expiry and the "has it expired" test both use the database clock, so
        a replica with a skewed clock cannot take over a live lease.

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
        """:meth:`claim` that also adds one to ``resume_attempts``.

        The increment is part of the conditional ``UPDATE`` that takes the
        lease, so a refused claim counts nothing and a won one is on disk
        before the run executes again.
        """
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
        from baselith.core.orchestration.checkpoint_postgres import (
            _local_expiry,
            _row_to_checkpoint,
        )

        shift = _clock_shift(now)
        async with _cursor(row_factory=dict_row) as cur:
            await cur.execute(
                _CLAIM,
                (owner, owner, shift + lease_seconds, counted, run_id, owner, shift),
            )
            row = await cur.fetchone()
            if not row or not isinstance(row, dict):
                await cur.execute(_LOAD, (run_id,))
                held = await cur.fetchone()
                if not held or not isinstance(held, dict):
                    return None
                raise CheckpointLeaseHeldError(
                    run_id,
                    held.get("owner"),
                    _local_expiry(held.get("lease_remaining")),
                )
        return _row_to_checkpoint(row)

    async def renew_lease(
        self,
        run_id: str,
        owner: str,
        lease_seconds: float,
        *,
        now: float | None = None,
    ) -> bool:
        """Extend ``owner``'s lease; False when the run is no longer theirs.

        The new expiry is the database clock plus ``lease_seconds``.
        """
        async with _cursor() as cur:
            await cur.execute(
                _RENEW, (_clock_shift(now) + lease_seconds, run_id, owner)
            )
            return bool(cur.rowcount)

    async def release_lease(self, run_id: str, owner: str) -> None:
        """Clear the lease if ``owner`` still holds it."""
        async with _cursor() as cur:
            await cur.execute(_RELEASE, (run_id, owner))

    async def cancel_resume(self, run_id: str, owner: str) -> None:
        """Undo ``owner``'s :meth:`claim_resume`: the count and the lease."""
        async with _cursor() as cur:
            await cur.execute(_CANCEL_RESUME, (run_id, owner))
