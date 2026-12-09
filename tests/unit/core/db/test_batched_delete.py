"""``delete_in_batches``: a sweep as a loop of bounded, separately committed statements.

The connection is faked (the suite mocks psycopg): each ``connect()`` call hands
out a cursor that reports the next scripted row count, which is also how the
tests count commits, since the pool is autocommit and one checkout is one
statement and one commit.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any

import pytest

from baselith.core.db import batched_delete
from baselith.core.db.batched_delete import delete_in_batches

SQL = "DELETE FROM t WHERE id IN (SELECT id FROM t WHERE x < %s LIMIT %s)"


class _Pool:
    def __init__(self, rowcounts: list[int], fail_at: int | None = None) -> None:
        self.rowcounts = list(rowcounts)
        self.fail_at = fail_at
        self.executed: list[tuple[str, tuple[Any, ...]]] = []
        self.checkouts = 0

    @asynccontextmanager
    async def connect(self):  # type: ignore[no-untyped-def]
        self.checkouts += 1
        pool = self

        class _Cur:
            rowcount = 0

            async def execute(self, sql: str, params: tuple[Any, ...]) -> None:
                if pool.fail_at == pool.checkouts:
                    raise RuntimeError("statement timeout")
                pool.executed.append((sql, params))
                self.rowcount = pool.rowcounts.pop(0)

        yield _Cur()


async def test_it_loops_until_a_batch_comes_back_short() -> None:
    pool = _Pool([100, 100, 100, 40])

    total = await delete_in_batches(
        SQL, (7,), batch_rows=100, cursor_factory=pool.connect
    )

    assert total == 340
    assert pool.checkouts == 4  # one checkout, hence one commit, per batch
    assert all(params == (7, 100) for _, params in pool.executed)


async def test_an_empty_table_costs_one_statement() -> None:
    pool = _Pool([0])

    assert (
        await delete_in_batches(SQL, (1,), batch_rows=100, cursor_factory=pool.connect)
        == 0
    )
    assert pool.checkouts == 1


async def test_a_batch_exactly_the_size_asks_again_to_confirm_nothing_is_left() -> None:
    pool = _Pool([100, 0])

    assert (
        await delete_in_batches(SQL, (), batch_rows=100, cursor_factory=pool.connect)
        == 100
    )
    assert pool.checkouts == 2


async def test_progress_reports_each_committed_batch_even_when_a_later_one_fails() -> (
    None
):
    pool = _Pool([50, 50], fail_at=3)
    seen: list[int] = []

    with pytest.raises(RuntimeError, match="statement timeout"):
        await delete_in_batches(
            SQL, (), batch_rows=50, progress=seen.append, cursor_factory=pool.connect
        )

    # An erasure receipt built from ``progress`` still counts the committed rows.
    assert seen == [50, 50]


async def test_an_unknown_row_count_is_never_surfaced_as_negative() -> None:
    pool = _Pool([-1])

    assert (
        await delete_in_batches(SQL, (), batch_rows=10, cursor_factory=pool.connect)
        == 0
    )


async def test_the_loop_is_bounded_so_a_refilling_table_cannot_spin_forever() -> None:
    pool = _Pool([10] * 5)

    total = await delete_in_batches(
        SQL, (), batch_rows=10, max_batches=5, cursor_factory=pool.connect
    )

    assert total == 50 and pool.checkouts == 5


async def test_the_batch_size_comes_from_the_retention_setting_by_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from baselith.core.config.retention import RetentionConfig

    monkeypatch.setattr(
        "baselith.core.config.retention.get_retention_config",
        lambda: RetentionConfig(RETENTION_DELETE_BATCH_ROWS=250),
    )
    pool = _Pool([3])

    await delete_in_batches(SQL, (), cursor_factory=pool.connect)

    assert pool.executed[0][1] == (250,)


async def test_the_default_cursor_is_the_shared_pool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pool = _Pool([0])
    monkeypatch.setattr(batched_delete, "get_async_cursor", pool.connect)

    await delete_in_batches(SQL, (), batch_rows=10)

    assert pool.checkouts == 1
