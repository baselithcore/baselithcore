"""``LoopBudget.exhausted``: which cap has already been passed, without raising."""

from __future__ import annotations

import time

import pytest

from baselith.core.orchestration.limits import (
    BudgetExceededError,
    LoopBudget,
    LoopLimits,
)

pytestmark = pytest.mark.unit


def _budget(**caps: object) -> LoopBudget:
    return LoopBudget(limits=LoopLimits(**caps))  # type: ignore[arg-type]


def test_a_fresh_budget_has_passed_nothing() -> None:
    assert LoopBudget().exhausted() is None


def test_a_cap_that_is_reached_but_not_passed_is_not_exhausted() -> None:
    budget = _budget(max_tool_calls=2)
    budget.record_tool_call()
    budget.record_tool_call()

    assert budget.exhausted() is None


@pytest.mark.parametrize(
    ("caps", "spend", "reason"),
    [
        ({"max_iterations": 1}, lambda b: (b.tick(), b.tick()), "max_iterations"),
        (
            {"max_tool_calls": 1},
            lambda b: (b.record_tool_call(), b.record_tool_call()),
            "max_tool_calls",
        ),
        ({"budget_usd": 0.1}, lambda b: b.charge(0.2), "budget_usd"),
        ({"max_tokens": 10}, lambda b: b.record_tokens(11), "max_tokens"),
    ],
)
def test_it_names_the_cap_the_raising_check_named(
    caps: dict[str, object], spend: object, reason: str
) -> None:
    budget = _budget(**caps)

    with pytest.raises(BudgetExceededError) as raised:
        spend(budget)  # type: ignore[operator]

    assert budget.exhausted() == raised.value.reason == reason


def test_a_passed_deadline_is_exhausted() -> None:
    budget = _budget(max_seconds=0.01)
    time.sleep(0.03)

    assert budget.exhausted() == "max_seconds"


def test_a_disabled_cap_is_never_passed() -> None:
    budget = _budget(max_tokens=None, max_seconds=None)
    budget.record_tokens(10**9)

    assert budget.exhausted() is None


def test_an_enclosing_budget_that_ran_out_counts() -> None:
    parent = _budget(budget_usd=0.1)
    child = LoopBudget(limits=LoopLimits(), parent=parent)

    with pytest.raises(BudgetExceededError):
        child.charge(0.2)

    assert child.exhausted() == "budget_usd"


def test_a_child_that_ran_out_alone_leaves_the_parent_inside_its_caps() -> None:
    parent = _budget(max_iterations=50)
    child = LoopBudget(limits=LoopLimits(max_iterations=1), parent=parent)
    child.tick()
    with pytest.raises(BudgetExceededError):
        child.tick()

    assert child.exhausted() == "max_iterations"
    assert parent.exhausted() is None


def test_it_never_changes_a_counter() -> None:
    budget = _budget(max_iterations=1)
    budget.tick()
    before = budget.snapshot()

    budget.exhausted()

    after = budget.snapshot()
    assert (after.iterations, after.tool_calls, after.cost_usd, after.tokens) == (
        before.iterations,
        before.tool_calls,
        before.cost_usd,
        before.tokens,
    )
