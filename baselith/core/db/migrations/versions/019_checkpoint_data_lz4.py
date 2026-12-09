"""Compress the checkpoint documents with lz4 where the server can

Revision ID: 019_checkpoint_data_lz4
Revises: 018_live_run_partial_indexes
Create Date: 2026-12-09 15:30:00.000000

``agent_checkpoints.data`` and ``agent_checkpoint_history.data`` hold the whole
run document as JSONB, rewritten on every step and copied once per saved
version into the history table. PostgreSQL compresses a value that large (it is
moved out of line, "TOASTed") with ``pglz`` by default; from PostgreSQL 14 the
column can use ``lz4`` instead, which compresses and above all decompresses
several times faster for a similar ratio, and these two columns are written and
read on the run's hot path.

``ALTER COLUMN ... SET COMPRESSION`` changes only how values written **from now
on** are compressed: nothing is rewritten, and existing rows keep decompressing
with whatever compressed them (each value records its method). So it is a
catalog change, instant at any table size.

**Guarded twice, and a no-op where it cannot apply.** The statement exists only
from PostgreSQL 14, and only a build configured ``--with-lz4`` accepts the
method; a managed service on 13, or a build without the library, would fail the
whole boot on it. The ``DO`` block asks the server first
(``pg_settings.enumvals`` of ``default_toast_compression`` lists exactly the
methods this build has; the row does not exist before 14) and runs the ``ALTER``
through ``EXECUTE`` so that an older server never parses it. Where lz4 is
missing the migration does nothing and says so nowhere: the columns simply keep
``pglz``. The database-wide ``default_toast_compression`` is not touched.

``downgrade()`` returns the two columns to the database default. Values already
written stay lz4-compressed (PostgreSQL reads them regardless), so downgrading
never needs a rewrite either.
"""

from collections.abc import Sequence
from typing import Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "019_checkpoint_data_lz4"
down_revision: Union[str, None] = "018_live_run_partial_indexes"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_COLUMNS: tuple[tuple[str, str], ...] = (
    ("agent_checkpoints", "data"),
    ("agent_checkpoint_history", "data"),
)

_HAS_LZ4 = (
    "EXISTS (SELECT 1 FROM pg_settings "
    "WHERE name = 'default_toast_compression' AND 'lz4' = ANY(enumvals))"
)


def _alter_all(method: str) -> str:
    """One ``DO`` block applying ``SET COMPRESSION <method>`` to every column."""
    statements = "\n        ".join(
        f"EXECUTE 'ALTER TABLE {table} ALTER COLUMN {column} SET COMPRESSION {method}';"
        for table, column in _COLUMNS
    )
    return f"""
    DO $$
    BEGIN
        IF {_HAS_LZ4} THEN
        {statements}
        END IF;
    END
    $$
    """


def upgrade() -> None:
    op.execute(_alter_all("lz4"))


def downgrade() -> None:
    op.execute(_alter_all("default"))
