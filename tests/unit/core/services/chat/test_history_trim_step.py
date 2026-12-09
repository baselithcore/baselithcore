"""History window that advances in steps, so its start stays put between steps.

A window that drops its oldest turn on every request moves the start of the
conversation prefix every time, so a provider's prompt cache can never read it
back. Dropping several turns at once keeps the start fixed until the next drop.
"""

from __future__ import annotations

from itertools import pairwise

import pytest

from baselith.core.services.chat.utils.history import ChatHistoryManager


class _Cache:
    def __init__(self) -> None:
        self.data: dict[str, object] = {}

    async def get(self, key):
        return self.data.get(key)

    async def set(self, key, value):
        self.data[key] = value


async def _run(manager: ChatHistoryManager, turns: int) -> list[list[str]]:
    """Append ``turns`` turns; return the queries visible before each append."""
    seen: list[list[str]] = []
    for n in range(1, turns + 1):
        loaded, _ = await manager.load("c")
        seen.append([t["query"] for t in loaded])
        await manager.append_turn("c", loaded, f"q{n}", f"a{n}")
    return seen


@pytest.mark.asyncio
async def test_the_default_still_drops_one_turn_at_a_time() -> None:
    seen = await _run(ChatHistoryManager(_Cache(), max_turns=3), 6)

    assert seen[3] == ["q1", "q2", "q3"]
    assert seen[4] == ["q2", "q3", "q4"]
    assert seen[5] == ["q3", "q4", "q5"]


@pytest.mark.asyncio
async def test_a_step_keeps_the_start_of_the_window_fixed_between_drops() -> None:
    seen = await _run(ChatHistoryManager(_Cache(), max_turns=6, trim_step=3), 14)

    starts = [window[0] for window in seen if window]
    # Never more than max_turns, and the first turn of the window changes only
    # once every ``step`` requests after the window first fills.
    assert max(len(w) for w in seen) == 6
    assert min(len(w) for w in seen[7:]) >= 4
    changes = sum(1 for a, b in pairwise(starts) if a != b)
    assert changes <= 3


@pytest.mark.asyncio
async def test_a_step_never_empties_the_window() -> None:
    seen = await _run(ChatHistoryManager(_Cache(), max_turns=2, trim_step=9), 6)

    assert all(len(w) >= 1 for w in seen[1:])
    assert max(len(w) for w in seen) <= 2


@pytest.mark.asyncio
async def test_the_summary_absorbs_a_whole_step_at_once() -> None:
    manager = ChatHistoryManager(
        _Cache(), max_turns=4, trim_step=2, summary_enabled=True
    )
    await _run(manager, 5)

    turns, text = await manager.load("c")

    assert [t["query"] for t in turns] == ["q3", "q4", "q5"]
    assert "q1" in text and "q2" in text  # both dropped turns were summarised


@pytest.mark.asyncio
async def test_a_step_below_one_is_treated_as_one() -> None:
    seen = await _run(ChatHistoryManager(_Cache(), max_turns=3, trim_step=0), 5)

    assert seen[4] == ["q2", "q3", "q4"]
