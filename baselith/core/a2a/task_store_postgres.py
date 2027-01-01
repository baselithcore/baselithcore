"""Durable Postgres-backed :class:`~baselith.core.a2a.server.TaskStore`.

Closes the one durability gap in the A2A stack: ``InMemoryTaskStore`` loses
every task on restart, so a peer polling ``tasks/get`` across a redeploy got
``task not found``. This store persists tasks as JSONB rows (same conventions
as :mod:`baselith.core.orchestration.checkpoint_postgres`: shared async pool from
``baselith.core.db.connection``, tenant-scoped rows, idempotent self-initializing DDL).

Usage::

    store = PostgresTaskStore()
    await store.initialize()          # idempotent DDL
    server = MyAgent(task_store=store)

Tasks a crash leaves ``submitted``/``working`` are failed by
:meth:`PostgresTaskStore.fail_orphaned` (driven by
:func:`baselith.core.a2a.task_orphans.sweep_orphaned_tasks`), and lazily when
polled through the server.
"""

from __future__ import annotations

import time
from collections.abc import Sequence
from typing import Any

from psycopg.rows import dict_row

from baselith.core.a2a.server import TaskStore
from baselith.core.a2a.task_orphans import DEFAULT_SWEEP_LIMIT, mark_orphaned
from baselith.core.a2a.types import Task, TaskState
from baselith.core.context import get_current_tenant_id
from baselith.core.db.batched_delete import delete_in_batches
from baselith.core.db.connection import get_async_cursor, system_tenant_scope
from baselith.core.db.ddl import skip_runtime_ddl
from baselith.core.observability.logging import get_logger
from baselith.core.utils import jsoncodec

logger = get_logger(__name__)

_DDL = """
CREATE TABLE IF NOT EXISTS a2a_tasks (
    task_id     TEXT PRIMARY KEY,
    tenant_id   TEXT NOT NULL DEFAULT 'default',
    status      TEXT NOT NULL,
    data        JSONB NOT NULL,
    updated_at  DOUBLE PRECISION NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_a2a_tasks_tenant ON a2a_tasks (tenant_id);
"""

_UPSERT = """
INSERT INTO a2a_tasks (task_id, tenant_id, status, data, updated_at)
VALUES (%s, %s, %s, %s::jsonb, %s)
ON CONFLICT (task_id) DO UPDATE SET
    status = EXCLUDED.status,
    data = EXCLUDED.data,
    updated_at = EXCLUDED.updated_at
WHERE a2a_tasks.tenant_id = EXCLUDED.tenant_id
"""

_SELECT = "SELECT data FROM a2a_tasks WHERE task_id = %s AND tenant_id = %s"

# Orphan sweep (cross-tenant, run under ``system_tenant_scope``). The status
# column stores ``TaskState.value``; only the "a worker should be on this"
# states qualify — input/auth-required tasks wait on the client, not a worker.
_SELECT_ORPHANS = """
SELECT task_id, tenant_id, status, data, updated_at FROM a2a_tasks
WHERE status IN ('submitted', 'working') AND updated_at < %s
ORDER BY updated_at
LIMIT %s
"""

# Conditional: a task that moved since the sweep read it (a live worker saved
# progress, or another replica's sweep won) is left alone. All the tasks of one
# sweep are failed in ONE statement: each row carries the (status, updated_at)
# it was read with in the ``unnest`` arrays and matches only while the stored
# row still equals them, so the per-row compare-and-swap is kept and the sweep
# costs a single round trip instead of one per task. ``RETURNING`` names the
# tasks that were actually failed.
_FAIL_ORPHANS = """
UPDATE a2a_tasks AS t
SET status = %s, data = v.data::jsonb, updated_at = %s
FROM unnest(%s::text[], %s::text[], %s::text[], %s::float8[], %s::text[])
    AS v(task_id, tenant_id, status, updated_at, data)
WHERE t.task_id = v.task_id AND t.tenant_id = v.tenant_id
  AND t.status = v.status AND t.updated_at = v.updated_at
RETURNING t.task_id
"""

# Retention (``RETENTION_A2A_TASK_DAYS``): terminal tasks only, one bounded batch
# per statement (the batch size is the final ``LIMIT %s``). A task that is
# ``submitted``, ``working`` or waiting on its client is state, not history.
_PURGE_TERMINAL = """
DELETE FROM a2a_tasks WHERE task_id IN (
    SELECT task_id FROM a2a_tasks
    WHERE status IN ('completed', 'canceled', 'failed', 'rejected')
      AND updated_at < %s
      AND NOT (tenant_id || chr(31) = ANY(%s))
    LIMIT %s
)
"""
_DELETE = "DELETE FROM a2a_tasks WHERE task_id = %s AND tenant_id = %s"


def _tenant() -> str:
    """Ambient tenant, mirroring the checkpoint store's row scoping."""
    return get_current_tenant_id() or "default"


