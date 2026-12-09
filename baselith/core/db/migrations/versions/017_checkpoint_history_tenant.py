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
commit each, :func:`baselith.core.db.migration_ops.backfill_in_batches`), the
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
"""

from collections.abc import Sequence
from typing import Union

from alembic import op

from baselith.core.db.migration_ops import (
    autocommit,
    backfill_in_batches,
    create_index_concurrently,
)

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


def upgrade() -> None:
    # The only statement that needs the table's ACCESS EXCLUSIVE lock, and it is
    # metadata-only: the lock is released when the block below commits it.
    op.execute(
        "ALTER TABLE agent_checkpoint_history "
        "ADD COLUMN IF NOT EXISTS tenant_id TEXT NOT NULL DEFAULT 'default'"
    )
    with autocommit():
        backfill_in_batches(
            "agent_checkpoint_history",
            "run_id",
            (_BACKFILL_FROM_PARENT, _BACKFILL_FROM_DOCUMENT),
            alias="h",
        )
        # The tenant purge deletes by tenant; the policy filters on it.
        create_index_concurrently(
            "ix_checkpoint_history_tenant",
            "agent_checkpoint_history",
            "tenant_id, run_id",
        )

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
