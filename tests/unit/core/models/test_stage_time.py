"""A hung stage leaves time for the one behind it."""

from __future__ import annotations

import asyncio

import pytest

from baselith.core.models.fallback import (
    AllProvidersFailedError,
    FallbackChain,
    Provider,
)
from baselith.core.models.stage_time import StageClock, stage_share
from baselith.core.resilience.circuit_breaker import CircuitBreaker, CircuitState


async def _hang() -> str:
    await asyncio.sleep(3600)
    return "never"


async def _backup() -> str:
    return "backup"


class TestStageShare:
    @pytest.mark.parametrize(
        ("left", "stages_left", "expected"),
        [
            (120, 1, 120),  # the last stage takes what is left
            (120, 2, 60),
            (120, 3, 40),
            (120, 6, 30),  # an equal part would be 20: too short for a slow model
            (40, 2, 20),  # never more than half while another stage can follow
            (20, 4, 10),
        ],
    )
    def test_values(self, left: float, stages_left: int, expected: float) -> None:
        assert stage_share(left, stages_left) == expected

    @pytest.mark.parametrize("stages", range(2, 9))
    def test_every_stage_gets_some_time(self, stages: int) -> None:
        left = 120.0
        for stages_left in range(stages, 0, -1):
            share = stage_share(left, stages_left)
            assert share > 0
            left -= share
        assert left == pytest.approx(0)


class TestStageClock:
    def test_an_explicit_stage_limit_replaces_the_share(self) -> None:
        clock = StageClock(2, stage_seconds=100, total_seconds=120, share_seconds=120)
        assert clock.seconds_for(2) == 100
        assert clock.seconds_for(2, explicit=5) == 5

    def test_without_a_share_a_stage_may_use_the_whole_budget(self) -> None:
        clock = StageClock(2, total_seconds=120)
        assert clock.seconds_for(2) == pytest.approx(120, abs=1)

    def test_no_limits_at_all(self) -> None:
        assert StageClock(2).seconds_for(2) is None


class TestHungStage:
    async def test_the_next_provider_answers_inside_the_budget(self) -> None:
        chain = FallbackChain(
            [Provider("primary", _hang), Provider("backup", _backup)],
            total_timeout_seconds=0.4,
            share_timeout_seconds=0.4,
        )
        outcome = await asyncio.wait_for(chain.run(), timeout=5)
        assert outcome.result == "backup"
        assert "Timeout" in (outcome.attempts[0].error or "")

    async def test_every_stage_of_a_long_chain_gets_a_turn(self) -> None:
        started: list[str] = []

        def hang(name: str):
            async def call() -> str:
                started.append(name)
                return await _hang()

            return call

        chain = FallbackChain(
            [Provider(name, hang(name)) for name in ("a", "b", "c")],
            total_timeout_seconds=0.4,
            share_timeout_seconds=0.4,
        )
        with pytest.raises(AllProvidersFailedError):
            await asyncio.wait_for(chain.run(), timeout=5)
        assert started == ["a", "b", "c"]

    async def test_an_open_stage_behind_takes_no_time_from_this_one(self) -> None:
        """Nothing can follow, so the only callable stage gets all the time."""

        async def slow() -> str:
            await asyncio.sleep(0.3)
            return "slow"

        chain = FallbackChain(
            [Provider("slow", slow), Provider("down", _hang, is_open=lambda: True)],
            total_timeout_seconds=0.5,
            share_timeout_seconds=0.5,
        )
        assert (await chain.run()).result == "slow"

    async def test_a_cut_stage_counts_against_its_breaker(self) -> None:
        breaker = CircuitBreaker("hung-stage", fail_max=2)

        for _ in range(2):
            chain = FallbackChain(
                [
                    Provider("primary", lambda: breaker.async_call(_hang)),
                    Provider("backup", _backup),
                ],
                total_timeout_seconds=0.1,
                share_timeout_seconds=0.1,
            )
            assert (await chain.run()).result == "backup"
        assert breaker.state == CircuitState.OPEN

    async def test_a_stage_given_leftovers_is_not_blamed(self) -> None:
        """An explicit limit let the first stage use nearly everything."""
        breaker = CircuitBreaker("leftovers", fail_max=1)
        chain = FallbackChain(
            [
                Provider("primary", _hang, timeout_seconds=0.35),
                Provider("backup", lambda: breaker.async_call(_hang)),
            ],
            total_timeout_seconds=0.4,
        )
        with pytest.raises(AllProvidersFailedError):
            await chain.run()
        assert breaker.state == CircuitState.CLOSED
