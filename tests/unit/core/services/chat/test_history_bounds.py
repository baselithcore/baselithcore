"""Size bounds on the replayed history: one message, and the whole of it."""

from __future__ import annotations

from typing import Any

import pytest

from baselith.core.services.chat.utils.history import ChatHistoryManager

pytestmark = pytest.mark.unit


class _Cache:
    def __init__(self, turns: list[dict[str, str]]) -> None:
        self.payload = {"turns": turns}

    async def get(self, key: str) -> Any:
        return self.payload

    async def set(self, key: str, value: Any) -> None:
        self.payload = value


def _turns(count: int, size: int) -> list[dict[str, str]]:
    return [{"query": f"q{i}", "answer": f"{i}" * size} for i in range(count)]


async def test_a_long_message_loses_its_middle_not_its_ends() -> None:
    answer = "START" + "x" * 5000 + "END"
    cache = _Cache([{"query": "q", "answer": answer}])
    manager = ChatHistoryManager(cache, max_turns=6, max_message_chars=1000)

    turns, text = await manager.load("c")

    assert turns[0]["answer"].startswith("START") and turns[0]["answer"].endswith("END")
    assert "4008 characters left out" in text
    assert len(text) < 1200
    assert cache.payload["turns"][0]["answer"] == answer, "the stored turn stays whole"


async def test_the_oldest_turns_go_first_and_the_newest_always_stays() -> None:
    manager = ChatHistoryManager(_Cache(_turns(6, 400)), max_turns=6, max_chars=1000)
    turns, _ = await manager.load("c")
    assert [turn["query"] for turn in turns] == ["q4", "q5"]

    tiny = ChatHistoryManager(_Cache(_turns(6, 400)), max_turns=6, max_chars=100)
    turns, _ = await tiny.load("c")
    assert [turn["query"] for turn in turns] == ["q5"]


async def test_without_bounds_everything_is_replayed() -> None:
    manager = ChatHistoryManager(_Cache(_turns(6, 9000)), max_turns=6)
    turns, _ = await manager.load("c")
    assert turns == _turns(6, 9000)
