"""Drop the two btree indexes on the text of a feedback question

Revision ID: 021_drop_feedback_query_idx
Revises: 020_user_memories
Create Date: 2026-12-23 13:00:00.000000

A btree entry cannot be longer than 2,704 bytes. ``chat_feedback.query`` holds
the question as the user typed it, up to 8,000 characters
(``baselith.core.models.chat.FeedbackRequest``), and two indexes carried that
text whole: ``idx_chat_feedback_query (query)`` from 001 and
``idx_chat_feedback_tenant_query (tenant_id, query)`` from 004. Feedback on a
long question therefore passed validation and then failed at the ``INSERT``
with SQLSTATE 54000 ("index row size ... exceeds btree version 4 maximum
2704"), and the row was lost. On PostgreSQL 16 a 2,000-character question was
stored and one of 3,000 was not (the value is compressed first, so the exact
length depends on the text).

Nothing needs either index. No statement looks a question up by its text. The
only reader of the column as a key is the analytics ``GROUP BY query``
(``baselith.core.db.feedback``), which filters on ``tenant_id`` and has to visit
the table for the other columns anyway: over 300,000 rows on PostgreSQL 16 it
chose the same plan with and without them (59 ms and 58 ms). So they are dropped
rather than rebuilt over a digest or a prefix; every feedback row also becomes
cheaper to write.

**The drop is brief but takes an exclusive lock.** ``DROP INDEX`` waits for
statements in flight on ``chat_feedback`` and then only removes files, whatever
the size. ``env.py`` sets ``lock_timeout``, so a migration that cannot get the
lock fails fast instead of queueing every reader behind itself.

**Not reversed by** ``downgrade()``. Once a question longer than the limit is
stored, ``CREATE INDEX`` over the column fails with the same error, so putting
the indexes back would block the downgrade exactly where the fix had been of
use. The earlier code runs unchanged without them.
"""

from collections.abc import Sequence
from typing import Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "021_drop_feedback_query_idx"
down_revision: Union[str, None] = "020_user_memories"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

#: Every index whose key holds the unbounded question text.
INDEXES: tuple[str, ...] = (
    "idx_chat_feedback_query",
    "idx_chat_feedback_tenant_query",
)


def upgrade() -> None:
    for name in INDEXES:
        op.execute(f"DROP INDEX IF EXISTS {name}")


def downgrade() -> None:
    # Deliberately empty: one stored question over the btree limit makes both
    # indexes unbuildable, and no version of the code needs them.
    pass