class PostgresTaskStore(TaskStore):
    """Durable A2A task persistence backed by PostgreSQL."""

    async def initialize(self) -> None:
        """Create the task table and index if absent (idempotent).

        Runs inside :func:`baselith.core.db.connection.system_tenant_scope`: the first
        touch of this store is often out of request (a worker, a script, an
        import-time bootstrap), and under ``DB_RLS_ENABLED`` the pool refuses to
        bind a tenant nobody declared. Schema work belongs to the deployment,
        not to a tenant.
        """
        if skip_runtime_ddl("a2a task store", "a2a_tasks"):
            return
        with system_tenant_scope():
            async with get_async_cursor() as cur:
                await cur.execute(_DDL)
        logger.info("a2a_tasks schema initialized")

    async def get(self, task_id: str) -> Task | None:
        """Get a task by ID (tenant-scoped), or None if absent."""
        async with get_async_cursor(row_factory=dict_row) as cur:  # type: ignore[arg-type]
            await cur.execute(_SELECT, (task_id, _tenant()))
            row = await cur.fetchone()
        if row is None:
            return None
        data = row["data"]
        # psycopg returns JSONB parsed; tolerate a raw string too.
        if isinstance(data, str):
            data = jsoncodec.loads(data)
        return Task.from_dict(data)

    async def save(self, task: Task) -> None:
        """Upsert the task by id, scoped to the ambient tenant."""
        payload = jsoncodec.dumps(task.to_dict()).decode()
        async with get_async_cursor() as cur:
            await cur.execute(
                _UPSERT,
                (
                    task.id,
                    _tenant(),
                    task.status.state.value,
                    payload,
                    time.time(),
                ),
            )

    async def delete(self, task_id: str) -> bool:
        """Delete a task (tenant-scoped). Returns True if a row was removed."""
        async with get_async_cursor() as cur:
            await cur.execute(_DELETE, (task_id, _tenant()))
            return bool(cur.rowcount)

    async def fail_orphaned(
        self,
        *,
        max_age_seconds: float,
        now: float | None = None,
        limit: int = DEFAULT_SWEEP_LIMIT,
    ) -> list[str]:
        """Fail ``submitted``/``working`` tasks silent for ``max_age_seconds``.

        Cross-tenant maintenance (see :mod:`baselith.core.a2a.task_orphans`):
        rows are read and rewritten under ``system_tenant_scope`` and each
        keeps its own ``tenant_id``. Silence is measured from the row's
        ``updated_at`` (its last save). Each write is conditional on the row
        not having moved since it was read.

        Returns:
            Ids of the tasks this call failed.
        """
        current = time.time() if now is None else now
        with system_tenant_scope():
            async with get_async_cursor(row_factory=dict_row) as cur:  # type: ignore[arg-type]
                await cur.execute(_SELECT_ORPHANS, (current - max_age_seconds, limit))
                rows = await cur.fetchall()
            if not rows:
                return []
            return await self._fail_orphan_rows(rows, max_age_seconds, current)

    async def _fail_orphan_rows(
        self, rows: list[dict[str, Any]], max_age_seconds: float, now: float
    ) -> list[str]:
        """Fail every candidate in one conditional statement; ids that were failed."""
        task_ids: list[str] = []
        tenant_ids: list[str] = []
        statuses: list[str] = []
        read_at: list[float] = []
        documents: list[str] = []
        for row in rows:
            data = row["data"]
            if isinstance(data, str):
                data = jsoncodec.loads(data)
            task = Task.from_dict(data)
            mark_orphaned(task, now - float(row["updated_at"]), max_age_seconds)
            task_ids.append(str(row["task_id"]))
            tenant_ids.append(str(row["tenant_id"]))
            statuses.append(str(row["status"]))
            read_at.append(float(row["updated_at"]))
            documents.append(jsoncodec.dumps(task.to_dict()).decode())
        async with get_async_cursor() as cur:
            await cur.execute(
                _FAIL_ORPHANS,
                (
                    TaskState.FAILED.value,
                    now,
                    task_ids,
                    tenant_ids,
                    statuses,
                    read_at,
                    documents,
                ),
            )
            failed = [str(row[0]) for row in await cur.fetchall()]
        for task_id in task_ids:
            if task_id in failed:
                logger.warning("a2a_task_orphaned task_id=%s", task_id)
            else:
                logger.debug("a2a_orphan_skip_moved task_id=%s", task_id)
        return [task_id for task_id in task_ids if task_id in failed]

    async def purge_terminal(
        self,
        older_than_seconds: float,
        *,
        now: float | None = None,
        held: Sequence[str] = (),
    ) -> int:
        """Delete terminal tasks not updated for ``older_than_seconds``.

        Only ``completed``, ``canceled``, ``failed`` and ``rejected`` tasks are
        selected: a task a worker or a client is still waiting on is never
        touched. Bounded batches (``RETENTION_DELETE_BATCH_ROWS``), one commit
        each, as the ``system`` maintenance identity (retention spans tenants).

        The rows of a tenant named in ``held`` (the keys under a destruction hold,
        :func:`~baselith.core.privacy.holds.held_keys`) are kept: none says whom
        it is about.
        """
        cutoff = (time.time() if now is None else now) - older_than_seconds
        with system_tenant_scope():
            return await delete_in_batches(
                _PURGE_TERMINAL, (cutoff, list(held)), cursor_factory=get_async_cursor
            )
