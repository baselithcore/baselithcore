"""Create user_memories and user_memory_settings

Revision ID: 020_user_memories
Revises: 019_checkpoint_data_lz4
Create Date: 2026-12-22 23:55:00.000000

Backing for :mod:`baselith.core.services.user_memory`: the facts users state
about themselves in conversation, learned only for a tenant that switched the
feature on.

``user_memories`` is one row per fact. ``updated_at`` is when the user last
stated it, and the expiry (``USER_MEMORY_RETENTION_DAYS``) counts from there; no
expiry date is stored, so a shorter horizon applies to rows already written.
``content_key`` is a digest of the folded text: the unique key makes a fact said
twice, or learned by two replicas at once, one row.

``user_memory_settings`` holds the switches. The row with an empty ``user_id``
is the tenant's (no row means off) and the others are the users' (no row means
on): ``enabled`` is the user's own, ``restricted`` an administrator's, set on a
data-subject request. ``cleared_at`` is when the user's memories were last all
deleted: a message still being read at that moment is not saved afterwards. The
daily sweep removes a user's row once it says nothing.

Two indexes, for the two ways the table is read. The unique key leads with
``(tenant_id, user_id)``, which is every read and delete for one user (at most a
few hundred rows, sorted in memory). ``ix_user_memories_updated_at`` serves the
daily sweep, which asks for old rows of every tenant.

Both tables are tenant-scoped and born with the row-level-security policy and
the system-tenant escape that 010 added. Nothing creates them at runtime.
"""

from collections.abc import Sequence
from typing import Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "020_user_memories"
down_revision: Union[str, None] = "019_checkpoint_data_lz4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

#: Tables this migration protects with a policy. Merged with the earlier
#: migrations' lists and compared against ``baselith.core.db.ddl.RLS_PROTECTED_TABLES``
#: by ``tests/unit/test_schema_ownership.py``.
TENANT_SCOPED_TABLES: tuple[str, ...] = ("user_memories", "user_memory_settings")

POLICY_NAME = "tenant_isolation"
SYSTEM_TENANT_ID = "system"
_TENANT_EXPR = "COALESCE(current_setting('app.tenant_id', true), 'default')"
_PREDICATE = f"(tenant_id = {_TENANT_EXPR} OR {_TENANT_EXPR} = '{SYSTEM_TENANT_ID}')"


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS user_memories (
            id TEXT PRIMARY KEY,
            tenant_id TEXT NOT NULL DEFAULT 'default',
            user_id TEXT NOT NULL,
            topic TEXT NOT NULL,
            content TEXT NOT NULL,
            content_key TEXT NOT NULL,
            conversation_id TEXT,
            created_at DOUBLE PRECISION NOT NULL,
            updated_at DOUBLE PRECISION NOT NULL
        )
        """
    )
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_user_memories_owner_content "
        "ON user_memories (tenant_id, user_id, content_key)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_user_memories_updated_at "
        "ON user_memories (updated_at)"
    )
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS user_memory_settings (
            tenant_id TEXT NOT NULL DEFAULT 'default',
            user_id TEXT NOT NULL DEFAULT '',
            enabled BOOLEAN NOT NULL,
            restricted BOOLEAN NOT NULL DEFAULT false,
            updated_by TEXT,
            updated_at DOUBLE PRECISION NOT NULL,
            cleared_at DOUBLE PRECISION,
            PRIMARY KEY (tenant_id, user_id)
        )
        """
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
    op.execute("DROP TABLE IF EXISTS user_memory_settings")
    # Its indexes go with it.
    op.execute("DROP TABLE IF EXISTS user_memories")
