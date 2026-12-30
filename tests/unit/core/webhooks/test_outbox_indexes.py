"""The outbox statements spell the predicates of its partial indexes.

PostgreSQL uses a partial index only when it can prove the ``WHERE`` implies the
index predicate, which it cannot for a bound value on a generic plan: the gauge
would then read every dead-lettered event, twice a minute, in every process.
"""

from __future__ import annotations

from typing import Any

import pytest

from baselith.core.webhooks import outbox_postgres
from baselith.core.webhooks.outbox import OutboxState
from baselith.core.webhooks.outbox_postgres import PostgresOutbox


class _Cursor:
    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []

    async def __aenter__(self) -> _Cursor:
        return self

    async def __aexit__(self, *_: Any) -> None:
        return None

    async def execute(self, *args: Any) -> None:
        self.calls.append(args)

    async def fetchone(self) -> tuple[int]:
        return (7,)


@pytest.mark.parametrize("state", list(OutboxState))
async def test_every_state_is_counted_through_its_own_index(
    monkeypatch: pytest.MonkeyPatch, state: OutboxState
) -> None:
    cursor = _Cursor()
    monkeypatch.setattr(outbox_postgres, "get_async_cursor", lambda: cursor)

    assert await PostgresOutbox().count(state) == 7
    ((statement,),) = cursor.calls  # no parameters
    assert f"WHERE status = '{state.value}'" in statement


def test_the_purge_spells_the_same_predicate() -> None:
    assert "status = 'dead'" in outbox_postgres._PURGE_DEAD
