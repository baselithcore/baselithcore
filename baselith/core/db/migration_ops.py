"""Building blocks for hand-written migrations that must not hold a lock for long.

A migration runs in one transaction (``env.py``), and a transaction keeps every
lock it takes until it commits. The costly shape is therefore not the statement
that is slow, but the ``ALTER TABLE`` *before* it: ``ADD COLUMN`` takes an
``ACCESS EXCLUSIVE`` lock for a moment, and the transaction then carries that
lock through a full-table backfill and an index build, so every read and write
of the table queues behind it for the duration.

Three helpers cover the replacement:

* :func:`autocommit` — run statements outside any transaction. Alembic commits
  what precedes the block (releasing the locks), runs the block on an
  ``AUTOCOMMIT`` connection, and opens a fresh transaction afterwards. Everything
  before the block is committed unconditionally, so a migration that uses it
  must be idempotent end to end (every migration here already is).
* :func:`backfill_in_batches` — an ``UPDATE`` split into bounded key ranges, one
  commit each, so no statement holds row locks across the table and a
  concurrent writer waits for one batch rather than the whole backfill.
* :func:`create_index_concurrently` — ``CREATE INDEX CONCURRENTLY``, which takes
  only a ``SHARE UPDATE EXCLUSIVE`` lock and lets writers carry on. A build that
  failed (a deadlock, a lock timeout) leaves an ``INVALID`` index behind, which
  ``IF NOT EXISTS`` would then treat as present; the helper drops it first, so a
  re-run rebuilds instead of silently keeping an index the planner ignores.

All three degrade to the plain statements in Alembic's offline (``--sql``) mode,
where there is no connection to loop on.

``env.py`` hands Alembic a connection with no transaction open, which is what
lets :func:`autocommit` work: Alembic must own the transaction to be able to
commit it.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from typing import Any

import sqlalchemy as sa
from alembic import op

__all__ = [
    "DEFAULT_BATCH_ROWS",
    "autocommit",
    "backfill_in_batches",
    "create_index_concurrently",
]

#: Rows per backfill batch: small enough that one batch commits in well under
#: a second on a wide table, large enough that the round trips stay negligible.
DEFAULT_BATCH_ROWS = 2_000

#: Marker a backfill statement carries where the key-range predicate goes.
WINDOW = "{window}"


@contextmanager
def autocommit() -> Iterator[None]:
    """Run the enclosed statements outside any transaction.

    Alembic commits everything before the block, switches the connection to
    ``AUTOCOMMIT`` for it, and starts a new transaction afterwards. Use it for
    ``CREATE INDEX CONCURRENTLY`` and for work that should commit as it goes.
    """
    with op.get_context().autocommit_block():
        yield


def _offline() -> bool:
    return bool(op.get_context().as_sql)


def _upper_bound(
    bind: Any, table: str, key: str, after: str | None, batch_rows: int
) -> str | None:
    """The key ``batch_rows`` rows past ``after``, or ``None`` on the last batch."""
    where = f"WHERE {key} > :after " if after is not None else ""
    row = bind.execute(
        sa.text(
            f"SELECT {key} FROM {table} {where}"  # noqa: S608  # nosec B608
            f"ORDER BY {key} OFFSET :skip LIMIT 1"
        ),
        {"skip": batch_rows - 1, **({"after": after} if after is not None else {})},
    ).first()
    return None if row is None else str(row[0])


def _window(
    key: str, after: str | None, upto: str | None
) -> tuple[str, dict[str, str]]:
    """The key-range predicate for one batch, and its bound parameters."""
    clauses: list[str] = []
    params: dict[str, str] = {}
    if after is not None:
        clauses.append(f"{key} > :win_after")
        params["win_after"] = after
    if upto is not None:
        clauses.append(f"{key} <= :win_upto")
        params["win_upto"] = upto
    return (" AND ".join(clauses) or "TRUE"), params


def backfill_in_batches(
    table: str,
    key: str,
    statements: Sequence[str],
    *,
    alias: str | None = None,
    batch_rows: int = DEFAULT_BATCH_ROWS,
) -> int:
    """Run ``UPDATE`` statements over ``table`` one key range at a time.

    Each statement carries the marker ``{window}`` in its ``WHERE`` clause; it is
    replaced with a predicate bounding ``key`` to the batch. The ranges are
    contiguous and together cover the table, so every row is visited exactly
    once per statement and the work is linear in the table size. Every statement
    must write only rows whose value would change (``IS DISTINCT FROM``), which
    makes a re-run touch nothing. Call it inside :func:`autocommit`, so each
    statement commits on its own.

    Args:
        table: The table to scan.
        key: Its ordering column (indexed; text), unqualified.
        statements: ``UPDATE`` statements using ``{window}``.
        alias: The alias the statements give ``table``, when they use one — the
            predicate must name the column the way the statement does.
        batch_rows: Target rows per batch. A key shared by several rows (a run
            with several snapshots) is never split across two batches, so a batch
            can run a little over.

    Returns:
        The number of rows the statements reported writing.
    """
    if batch_rows < 1:
        raise ValueError("batch_rows must be at least 1")
    qualified = f"{alias}.{key}" if alias else key
    if _offline():
        for statement in statements:
            op.execute(statement.replace(WINDOW, "TRUE"))
        return 0
    bind = op.get_bind()
    written = 0
    after: str | None = None
    while True:
        upto = _upper_bound(bind, table, key, after, batch_rows)
        predicate, params = _window(qualified, after, upto)
        for statement in statements:
            result = bind.execute(sa.text(statement.replace(WINDOW, predicate)), params)
            written += max(int(result.rowcount or 0), 0)
        if upto is None:
            return written
        after = upto


def _invalid_index_exists(bind: Any, name: str) -> bool:
    row = bind.execute(
        sa.text(
            "SELECT 1 FROM pg_index AS i "
            "JOIN pg_class AS c ON c.oid = i.indexrelid "
            "JOIN pg_namespace AS n ON n.oid = c.relnamespace "
            "WHERE c.relname = :name AND n.nspname = current_schema() "
            "AND NOT i.indisvalid"
        ),
        {"name": name},
    ).first()
    return row is not None


def create_index_concurrently(
    name: str, table: str, columns: str, *, where: str | None = None
) -> None:
    """Create an index without blocking writers; call it inside :func:`autocommit`.

    ``CREATE INDEX CONCURRENTLY IF NOT EXISTS``, preceded by a drop of any
    ``INVALID`` leftover of the same name (a previous build that failed part-way
    leaves one; ``IF NOT EXISTS`` would then skip the rebuild and the planner
    would keep ignoring the index).

    Args:
        name: Index name.
        table: Table name.
        columns: The column list, as it goes between the parentheses.
        where: Optional partial-index predicate, without the ``WHERE`` keyword.
    """
    if not _offline() and _invalid_index_exists(op.get_bind(), name):
        op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")
    predicate = f" WHERE {where}" if where else ""
    op.execute(
        f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {name} ON {table} ({columns}){predicate}"
    )
