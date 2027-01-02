"""What every execution loop guarantees, checked by running every loop.

Each test runs one real loop with a scripted model and one thing going wrong, and
looks at what the loop did: whether it stopped, what it called afterwards and what
it told its caller or its model. Nothing here reads source code.

A guarantee a loop does not give yet is listed in ``known_exceptions.json``. That
list only gets shorter: a listed case that holds fails here until its entry is
removed, and so does a case that stops holding.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest

from .guarantees import GUARANTEES, BrokenGuarantee
from .matrix import (
    CELLS,
    EXCEPTIONS_PATH,
    LOOPS,
    Cell,
    exceptions,
    known_exceptions,
    table,
)

pytestmark = pytest.mark.contract

#: How many exceptions are left. Lower it with every entry removed; an entry is
#: not added to make a loop pass, so it is never raised.
EXCEPTIONS_LEFT = 0

PAGE = (
    Path(__file__).resolve().parents[3]
    / "mkdocs-site/docs/architecture/execution-loop-contract.md"
)


async def hold_to_contract(cell: Cell, known: dict[str, dict[str, str]]) -> None:
    """Check ``cell``, expecting it to fail exactly when it is a known exception."""
    try:
        await cell.guarantee.check(cell.loop, cell.case)
    except BrokenGuarantee:
        if cell.key not in known:
            raise
        return
    assert cell.key not in known, (
        f"{cell.key} holds now: remove it from {EXCEPTIONS_PATH.name}, lower "
        f"EXCEPTIONS_LEFT and update {PAGE.name}"
    )


@pytest.mark.parametrize("cell", CELLS, ids=lambda cell: cell.key)
async def test_loop_keeps_the_guarantee(cell: Cell) -> None:
    await hold_to_contract(cell, known_exceptions())


def test_every_guarantee_is_asked_of_every_loop() -> None:
    names = {guarantee.name for guarantee in GUARANTEES}
    for loop in LOOPS:
        asked = {cell.guarantee.name for cell in CELLS if cell.loop is loop}
        excused = {name for name, why in loop.not_applicable.items() if why.strip()}
        assert asked | excused == names, loop.name
        assert not asked & excused, loop.name


def test_loops_have_their_own_names() -> None:
    assert len({loop.name for loop in LOOPS}) == len(LOOPS)


def test_the_list_of_exceptions_only_gets_shorter() -> None:
    known = known_exceptions()

    assert len(known) == EXCEPTIONS_LEFT
    assert not set(known) - {cell.key for cell in CELLS}, "no such case"
    for key, entry in known.items():
        assert set(entry) == {"because", "until"}, key
        assert all(text.strip() for text in entry.values()), key


def _cell(key: str) -> Cell:
    return next(cell for cell in CELLS if cell.key == key)


async def test_an_exception_that_holds_has_to_go() -> None:
    cell = _cell("agent/budget/model")
    entry = {"because": "it did not", "until": "it does"}

    with pytest.raises(AssertionError, match="holds now: remove it"):
        await hold_to_contract(cell, {cell.key: entry})


async def test_a_broken_guarantee_needs_an_exception() -> None:
    """The checks really can fail: a loop that swallows everything breaks them."""

    async def swallow(script: object) -> str:
        for _ in range(3):
            try:
                await script.recorded_work("any")  # type: ignore[attr-defined]
            except Exception:
                continue
        return "all done"

    careless = replace(_cell("engineered_loop/budget/model").loop, run=swallow)
    careless = replace(
        careless, says_failed=lambda _v: False, says_over_budget=lambda _v: False
    )
    for key in (
        "engineered_loop/provider_failure/model",
        "engineered_loop/budget/model",
        "engineered_loop/budget/tool",
        "engineered_loop/approval/tool",
        "engineered_loop/lost_lease/tool",
        "engineered_loop/stop/model",
    ):
        with pytest.raises(BrokenGuarantee):
            await hold_to_contract(replace(_cell(key), loop=careless), {})


@pytest.mark.parametrize("part", [table, exceptions], ids=["table", "exceptions"])
def test_the_page_shows_this_matrix(part: Callable[[], list[str]]) -> None:
    expected = "\n".join(part())

    assert f"\n\n{expected}\n\n" in PAGE.read_text(encoding="utf-8"), (
        f"{PAGE.name} is out of date. It should hold:\n{expected}"
    )


def test_the_page_says_why_a_guarantee_is_not_asked() -> None:
    page = PAGE.read_text(encoding="utf-8")
    reasons = {why for loop in LOOPS for why in loop.not_applicable.values()}

    assert not [why for why in reasons if why not in page]
