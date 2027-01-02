"""Resumptions without progress, counted on agent_checkpoints

Revision ID: 023_checkpoint_resume_attempts
Revises: 022_outbox_dead_index
Create Date: 2027-01-01 18:00:00.000000

A run that takes its process down leaves its checkpoint ``running``, and crash
recovery resumed it at every sweep, losing a replica each time. The recovery
claim now adds one to ``resume_attempts`` before the run executes again, a
completed step puts it back to zero, and a run past the limit
(``ORCHESTRATOR_RECOVERY_MAX_RESUME_ATTEMPTS``) is failed.

It is a column and not only a key of ``data`` because the claim must increment it
in the same conditional ``UPDATE`` that takes the lease, and like ``version`` and
``owner`` it is authoritative over the copy inside the document.

The default is a constant, so ``ADD COLUMN`` is a catalog-only change (no table
rewrite) and every existing row reads as zero. It has no index: the recovery
sweep reads it for runs it already found by status, and every claim would pay for
the index with a non-HOT update. The previous release names its columns in every
statement, so it runs against this table unchanged.
``IF NOT EXISTS`` makes this a no-op where the store's runtime DDL
(``DB_RUNTIME_DDL=true``) already added the column.
"""

from collections.abc import Sequence
from typing import Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "023_checkpoint_resume_attempts"
down_revision: Union[str, None] = "022_outbox_dead_index"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE agent_checkpoints "
        "ADD COLUMN IF NOT EXISTS resume_attempts INTEGER NOT NULL DEFAULT 0"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE agent_checkpoints DROP COLUMN IF EXISTS resume_attempts")
