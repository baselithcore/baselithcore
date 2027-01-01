"""Finding and erasing the runs a data subject started.

A durable run keeps the query, every tool result and the answer: personal data
whenever a person asked. The checkpoint tables carry no subject column, so the
subject is read from the document the run recorded for itself:

* ``inputs._principal.user_id`` — the authenticated identity bound when the run
  started (:func:`~baselith.core.orchestration.checkpoint_principal.record_run_principal`);
* ``inputs.user_id`` — a ``user_id`` the caller's context carried
  (:func:`~baselith.core.orchestration.checkpoint_inputs.capture_run_inputs`).

**A run that recorded neither names no subject** and cannot be found by one: it
is reached only by the tenant purge or by deleting the run. That is a property of
what the run stored, and no subject key is invented for it here.

The Postgres statements live here (the store module is near the 500-line cap);
:class:`~baselith.core.orchestration.checkpoint_postgres.PostgresCheckpointStore`
delegates to them. The tool-call ledger (``tool_invocations``) has no subject
either, only a ``run_id``, so it is reached through the runs found above.

The database pool is imported inside the functions that use it: the in-memory
store imports this module for :func:`subject_run_ids`, and a process that never
touches Postgres must not pay for the driver (``tests/unit/test_import_cost.py``).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from baselith.core.observability.logging import get_logger

logger = get_logger(__name__)

__all__ = [
    "RUN_IS_NOT_HELD",
    "SUBJECT_PATHS",
    "document_subjects",
    "erase_ledger_rows",
    "pg_erase_runs",
    "pg_find_subject_runs",
    "subject_run_ids",
]

#: Where a checkpoint document names who the run is for. The SQL below spells
#: the same two paths; ``tests/unit/core/privacy/test_run_state_provider.py``
#: pins the pure function and the statements to the same set.
SUBJECT_PATHS: tuple[tuple[str, ...], ...] = (
    ("inputs", "_principal", "user_id"),
    ("inputs", "user_id"),
)

_UNDEFINED_TABLE = "42P01"

_FIND = (
    "SELECT run_id FROM agent_checkpoints WHERE tenant_id = %s AND ("
    "data #>> '{inputs,_principal,user_id}' = %s OR data #>> '{inputs,user_id}' = %s)"
)
#: Whether the run ``c`` may be deleted under the holds of ``held_keys()``
#: (:mod:`baselith.core.privacy.holds`), bound twice. A run that names nobody has
#: the key of its tenant alone. The first test spares reading the document of a run
#: whose tenant has no hold.
RUN_IS_NOT_HELD = """(
    NOT (c.tenant_id || chr(31) = ANY(%s))
    OR NOT (ARRAY[
        c.tenant_id || chr(31) || COALESCE(
            NULLIF(c.data #>> '{inputs,_principal,user_id}', ''),
            c.data #>> '{inputs,user_id}', ''),
        c.tenant_id || chr(31) || COALESCE(
            NULLIF(c.data #>> '{inputs,user_id}', ''),
            c.data #>> '{inputs,_principal,user_id}', '')
    ] && %s::text[])
)"""
# Keyed by run id alone: it is the primary key of the live row, so a history row
# of the same id is the same run whichever tenant column an older replica gave it.
_DELETE_HISTORY = "DELETE FROM agent_checkpoint_history WHERE run_id = ANY(%s)"
_DELETE_RUNS = "DELETE FROM agent_checkpoints WHERE tenant_id = %s AND run_id = ANY(%s)"
_DELETE_LEDGER = (
    "DELETE FROM tool_invocations WHERE tenant_id = %s AND run_id = ANY(%s)"
)


def document_subjects(data: Mapping[str, Any]) -> set[str]:
    """The subject ids a checkpoint document names (empty when it names none)."""
    found: set[str] = set()
    for path in SUBJECT_PATHS:
        node: Any = data
        for part in path:
            node = node.get(part) if isinstance(node, Mapping) else None
        if isinstance(node, str) and node:
            found.add(node)
    return found


def subject_run_ids(
    documents: Iterable[Mapping[str, Any]], subject_id: str, tenant_id: str
) -> list[str]:
    """Run ids among ``documents`` that belong to ``subject_id`` in ``tenant_id``.

    A document with no tenant belongs to ``default``, the tenant the stores
    fall back to everywhere else.
    """
    return [
        str(doc["run_id"])
        for doc in documents
        if (doc.get("tenant_id") or "default") == tenant_id
        and subject_id in document_subjects(doc)
    ]


async def pg_find_subject_runs(subject_id: str, tenant_id: str) -> list[str]:
    """Run ids of ``subject_id`` in ``tenant_id``, from ``agent_checkpoints``."""
    from baselith.core.db.connection import get_async_cursor

    async with get_async_cursor() as cur:
        await cur.execute(_FIND, (tenant_id, subject_id, subject_id))
        return [str(row[0]) for row in await cur.fetchall()]


async def pg_erase_runs(run_ids: list[str], tenant_id: str) -> int:
    """Delete the runs and their history snapshots; returns rows removed."""
    from baselith.core.db.connection import get_async_cursor

    removed = 0
    # One checkout and one transaction: the snapshots and their runs go together
    # or not at all, instead of two commits with a window between them in which a
    # failure strands runs that no longer have a history (or the reverse).
    async with get_async_cursor() as cur, cur.connection.transaction():
        await cur.execute(_DELETE_HISTORY, (run_ids,))
        removed += int(cur.rowcount)
        await cur.execute(_DELETE_RUNS, (tenant_id, run_ids))
        removed += int(cur.rowcount)
    return removed


async def erase_ledger_rows(run_ids: list[str], tenant_id: str) -> int:
    """Delete the tool-call ledger rows of ``run_ids``; ``0`` if there is no ledger.

    A deployment that never ran migration 009 has no ``tool_invocations`` table
    and nothing to erase there; any other failure propagates, because an erasure
    that could not touch a store must say so.
    """
    from baselith.core.db.connection import get_async_cursor

    try:
        async with get_async_cursor() as cur:
            await cur.execute(_DELETE_LEDGER, (tenant_id, run_ids))
            return int(cur.rowcount)
    except Exception as exc:
        if getattr(exc, "sqlstate", None) != _UNDEFINED_TABLE:
            raise
        logger.debug("tool_invocations absent; nothing to erase there")
        return 0
