"""The audit budget charges its two windows in one round trip.

A row used to be held against its source's window and then, in a second round
trip, against the outcome's ceiling. :meth:`RateLimiter.charge_pair` does both in
one: the ceiling is charged only when the source admits the row (so one noisy
source cannot spend everyone's), and the verdicts are exactly those of two
:meth:`RateLimiter.charge` calls in series. A source already known to be over
budget is not looked up again for a second.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from baselith.core.middleware import _audit_budget
from baselith.core.middleware._audit_budget import (
    GLOBAL_BUDGET_FACTOR,
    OVER_MEMO_SECONDS,
    AuditBudget,
)
from baselith.core.middleware.rate_limiter import RateLimiter

LIMIT = 3
WINDOW = 60
CEILING = LIMIT * GLOBAL_BUDGET_FACTOR


class PairScript:
    """Python twin of ``_CHARGE_PAIR_LUA`` over a dict (same decisions)."""

    def __init__(self) -> None:
        self.store: dict[str, int] = {}
        self.calls: list[tuple[list[str], list[Any]]] = []

    async def __call__(self, *, keys: list[str], args: list[Any]) -> list[int]:
        self.calls.append((keys, args))
        weight, limit = float(args[1]), int(args[2])
        a = self.store[keys[0]] = self.store.get(keys[0], 0) + 1
        ap = self.store.get(keys[1], 0)
        if ap * weight + a > limit:
            return [a, ap, 0, 0, 0]
        b = self.store[keys[2]] = self.store.get(keys[2], 0) + 1
        return [a, ap, b, self.store.get(keys[3], 0), 1]


def _limiter(*, redis: PairScript | None = None) -> RateLimiter:
    with patch("baselith.core.middleware.rate_limiter.get_security_config") as cfg:
        cfg.return_value.rate_limit_fail_mode = "open"
        limiter = RateLimiter()
    if redis is None:
        limiter._redis = None
    else:
        limiter._redis = MagicMock()
        limiter._charge_pair_script = redis
        limiter._charge_pair_client = limiter._redis
    return limiter


def _config(limit: int = LIMIT) -> Any:
    return SimpleNamespace(
        auth_failure_limit_per_minute=limit, rate_limit_window_seconds=WINDOW
    )


async def _admit(budget: AuditBudget, limiter: RateLimiter, source: str = "a") -> bool:
    return await budget.admit(
        limiter,
        _config(),
        kind="unauthorized",
        source=source,
        path="/p",
        ip_address="203.0.113.9",
    )


@pytest.fixture(autouse=True)
def _durable_trail(sink: Any) -> None:
    """The budget guards a durable sink; the default logger-only trail is free."""


@pytest.fixture(autouse=True)
def _frozen_window(monkeypatch: pytest.MonkeyPatch) -> None:
    import importlib

    module = importlib.import_module("baselith.core.middleware.rate_limiter")
    monkeypatch.setattr(module, "_window_position", lambda window: (1000, 5.0))


async def test_a_row_costs_one_round_trip_for_both_budgets() -> None:
    script = PairScript()
    budget, limiter = AuditBudget(), _limiter(redis=script)

    assert await _admit(budget, limiter) is True

    assert len(script.calls) == 1
    keys = script.calls[0][0]
    assert len(keys) == 4
    # One hash tag for the whole call: the script touches a single cluster slot.
    tags = {k[k.index("{") + 1 : k.index("}")] for k in keys}
    assert len(tags) == 1


async def test_the_verdicts_are_those_of_two_charges_in_series() -> None:
    pair, series = _limiter(redis=PairScript()), _limiter()
    reference_ceiling = 4  # a tiny ceiling so both refusals are reached
    got, expected = [], []
    for i in range(30):
        source = f"s{i % 3}"
        got.append(
            await pair.charge_pair(
                (f"src:{source}", 2), ("all", reference_ceiling), WINDOW, tag="t"
            )
        )
        if not await series.charge(f"src:{source}", 2, WINDOW):
            expected.append("first_over")
        elif not await series.charge("all", reference_ceiling, WINDOW):
            expected.append("second_over")
        else:
            expected.append("admitted")
    assert got == expected
    assert {"admitted", "first_over", "second_over"} <= set(got)


async def test_the_fallback_gives_the_same_answers_without_redis() -> None:
    budget, limiter = AuditBudget(), _limiter()

    admitted = [await _admit(budget, limiter) for _ in range(LIMIT + 3)]

    assert admitted == [True] * LIMIT + [False] * 3


async def test_a_noisy_source_does_not_spend_the_ceiling() -> None:
    script = PairScript()
    budget, limiter = AuditBudget(), _limiter(redis=script)

    for _ in range(LIMIT + 20):
        await _admit(budget, limiter, source="noisy")

    ceiling_key = next(k for k in script.store if "auditbudget-all" in k)
    assert script.store[ceiling_key] == LIMIT  # only what the source admitted


async def test_a_redis_failure_counts_locally_and_opens_the_circuit() -> None:
    script = AsyncMock(side_effect=ConnectionError("down"))
    limiter = _limiter(redis=PairScript())
    limiter._charge_pair_script = script
    budget = AuditBudget()

    admitted = [await _admit(budget, limiter) for _ in range(LIMIT + 2)]

    assert admitted == [True] * LIMIT + [False] * 2  # the bound still holds
    assert script.await_count == 1  # then Redis was not asked again
    assert limiter._redis_retry_at > 0


async def test_a_limiter_that_breaks_outright_still_records_the_event() -> None:
    limiter = MagicMock(charge_pair=AsyncMock(side_effect=RuntimeError("bug")))

    assert await _admit(AuditBudget(), limiter) is True


class Clock:
    def __init__(self) -> None:
        self.now = 50.0

    def __call__(self) -> float:
        return self.now


async def test_a_source_over_budget_is_not_looked_up_again_for_a_second() -> None:
    script, clock = PairScript(), Clock()
    budget, limiter = AuditBudget(clock=clock), _limiter(redis=script)
    for _ in range(LIMIT + 1):
        await _admit(budget, limiter)
    calls = len(script.calls)

    for _ in range(50):
        assert await _admit(budget, limiter) is False
    assert len(script.calls) == calls  # 50 suppressed events, no round trip

    clock.now += OVER_MEMO_SECONDS + 0.1
    await _admit(budget, limiter)
    assert len(script.calls) == calls + 1  # the limiter decides again


async def test_the_memo_is_per_source() -> None:
    script, clock = PairScript(), Clock()
    budget, limiter = AuditBudget(clock=clock), _limiter(redis=script)
    for _ in range(LIMIT + 1):
        await _admit(budget, limiter, source="noisy")

    assert await _admit(budget, limiter, source="quiet") is True


async def test_a_suppressed_event_is_still_folded_into_its_summary() -> None:
    clock = Clock()
    budget, limiter = AuditBudget(clock=clock), _limiter()
    for _ in range(LIMIT + 10):
        await _admit(budget, limiter)

    (burst,) = budget._bursts.values()
    assert burst.count == 10  # memoised events are counted like any other


async def test_the_ceiling_verdict_is_reused_too() -> None:
    script, clock = PairScript(), Clock()
    budget, limiter = AuditBudget(clock=clock), _limiter(redis=script)
    for n in range(CEILING + 1):  # distinct sources, each within its own budget
        await _admit(budget, limiter, source=f"s{n}")
    calls = len(script.calls)

    assert await _admit(budget, limiter, source="brand-new") is False
    assert len(script.calls) == calls  # ceiling over: not asked again


async def test_the_memo_is_bounded() -> None:
    budget = AuditBudget(clock=Clock())
    for n in range(_audit_budget.MAX_OVER_MEMO + 500):
        budget._remember_over(f"k{n}")
    assert len(budget._over) <= _audit_budget.MAX_OVER_MEMO
