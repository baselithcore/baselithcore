"""Postgres-backed :class:`~baselith.core.orchestration.idempotency.ToolLedger`.

The in-process ledger deduplicates a retry inside one worker. It cannot help
across a restart or a second replica — and those are precisely the moments a
redelivered task re-runs a payment or an outbound webhook. This ledger closes
that gap with one row per derived key in ``tool_invocations``.

The claim is the primary key, not a lock. Two replicas that both miss on
:meth:`lookup` race a single ``INSERT ... ON CONFLICT``; exactly one wins, and
the loser is handed the winner's row rather than a success. No advisory lock,
no lease to expire, nothing to reconcile after a crash — the row *is* the
state.

    ledger = PostgresToolLedger()
    held = await ledger.begin(key, run_id=run_id, tool="charge_card")
    if held is not None:
        if held.is_replayable:
            return held.result
        raise ToolCallInFlight("charge_card", key)
    ...

One round trip does both: ``begin`` claims the key and returns the row already
holding it. :meth:`PostgresToolLedger.lookup` is for the operator surface
("what did run X do?"), not for the hot path — a lookup-then-claim pair is two
round trips *and* a race.

Schema ownership: ``tool_invocations`` is created by
``baselith/core/db/migrations/versions/009_tool_invocations.py`` and by nothing else. This module
runs no DDL — the policy in :mod:`baselith.core.db.ddl` is that Alembic owns every table,
and a table introduced after that policy has no legacy self-init path to keep.
A deployment that has not run migrations therefore sees an ordinary "relation
does not exist" error naming the table, which is the diagnosable failure.

Rows are tenant-scoped (the row-level-security policy is defined in the same
migration) and bounded only by :meth:`purge_completed_before`: a redelivery
window is hours, not forever, and the ledger is not an audit log — the audit
trail lives in :mod:`baselith.core.observability.audit_chain`.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Final

from psycopg.rows import dict_row

from baselith.core.context import get_tenant_or_default
from baselith.core.db.batched_delete import delete_in_batches
from baselith.core.db.connection import get_async_cursor
from baselith.core.observability.logging import get_logger
from baselith.core.orchestration.checkpoint_erasure import RUN_IS_NOT_HELD
from baselith.core.orchestration.idempotency import ToolOutcome

logger = get_logger(__name__)

__all__ = ["UNRESOLVED_STATUSES", "PostgresToolLedger", "UnresolvedCall"]

#: The states in which nobody knows whether the effect happened.
UNRESOLVED_STATUSES: Final = ("in_flight", "unknown")


@dataclass(frozen=True)
class UnresolvedCall:
    """One row of the operator surface. The arguments are not stored, so not here."""

    key: str
    run_id: str
    tool: str
    tenant_id: str
    status: str
    error: str | None = None
    created_at: float = 0.0
    updated_at: float = 0.0


def _escape_like(text: str) -> str:
    """``text`` as a literal inside a ``LIKE`` pattern."""
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


_LOOKUP = """
SELECT status, result, error,
       EXTRACT(EPOCH FROM updated_at)::float8 AS recorded_at
FROM tool_invocations
WHERE key = %s
"""

# The claim. ``DO UPDATE ... WHERE status = 'failed'`` re-takes a row whose call
# never landed; every other conflict matches no row, so RETURNING is empty and
# the caller learns it lost. ``xmax`` tricks are unnecessary: presence of a
# returned row is the answer.
_CLAIM = """
INSERT INTO tool_invocations (key, run_id, tool, tenant_id, status)
VALUES (%s, %s, %s, %s, 'in_flight')
ON CONFLICT (key) DO UPDATE SET
    run_id = EXCLUDED.run_id,
    tool = EXCLUDED.tool,
    status = 'in_flight',
    result = NULL,
    error = NULL,
    updated_at = now()
WHERE tool_invocations.status = 'failed'
RETURNING key
"""

_COMPLETE = """
UPDATE tool_invocations
SET status = 'completed', result = %s, error = NULL, updated_at = now()
WHERE key = %s
"""

_FAIL = """
UPDATE tool_invocations
SET status = 'failed', error = %s, updated_at = now()
WHERE key = %s
"""

# Only over ``in_flight``: the owner of the call may have written its real
# outcome in the meantime, and that one stands.
_MARK_UNKNOWN = """
UPDATE tool_invocations
SET status = 'unknown', error = %s, updated_at = now()
WHERE key = %s AND status = 'in_flight'
"""

# The operator surface. Newest first, so a bounded page shows what just broke.
# The NULL casts are what lets one statement serve both filters.
_LIST_UNRESOLVED = """
SELECT key, run_id, tool, tenant_id, status, error,
       EXTRACT(EPOCH FROM created_at)::float8 AS created_at,
       EXTRACT(EPOCH FROM updated_at)::float8 AS updated_at
