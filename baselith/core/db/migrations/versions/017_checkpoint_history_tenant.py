"""Give agent_checkpoint_history a tenant column and a row-level-security policy

Revision ID: 017_checkpoint_history_tenant
Revises: 016_webhook_outbox
Create Date: 2026-12-09 12:00:00.000000

``agent_checkpoint_history`` holds one **full copy of the run state** per saved
version (``data`` is the whole checkpoint: the query, every tool result, the
answer). Migration 007 created it without a ``tenant_id`` column, so it was the
one table keeping tenant data that migration 008's row-level-security sweep
could not cover, and the tenant purge, which finds its tables by looking for a
``tenant_id`` column, never reached it: erasing a tenant left every history
snapshot of its runs behind.

This migration adds the column and the same ``tenant_isolation`` policy every
other tenant table carries (008/010's predicate, system-tenant escape
included).

**Locks.** A migration runs in one transaction, and ``ALTER TABLE`` takes an
``ACCESS EXCLUSIVE`` lock it would keep until that transaction commits: every
read and write of the history table would queue behind a full-table backfill and
an index build. So the lock is held only for the instant the column is added.
The transaction is committed there, the backfill runs in bounded key ranges (one
commit each, :func:`_backfill_in_batches`), the
index is built with ``CREATE INDEX CONCURRENTLY`` (writers carry on), and a new
transaction then enables row-level security and creates the policy, which are
metadata-only. Everything in the migration is idempotent, which that structure
needs: a boot that dies between the commit and the end finds the revision still
unstamped and runs it again, touching only what is left. A concurrent index
build that fails leaves an ``INVALID`` index; the next run drops and rebuilds it.

**Backfill.** The column is added ``NOT NULL DEFAULT 'default'`` (a constant
default, so no table rewrite). Existing rows then take their tenant from the
parent ``agent_checkpoints`` row of the same ``run_id``. A snapshot whose
parent is gone (a run deleted before history cleanup was reliable) takes it from
the ``tenant_id`` the snapshot's own document records, and only a snapshot with
neither keeps ``'default'``. Both statements write only rows whose value would
change, so a re-run touches nothing, and a single-tenant install (every row
already ``'default'``) writes nothing at all. Raise
``BASELITH_MIGRATION_STATEMENT_TIMEOUT`` only if a single batch is slow, as
``env.py`` documents; the batches are 2,000 rows.

**Runtime code.** ``PostgresCheckpointStore`` writes ``tenant_id`` on every
snapshot it records from this release on; the server-side snapshot copy takes
it from the live row. A snapshot written by an older replica during a rolling
deploy lands with the column default and is corrected by the next save of the
run or, at the latest, by re-running this backfill.

Like 008, the policy is **inert** for the table owner and for a superuser, so on
the default single-role install every query behaves as before; isolation is real
once the runtime role is not the owner (see ``baselith.core.db.rls_posture``).

The batching and index helpers are local to this file on purpose. A revision is
history: it must keep doing what it did when it shipped, so it imports nothing
that a later refactor of the package could change, and it loads with Alembic and
SQLAlchemy alone (every other revision does, and the distribution check loads the
revision graph from an unpacked wheel with the package off the import path).
"""

from collections.abc import Sequence
from typing import Any, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "017_checkpoint_history_tenant"
down_revision: Union[str, None] = "016_webhook_outbox"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

#: Tables this migration protects with a policy. Merged with the earlier
#: migrations' lists and compared against ``baselith.core.db.ddl.RLS_PROTECTED_TABLES``
#: by ``tests/unit/test_schema_ownership.py``.
TENANT_SCOPED_TABLES: tuple[str, ...] = ("agent_checkpoint_history",)

POLICY_NAME = "tenant_isolation"
SYSTEM_TENANT_ID = "system"
_TENANT_EXPR = "COALESCE(current_setting('app.tenant_id', true), 'default')"
_PREDICATE = f"(tenant_id = {_TENANT_EXPR} OR {_TENANT_EXPR} = '{SYSTEM_TENANT_ID}')"


#: Parent checkpoint first: the live row is the authority on the run's tenant.
_BACKFILL_FROM_PARENT = """
UPDATE agent_checkpoint_history AS h
   SET tenant_id = c.tenant_id
  FROM agent_checkpoints AS c
 WHERE {window}
   AND c.run_id = h.run_id
   AND h.tenant_id IS DISTINCT FROM c.tenant_id
"""

#: A snapshot whose run no longer has a live row: use what the snapshot says.
_BACKFILL_FROM_DOCUMENT = """
UPDATE agent_checkpoint_history AS h
   SET tenant_id = h.data ->> 'tenant_id'
 WHERE {window}
   AND NULLIF(h.data ->> 'tenant_id', '') IS NOT NULL
   AND h.tenant_id IS DISTINCT FROM h.data ->> 'tenant_id'
   AND NOT EXISTS (
        SELECT 1 FROM agent_checkpoints AS c WHERE c.run_id = h.run_id
   )
"""


#: Rows per backfill batch: small enough that one batch commits in well under a
#: second on a wide table, large enough that the round trips stay negligible.
_BATCH_ROWS = 2_000
#: Where the key-range predicate of one batch goes in the statements above.
_WINDOW = "{window}"
_BACKFILL_STATEMENTS = (_BACKFILL_FROM_PARENT, _BACKFILL_FROM_DOCUMENT)
_INDEX = "ix_checkpoint_history_tenant"

