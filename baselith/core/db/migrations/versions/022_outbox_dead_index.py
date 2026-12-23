"""Partial index over the dead-lettered webhook events

Revision ID: 022_outbox_dead_index
Revises: 021_drop_feedback_query_idx
Create Date: 2026-12-23 14:00:00.000000

``webhook_outbox`` deletes an event on delivery, so what stays is the backlog and
the entries given up on (``status = 'dead'``). Retention of the dead ones is off
unless ``RETENTION_WEBHOOK_OUTBOX_DAYS`` is set, so with an endpoint that is gone
for good they are nearly the whole table. Two statements ask for them and read
every page of it to do so, payloads included:

* the depth gauge (``PostgresOutbox.count``), in every process, twice per 30 s;
* the retention purge (``PostgresOutbox.purge_dead``), oldest first by age.

The only index, ``ix_webhook_outbox_due`` (016), covers ``pending`` rows. This one
covers the others::

    ix_webhook_outbox_dead ON webhook_outbox (created_at) WHERE status = 'dead'

With 300,000 dead rows on PostgreSQL 16 (one in 2,000 pending):

==============================  ==================  ===================
statement                       before              after
==============================  ==================  ===================
count of dead rows              30,000 pages, 24 ms   825 pages, 9 ms
count of pending rows           30,000 pages          2 pages, 0.01 ms
purge, nothing old enough       30,000 pages, 30 ms   3 pages, 0.003 ms
==============================  ==================  ===================

The pending count needed no new index, only a statement that spells its predicate:
``status = %s`` may be planned without the value, and then a partial index cannot
be used. ``PostgresOutbox`` now carries both predicates as literals.

**Cheap to keep.** An event enters this index once, when it is given up on; one
that is delivered never does.

Built ``CONCURRENTLY``, so events are still written while it is built; a build that
failed leaves an ``INVALID`` index, which the next run drops and rebuilds.
"""

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "022_outbox_dead_index"
down_revision: Union[str, None] = "021_drop_feedback_query_idx"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

INDEX = "ix_webhook_outbox_dead"

#: A build that failed part-way leaves an INVALID index of the same name behind.
_INVALID_INDEX = (
    "SELECT 1 FROM pg_index AS i "
    "JOIN pg_class AS c ON c.oid = i.indexrelid "
    "JOIN pg_namespace AS n ON n.oid = c.relnamespace "
    "WHERE c.relname = :name AND n.nspname = current_schema() "
    "AND NOT i.indisvalid"
)


def _create_index_concurrently(
    name: str, table: str, columns: str, predicate: str
) -> None:
    """``CREATE INDEX CONCURRENTLY IF NOT EXISTS``, rebuilding an INVALID leftover.

    ``IF NOT EXISTS`` would treat a half-built index as present and the planner
    would keep ignoring it, so one is dropped first. Offline (``--sql``) there is
    nothing to probe. The helper is local to this revision on purpose: a revision
    imports nothing from the package (see revision 017).
    """
    if not op.get_context().as_sql:
        leftover = op.get_bind().execute(sa.text(_INVALID_INDEX), {"name": name})
        if leftover.first() is not None:
            op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")
    op.execute(
        f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {name} ON {table} ({columns}) "
        f"WHERE {predicate}"
    )


def upgrade() -> None:
    # Outside any transaction: ``CREATE INDEX CONCURRENTLY`` cannot run in one.
    with op.get_context().autocommit_block():
        _create_index_concurrently(
            INDEX, "webhook_outbox", "created_at", "status = 'dead'"
        )


def downgrade() -> None:
    op.execute(f"DROP INDEX IF EXISTS {INDEX}")
