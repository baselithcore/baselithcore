"""Partial indexes over the rows crash recovery and the orphan sweep look for

Revision ID: 018_live_run_partial_indexes
Revises: 017_checkpoint_history_tenant
Create Date: 2026-12-09 15:00:00.000000

The recovery loop (``baselith.core.orchestration.recovery``) wakes every few
minutes and asks ``agent_checkpoints`` for the runs that are ``running`` or
``awaiting_approval``; the A2A orphan sweep asks ``a2a_tasks`` for the tasks
that are ``submitted`` or ``working``. Both tables keep every finished row
forever, so the rows being asked for are a few dozen among millions, and
``idx_agent_checkpoints_resumable (tenant_id, status)`` cannot serve the
cross-tenant form of the question (``tenant_id`` is its leading column), which
reads the whole table.

A partial index holds only the live rows, so it stays as small as the backlog
whatever the history, and the planner may scan all of it for a query that names
no tenant. Two indexes::

    ix_agent_checkpoints_live  ON agent_checkpoints (tenant_id)
        WHERE status IN ('running', 'awaiting_approval')
    ix_a2a_tasks_live          ON a2a_tasks (tenant_id)
        WHERE status IN ('submitted', 'working')

**Why the key is not ``updated_at``.** Every step of a run rewrites
``updated_at``; an index on it would make each of those updates non-HOT, so the
index would pay for itself on the one query and charge every write. The sweeps
sort the handful of live rows themselves.

**The queries must spell the predicate.** The planner uses a partial index only
when it can prove the query's ``WHERE`` implies the index predicate, and it
cannot do that with a bound array parameter once a generic plan is chosen
(``status = ANY($1)``). The two statements that ask carry the literal
``status IN (...)`` text for this reason
(``PostgresCheckpointStore.list_resumable``, ``PostgresTaskStore``'s orphan
select), and a test pins that the literal equals ``RESUMABLE_STATUSES``.

**Not an extra cost on writes for finished rows**: a row that leaves the live
set drops out of the index (the status change is the only update that touches
it), and a row born ``completed`` never enters it.

The indexes are built ``CONCURRENTLY`` (``baselith.core.db.migration_ops``), so
writers carry on while a large table is indexed; a build that failed leaves an
``INVALID`` index which the next run drops and rebuilds. ``idx_agent_checkpoints_resumable``
stays: ``list_runs`` filters by tenant and status over *all* statuses. Retiring
it, if a later release finds nothing uses it, is its own change.
"""

from collections.abc import Sequence
from typing import Union

from alembic import op

from baselith.core.db.migration_ops import autocommit, create_index_concurrently

# revision identifiers, used by Alembic.
revision: str = "018_live_run_partial_indexes"
down_revision: Union[str, None] = "017_checkpoint_history_tenant"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

#: ``(index, table, key columns, predicate)``.
INDEXES: tuple[tuple[str, str, str, str], ...] = (
    (
        "ix_agent_checkpoints_live",
        "agent_checkpoints",
        "tenant_id",
        "status IN ('running', 'awaiting_approval')",
    ),
    (
        "ix_a2a_tasks_live",
        "a2a_tasks",
        "tenant_id",
        "status IN ('submitted', 'working')",
    ),
)


def upgrade() -> None:
    with autocommit():
        for name, table, columns, predicate in INDEXES:
            create_index_concurrently(name, table, columns, where=predicate)


def downgrade() -> None:
    for name, _table, _columns, _predicate in INDEXES:
        op.execute(f"DROP INDEX IF EXISTS {name}")