#: The key ``:skip`` rows past the start (or past ``:after``): the batch's end.
_NEXT_KEY = (
    "SELECT run_id FROM agent_checkpoint_history ORDER BY run_id OFFSET :skip LIMIT 1"
)
_NEXT_KEY_AFTER = (
    "SELECT run_id FROM agent_checkpoint_history WHERE run_id > :after "
    "ORDER BY run_id OFFSET :skip LIMIT 1"
)
#: A build that failed part-way leaves an INVALID index of the same name behind.
_INVALID_INDEX = (
    "SELECT 1 FROM pg_index AS i "
    "JOIN pg_class AS c ON c.oid = i.indexrelid "
    "JOIN pg_namespace AS n ON n.oid = c.relnamespace "
    "WHERE c.relname = :name AND n.nspname = current_schema() "
    "AND NOT i.indisvalid"
)


def _offline() -> bool:
    """Alembic's ``--sql`` mode: no connection, so no loop to run."""
    return bool(op.get_context().as_sql)


def _upper_bound(bind: Any, after: str | None, batch_rows: int) -> str | None:
    """The key ``batch_rows`` rows past ``after``, or ``None`` on the last batch."""
    if after is None:
        row = bind.execute(sa.text(_NEXT_KEY), {"skip": batch_rows - 1}).first()
    else:
        row = bind.execute(
            sa.text(_NEXT_KEY_AFTER), {"skip": batch_rows - 1, "after": after}
        ).first()
    return None if row is None else str(row[0])


def _window(after: str | None, upto: str | None) -> tuple[str, dict[str, str]]:
    """The key-range predicate for one batch, and its bound parameters."""
    clauses: list[str] = []
    params: dict[str, str] = {}
    if after is not None:
        clauses.append("h.run_id > :win_after")
        params["win_after"] = after
    if upto is not None:
        clauses.append("h.run_id <= :win_upto")
        params["win_upto"] = upto
    return (" AND ".join(clauses) or "TRUE"), params


def _backfill_in_batches(batch_rows: int = _BATCH_ROWS) -> int:
    """Run the backfill over contiguous key ranges, one commit each.

    Call it inside Alembic's ``autocommit_block`` so each statement commits on
    its own. The ranges together cover the table, so every row is visited once
    per statement; a run's several snapshots share one key and are never split
    across two batches. Every statement writes only rows whose value would change
    (``IS DISTINCT FROM``), so a re-run touches nothing. Offline (``--sql``) the
    plain unbounded statements are emitted.

    Returns:
        The number of rows the statements reported writing.
    """
    if batch_rows < 1:
        raise ValueError("batch_rows must be at least 1")
    if _offline():
        for statement in _BACKFILL_STATEMENTS:
            op.execute(statement.replace(_WINDOW, "TRUE"))
        return 0
    bind = op.get_bind()
    written = 0
    after: str | None = None
    while True:
        upto = _upper_bound(bind, after, batch_rows)
        predicate, params = _window(after, upto)
        for statement in _BACKFILL_STATEMENTS:
            # The statements are module constants and the predicate is assembled
            # from fixed fragments; every value in it is a bound parameter.
            # nosemgrep: python.sqlalchemy.security.audit.avoid-sqlalchemy-text.avoid-sqlalchemy-text
            clause = sa.text(statement.replace(_WINDOW, predicate))
            result = bind.execute(clause, params)
            written += max(int(result.rowcount or 0), 0)
        if upto is None:
            return written
        after = upto


def _create_history_index() -> None:
    """``CREATE INDEX CONCURRENTLY IF NOT EXISTS``, rebuilding an INVALID leftover.

    ``IF NOT EXISTS`` would treat a half-built index as present and the planner
    would keep ignoring it, so one is dropped first. Offline there is nothing to
    probe.
    """
    if not _offline():
        leftover = op.get_bind().execute(sa.text(_INVALID_INDEX), {"name": _INDEX})
        if leftover.first() is not None:
            op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {_INDEX}")
    op.execute(
        f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {_INDEX} "
        "ON agent_checkpoint_history (tenant_id, run_id)"
    )


def upgrade() -> None:
    # The only statement that needs the table's ACCESS EXCLUSIVE lock, and it is
    # metadata-only: the lock is released when the block below commits it.
    op.execute(
        "ALTER TABLE agent_checkpoint_history "
        "ADD COLUMN IF NOT EXISTS tenant_id TEXT NOT NULL DEFAULT 'default'"
    )
    # Alembic commits what precedes the block (releasing the lock), runs the block
    # outside any transaction and opens a fresh one after it.
    with op.get_context().autocommit_block():
        _backfill_in_batches()
        # The tenant purge deletes by tenant; the policy filters on it.
        _create_history_index()

    for table in TENANT_SCOPED_TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"DROP POLICY IF EXISTS {POLICY_NAME} ON {table}")
        op.execute(
            f"CREATE POLICY {POLICY_NAME} ON {table} "
            f"USING {_PREDICATE} "
            f"WITH CHECK {_PREDICATE}"
        )


def downgrade() -> None:
    for table in TENANT_SCOPED_TABLES:
        op.execute(f"DROP POLICY IF EXISTS {POLICY_NAME} ON {table}")
        op.execute(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY")
    op.execute("DROP INDEX IF EXISTS ix_checkpoint_history_tenant")
    op.execute("ALTER TABLE agent_checkpoint_history DROP COLUMN IF EXISTS tenant_id")