FROM tool_invocations
WHERE status = ANY(%s)
  AND (%s::text IS NULL OR run_id = %s OR run_id LIKE %s)
  AND updated_at <= now() - make_interval(secs => %s)
ORDER BY created_at DESC
LIMIT %s
"""

# Conditional on the row still being unresolved: two operators answering the
# same question must not overwrite one another, and neither may overwrite the
# outcome the call itself recorded.
_RESOLVE = """
UPDATE tool_invocations
SET status = %s, result = %s, error = %s, updated_at = now()
WHERE key = %s AND status IN ('in_flight', 'unknown')
RETURNING run_id, tool, tenant_id
"""

# ``updated_at`` is not indexed — deliberately: every completion rewrites it,
# and an index on it would turn each of those updates non-HOT. ``created_at``
# is indexed (009) and is never later than ``updated_at`` (a row is created,
# then completed or re-claimed), so ``updated_at < cutoff`` implies
# ``created_at < cutoff``: the redundant bound changes no result but lets the
# sweep range-scan ``ix_tool_invocations_created_at`` instead of seq-scanning
# the whole ledger. Both placeholders take the same retention seconds. The sweep
# deletes one bounded batch per statement (the batch size is the final
# ``LIMIT %s``) so a large backlog never outlives ``DB_STATEMENT_TIMEOUT_MS``.
_PURGE = """
DELETE FROM tool_invocations WHERE key IN (
    SELECT key FROM tool_invocations
    WHERE status = 'completed'
      AND created_at < now() - make_interval(secs => %s)
      AND updated_at < now() - make_interval(secs => %s)
    LIMIT %s
)
"""

# The same while something is under a destruction hold (the other three values are
# its keys). A row names no person, only a run: where its tenant has a hold, it goes
# only if its run is still there to say whose it is, and is not held. Apart from
# ``_PURGE`` because a deployment can keep this ledger and its runs elsewhere.
# What is spliced in is a constant.
_PURGE_UNDER_HOLD = f"""
DELETE FROM tool_invocations WHERE key IN (
    SELECT key FROM tool_invocations AS t
    WHERE status = 'completed'
      AND created_at < now() - make_interval(secs => %s)
      AND updated_at < now() - make_interval(secs => %s)
      AND (NOT (tenant_id || chr(31) = ANY(%s)) OR EXISTS (
          SELECT 1 FROM agent_checkpoints AS c
          WHERE c.run_id = t.run_id AND c.tenant_id = t.tenant_id
            AND {RUN_IS_NOT_HELD}))
    LIMIT %s
)
"""  # noqa: S608  # nosec B608 - constants only


def _decode_result(raw: Any) -> Any:
    """Read back a ``result`` column.

    psycopg returns ``jsonb`` already decoded; a driver or column type that
    hands back text is decoded here rather than surfacing a JSON string where
    the caller expects the original value.
    """
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except ValueError:
            return raw
    return raw


class PostgresToolLedger:
    """Durable tool-call ledger shared by every replica of a deployment.

    Args:
        tenant_id: Rows are written under this tenant; ``None`` resolves the
            ambient tenant per call, which is what a request-scoped agent loop
            wants. A run started outside a request (a script, the CLI) belongs to
            ``default``, as its checkpoint does: raising here instead left such a
            run with no ledger at all. Under ``DB_RLS_ENABLED`` an unbound call is
            still refused, by the connection.
    """

    def __init__(self, tenant_id: str | None = None) -> None:
        self._tenant_id = tenant_id

    def _tenant(self) -> str:
        return self._tenant_id or get_tenant_or_default()

    async def lookup(self, key: str) -> ToolOutcome | None:
        """The recorded outcome for ``key``, or ``None`` when unseen."""
        async with get_async_cursor(row_factory=dict_row) as cur:
            await cur.execute(_LOOKUP, (key,))
            row = await cur.fetchone()
        if row is None:
            return None
        return ToolOutcome(
            status=row["status"],
            result=_decode_result(row["result"]),
            error=row["error"],
            recorded_at=float(row["recorded_at"] or 0.0),
        )

    async def begin(self, key: str, *, run_id: str, tool: str) -> ToolOutcome | None:
        """Claim ``key``, or return the row that already holds it.

        Args:
            key: The derived idempotency key.
            run_id: The run this call belongs to.
            tool: Tool name, for the operator surface.

        Returns:
            ``None`` when this caller owns the call. The existing outcome when
            another worker claimed it first — treat it exactly like a
            :meth:`lookup` hit.
        """
        async with get_async_cursor() as cur:
            await cur.execute(_CLAIM, (key, run_id, tool, self._tenant()))
            claimed = await cur.fetchone()
        if claimed is not None:
            return None
        # Lost the race. The winner's row is authoritative; a NULL here would
        # mean it was deleted between the two statements, and re-executing an
        # effectful call on that basis is worse than reporting in-flight.
        return await self.lookup(key) or ToolOutcome(status="in_flight")

    async def complete(self, key: str, result: Any) -> None:
        """Record that the call succeeded, with its result."""
        payload = json.dumps(result, default=str)
        async with get_async_cursor() as cur:
            await cur.execute(_COMPLETE, (payload, key))

    async def fail(self, key: str, error: str) -> None:
        """Record that the call failed, so a retry is allowed."""
        async with get_async_cursor() as cur:
            await cur.execute(_FAIL, (error, key))

    async def mark_unknown(self, key: str, reason: str) -> None:
        """Record that the call's answer was lost; a recorded outcome stands."""
        async with get_async_cursor() as cur:
            await cur.execute(_MARK_UNKNOWN, (reason, key))

    async def list_unresolved(
        self,
        *,
        run_id: str | None = None,
        statuses: Sequence[str] = UNRESOLVED_STATUSES,
        min_age_seconds: float = 0.0,
        limit: int = 50,
    ) -> list[UnresolvedCall]:
        """Calls nobody knows the outcome of, newest first.

        Args:
            run_id: Only this run's calls, those made in its inner scopes (a
                crew task, a workflow node) included.
            statuses: ``in_flight``, ``unknown`` or both.
            min_age_seconds: Leave out rows touched more recently: an
                ``in_flight`` row a few seconds old is most likely a call that
                is simply running.
            limit: Most rows to return.
        """
        pattern = None if run_id is None else f"{_escape_like(run_id)}/%"
        async with get_async_cursor(row_factory=dict_row) as cur:
            await cur.execute(
                _LIST_UNRESOLVED,
                (
                    list(statuses),
                    run_id,
                    run_id,
                    pattern,
                    max(0.0, min_age_seconds),
                    max(1, limit),
                ),
            )
            rows = await cur.fetchall()
        return [UnresolvedCall(**row) for row in rows]

    async def resolve(
        self, key: str, *, happened: bool, result: Any = None, note: str = ""
    ) -> UnresolvedCall | None:
        """Record what a person found out about an unresolved call.

        Args:
            key: The row's key, from :meth:`list_unresolved`.
            happened: ``True`` closes the call as completed: a later attempt gets
                ``result`` instead of running it. ``False`` marks it failed, and a
                later attempt may run it.
            result: What a replay of the call should return.
            note: Why, kept on the row.

        Returns:
            The call that was resolved, or ``None`` when no unresolved row has
            this key (resolved already, or finished on its own).
        """
        status = "completed" if happened else "failed"
        payload = json.dumps(result, default=str) if happened else None
        async with get_async_cursor(row_factory=dict_row) as cur:
            await cur.execute(_RESOLVE, (status, payload, note or None, key))
            row = await cur.fetchone()
        return None if row is None else UnresolvedCall(key=key, status=status, **row)

    async def purge_completed_before(
        self, max_age_seconds: float, *, held: Sequence[str] = ()
    ) -> int:
        """Drop completed rows older than ``max_age_seconds``.

        ``in_flight``, ``unknown`` and ``failed`` rows are kept regardless of
        age: the first two are an unresolved question an operator should see,
        the last is the record that a retry is permitted.

        Args:
            max_age_seconds: Retention window; should exceed the longest
                redelivery window of the task queue in front of the loop.
            held: The keys under a destruction hold
                (:func:`~baselith.core.privacy.holds.held_keys`), whose rows are
                kept.

        Returns:
            Number of rows deleted.
        """
        params: tuple[Any, ...] = (max_age_seconds, max_age_seconds)
        if held:
            params += (list(held),) * 3
        deleted = await delete_in_batches(
            _PURGE_UNDER_HOLD if held else _PURGE,
            params,
            cursor_factory=get_async_cursor,
        )
        if deleted:
            logger.info(f"tool ledger purged {deleted} completed rows")
        return deleted
