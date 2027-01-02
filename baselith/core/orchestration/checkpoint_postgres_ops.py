"""Bulk and maintenance operations of the Postgres checkpoint store.

Split out of :mod:`baselith.core.orchestration.checkpoint_postgres` for the module
size cap, and mixed into :class:`PostgresCheckpointStore`. Three operations the
single-run methods cannot serve without a round trip per run:

* :meth:`load_many` — several full checkpoints in one ``run_id = ANY(...)``
  statement (the approvals listing, a subject export). A 50-way
  ``asyncio.gather`` of ``load`` calls against a pool of 20 connections queued on
  the pool and ran 50 statements; this is one.
* :meth:`run_states` — the liveness facts of a page of runs
  (:class:`~baselith.core.orchestration.checkpoint_projection.RunState`) without
  their documents, for both recovery sweeps.
* :meth:`purge_terminal` — the retention sweep over finished runs.

All three are optional on the store protocol: callers use them when present and
fall back to loading one run at a time, which every store supports.
"""

from __future__ import annotations

from collections.abc import Sequence
from contextlib import AbstractAsyncContextManager, nullcontext
from typing import Any

from psycopg.rows import dict_row

from baselith.core.db.batched_delete import delete_in_batches
from baselith.core.db.connection import system_tenant_scope
from baselith.core.orchestration.checkpoint import Checkpoint
from baselith.core.orchestration.checkpoint_postgres_sql import (
    _LOAD_MANY,
    _PURGE_TERMINAL,
    _RUN_STATES,
)
from baselith.core.orchestration.checkpoint_projection import RunState, state_from_row

__all__ = ["CheckpointBulkOps", "atomic"]


def _cursor(**kwargs: Any) -> AbstractAsyncContextManager[Any]:
    """A cursor through the store module's own ``get_async_cursor``.

    The bulk reads and the retention sweep are methods of the same store as
    ``load`` and ``save``, so they open their cursors through the same name,
    looked up when the call is made: a caller (the chaos and contract suites
    point a store at a throwaway schema) replaces that one name, and every
    statement the store sends then follows it. A second imported reference here
    would keep talking to the default schema.
    """
    from baselith.core.orchestration import checkpoint_postgres

    return checkpoint_postgres.get_async_cursor(**kwargs)  # type: ignore[no-any-return]


def atomic(cursor: Any, enabled: bool = True) -> AbstractAsyncContextManager[Any]:
    """One transaction around the statements that follow on this cursor.

    The pool hands out autocommit connections, so a method that runs several
    statements on one cursor commits each on its own: a crash or a concurrent
    writer between the live row's update and its history snapshot leaves them
    disagreeing, and every statement pays its own commit. Inside this block they
    commit together or not at all (and the row lock the first statement takes is
    held to the end, so the snapshot copies the row it just wrote). With
    ``enabled`` false (a single statement, nothing to tie together) it does
    nothing, so the common path is byte-identical to before.
    """
    if not enabled:
        return nullcontext()
    return cursor.connection.transaction()  # type: ignore[no-any-return]


class CheckpointBulkOps:
    """Mixin: bulk reads and retention for the Postgres checkpoint store."""

    async def load_many(self, run_ids: Sequence[str]) -> dict[str, Checkpoint]:
        """Load several checkpoints in one statement, keyed by run id.

        A run that does not exist is absent from the result. Row-level security
        applies as it does for :meth:`load`: a run of another tenant is absent
        too.
        """
        from baselith.core.orchestration.checkpoint_postgres import _row_to_checkpoint

        if not run_ids:
            return {}
        async with _cursor(row_factory=dict_row) as cur:
            await cur.execute(_LOAD_MANY, (list(run_ids),))
            rows = await cur.fetchall()
        loaded: dict[str, Checkpoint] = {}
        for row in rows:
            if isinstance(row, dict):
                checkpoint = _row_to_checkpoint(row)
                loaded[checkpoint.run_id] = checkpoint
        return loaded

    async def run_states(self, run_ids: Sequence[str]) -> dict[str, RunState]:
        """The liveness facts of ``run_ids`` in one statement, keyed by run id.

        Reads each run's document once on the server and returns only its status,
        tenant, lease (as seconds left on the database clock, converted to a
        local expiry) and the two progress stamps. Absent runs are absent from
        the result.
        """
        if not run_ids:
            return {}
        async with _cursor(row_factory=dict_row) as cur:
            await cur.execute(_RUN_STATES, (list(run_ids),))
            rows = await cur.fetchall()
        states = [state_from_row(row) for row in rows if isinstance(row, dict)]
        return {state.run_id: state for state in states}

    async def purge_terminal(
        self, older_than_seconds: float, *, held: Sequence[str] = ()
    ) -> int:
        """Delete finished runs, with their history, not updated for the window.

        Only ``completed`` and ``failed`` runs whose lease (if any) has run out
        are selected; ``running`` and ``awaiting_approval`` runs are never
        touched. Runs in bounded batches (``RETENTION_DELETE_BATCH_ROWS``), one
        commit each, as the ``system`` maintenance identity: retention is
        cross-tenant by construction.

        Args:
            older_than_seconds: Age of the last update beyond which a finished
                run is removed.
            held: The keys under a destruction hold
                (:func:`~baselith.core.privacy.holds.held_keys`): the runs they
                name are kept.

        Returns:
            The number of runs deleted (their history snapshots go with them).
        """
        with system_tenant_scope():
            return await delete_in_batches(
                _PURGE_TERMINAL,
                (older_than_seconds, list(held), list(held)),
                cursor_factory=_cursor,
            )
