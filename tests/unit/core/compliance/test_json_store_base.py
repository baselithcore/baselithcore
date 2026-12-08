"""The public JSON-store base: what a subclass with its own table can rely on.

The stores that exercised the insert-once and the read-modify-write helpers were
removed from this package; the base they stood on is public, so its contract is pinned here
with a small store of its own.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from baselith.core.compliance.persistence import RecordExistsError, SQLiteJsonStore


@dataclass
class _Counter:
    id: str
    value: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "value": self.value}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> _Counter:
        return cls(id=data["id"], value=data["value"])


class _CounterStore(SQLiteJsonStore):
    _TABLE = "counters"

    async def save(self, counter: _Counter) -> None:
        await self._save(counter.id, counter.to_dict())

    async def add(self, counter: _Counter) -> None:
        await self._add(counter.id, counter.to_dict())

    async def get(self, counter_id: str) -> _Counter | None:
        return await self._load(counter_id, _Counter.from_dict)

    async def bump(self, counter_id: str, by: int = 1) -> tuple[_Counter, int] | None:
        def change(counter: _Counter) -> int:
            counter.value += by
            return counter.value

        return await asyncio.to_thread(
            self._mutate, counter_id, _Counter.from_dict, _Counter.to_dict, change
        )


@pytest.fixture
def store(tmp_path: Path):
    opened = _CounterStore(tmp_path / "counters.db")
    yield opened
    opened.close()


async def test_an_insert_only_record_cannot_be_written_twice(store) -> None:
    await store.add(_Counter("a", 1))

    with pytest.raises(RecordExistsError):
        await store.add(_Counter("a", 2))

    assert (await store.get("a")).value == 1


async def test_concurrent_read_modify_writes_lose_nothing(store) -> None:
    await store.save(_Counter("a"))

    await asyncio.gather(*(store.bump("a") for _ in range(40)))

    assert (await store.get("a")).value == 40


async def test_a_read_modify_write_of_a_missing_record_is_none(store) -> None:
    assert await store.bump("missing") is None


async def test_a_failing_change_rolls_back_and_propagates(store) -> None:
    await store.save(_Counter("a", 5))

    def boom(counter: _Counter) -> None:
        counter.value = 99
        raise RuntimeError("no")

    with pytest.raises(RuntimeError):
        await asyncio.to_thread(
            store._mutate, "a", _Counter.from_dict, _Counter.to_dict, boom
        )

    assert (await store.get("a")).value == 5
    # The write lock was released: the next writer is not blocked.
    assert (await store.bump("a")) is not None
