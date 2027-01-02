"""The deployment's settings, and the rule that no configuration changes nothing."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from baselith.core.agent import Agent
from baselith.core.agent._safety import default_loop_limits
from baselith.core.config.orchestration import OrchestrationConfig
from baselith.core.orchestration.autonomy import AutonomyLevel
from baselith.core.orchestration.budget_context import standalone_budget
from baselith.core.orchestration.limits import (
    DEFAULT_BUDGET_USD,
    DEFAULT_MAX_ITERATIONS,
    DEFAULT_MAX_SECONDS,
    DEFAULT_MAX_TOKENS,
    DEFAULT_MAX_TOOL_CALLS,
    BudgetExceededError,
    LoopBudget,
    LoopLimits,
)
from baselith.core.orchestration.orchestrator import Orchestrator
from baselith.core.orchestration.run_policy import LOCKED, RunPolicy, RunPolicyError
from baselith.core.orchestration.run_policy_gate import hold_to_policy
from baselith.core.orchestration.run_policy_scope import (
    deployment_policy,
    effective_run_policy,
)
from baselith.core.reasoning.react import ToolDefinition
from baselith.core.services.llm.tool_calling import LLMResult
from tests.unit.core.agent.test_agent_messages import _call, _service
from tests.unit.core.orchestration._run_policy_support import (
    FULL,
    SECURE,
    SUPERVISED,
    clean_levels,
    deployment,
    run_under,
)

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _levels() -> Any:
    with clean_levels():
        yield


class TestNoConfiguration:
    """With nothing set, a run is bounded by exactly what bounded it before."""

    def test_the_policy_sets_no_ceiling(self) -> None:
        assert OrchestrationConfig().run_profile == "default"
        assert effective_run_policy() == RunPolicy(name="default")
        assert not effective_run_policy().restricts_tools

    def test_the_caps_are_the_constants_they_were(self) -> None:
        assert vars(LoopLimits()) == {
            "max_iterations": DEFAULT_MAX_ITERATIONS,
            "max_tool_calls": DEFAULT_MAX_TOOL_CALLS,
            "budget_usd": DEFAULT_BUDGET_USD,
            "max_tokens": DEFAULT_MAX_TOKENS,
            "max_seconds": DEFAULT_MAX_SECONDS,
        }

    def test_a_hand_built_budget_keeps_its_caps(self) -> None:
        wide = LoopLimits(
            max_iterations=900, max_tool_calls=900, budget_usd=99.0, max_tokens=None
        )
        assert LoopBudget(limits=wide).limits is wide

    def test_a_caller_may_still_opt_out_of_every_cap(self) -> None:
        with standalone_budget(None) as budget:
            assert budget is None

    def test_an_orchestrator_is_supervised(self) -> None:
        assert Orchestrator().autonomy_policy.level is AutonomyLevel.SUPERVISED

    def test_a_gated_call_sees_its_own_context(self) -> None:
        context = {"autonomy_policy": FULL}
        assert hold_to_policy(context, "wipe", "destructive") is context


class TestSettings:
    def test_the_caps_of_a_request_can_be_set(self) -> None:
        with deployment(
            loop_max_iterations=7, loop_max_tool_calls=9, loop_budget_usd=1.25
        ):
            limits = LoopLimits()
            assert (limits.max_iterations, limits.max_tool_calls) == (7, 9)
            assert limits.budget_usd == 1.25
            # Defaults, not ceilings: whoever asks for more gets it.
            assert LoopBudget(limits=LoopLimits(max_iterations=40)).limits == (
                LoopLimits(max_iterations=40)
            )
            assert default_loop_limits(12).max_iterations == 12

    def test_the_autonomy_of_a_request_can_be_set(self) -> None:
        with deployment(autonomy_level="semi_autonomous"):
            assert Orchestrator().autonomy_policy.level is AutonomyLevel.SEMI_AUTONOMOUS
            own = Orchestrator(autonomy_policy=SUPERVISED)
            assert own.autonomy_policy is SUPERVISED

    def test_they_are_read_from_the_environment(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for name, value in {
            "RUN_PROFILE": SECURE,
            "RUN_POLICY_STRICT": "true",
            "LOOP_MAX_ITERATIONS": "11",
        }.items():
            monkeypatch.setenv(f"ORCHESTRATOR_{name}", value)
        config = OrchestrationConfig()
        assert (config.run_profile, config.run_policy_strict) == (SECURE, True)
        assert config.loop_max_iterations == 11

    @pytest.mark.parametrize(
        "bad",
        [
            {"run_profile": "enterprise_secure"},
            {"autonomy_level": "full"},
            {"tool_ledger_on_error": "close"},
            {"loop_budget_usd": float("nan")},
            {"loop_max_iterations": 0},
        ],
    )
    def test_a_mistyped_value_stops_the_start(self, bad: dict[str, Any]) -> None:
        with pytest.raises(ValidationError):
            OrchestrationConfig(**bad)

    def test_a_number_beside_a_profile_wins_over_its_own(self) -> None:
        with deployment("long-running", loop_budget_usd=3.0):
            limits = deployment_policy().limits
            assert (limits.budget_usd, limits.max_iterations) == (3.0, 200)
        with deployment(SECURE, loop_max_iterations=60):
            assert deployment_policy().limits.max_iterations == 60

    def test_a_protection_of_a_profile_cannot_be_set_looser(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        with deployment(
            SECURE, autonomy_level="fully_autonomous", tool_ledger_on_error="open"
        ):
            policy = deployment_policy()
        assert policy.autonomy == SUPERVISED
        assert "tool_ledger" in policy.fail_closed
        assert "ORCHESTRATOR_AUTONOMY_LEVEL" in caplog.text

    def test_and_is_an_error_when_strict(self) -> None:
        with pytest.raises(ValidationError, match="looser than the enterprise-secure"):
            OrchestrationConfig(
                run_profile=SECURE,
                run_policy_strict=True,
                moderation_on_error="open",
            )

    def test_each_control_can_be_closed_without_a_profile(self) -> None:
        with deployment(moderation_on_error="closed"):
            assert deployment_policy().fail_closed == {"moderation"}
            assert deployment_policy().autonomy is None

    def test_settings_that_cannot_be_read_lock_the_run(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def broken() -> Any:
            raise OSError("no settings")

        monkeypatch.setattr(
            "baselith.core.config.orchestration.get_orchestration_config", broken
        )
        assert deployment_policy() == LOCKED


class TestCeilings:
    def test_a_hand_built_budget_is_narrowed_never_refused(self) -> None:
        """A strict deployment too: numbers written in code are not a choice."""
        wide = LoopLimits(
            max_iterations=900, max_tool_calls=3, budget_usd=99.0, max_tokens=None
        )
        for strict in (False, True):
            with deployment(SECURE, run_policy_strict=strict):
                limits = LoopBudget(limits=wide).limits
            assert limits.max_iterations == 25
            assert limits.max_tool_calls == 3, "what is lower stays"
            assert limits.budget_usd == 0.5
            assert limits.max_tokens == DEFAULT_MAX_TOKENS

    def test_opting_out_of_the_caps_is_not_opting_out_of_the_ceilings(self) -> None:
        with deployment(SECURE), standalone_budget(None) as budget:
            assert budget is not None
            assert budget.limits == deployment_policy().limits


def _wipe(calls: list[str]) -> ToolDefinition:
    def wipe(target: str) -> str:
        """Delete a target."""
        calls.append(target)
        return "wiped"

    return ToolDefinition(name="wipe", fn=wipe, description="d", category="destructive")


class TestNestedAgent:
    """An ``Agent`` built inside a run cannot loosen it."""

    @pytest.mark.parametrize(
        "own",
        [
            {},
            {"autonomy_policy": FULL},
            {"autonomy_policy": None},
            {"autonomy_policy": FULL, "loop_limits": None},
        ],
        ids=["nothing", "full", "none", "no_limits"],
    )
    @pytest.mark.parametrize(
        "policy",
        [
            RunPolicy(autonomy=SUPERVISED),
            RunPolicy(denied_tools=frozenset({"wipe"})),
            RunPolicy(allowed_tools=frozenset({"read"})),
            LOCKED,
        ],
        ids=["supervised", "denied", "not_listed", "locked"],
    )
    async def test_its_own_settings_do_not_run_the_tool(
        self, own: dict[str, Any], policy: RunPolicy
    ) -> None:
        calls: list[str] = []
        svc = _service([_call("wipe", {"target": "db"}), LLMResult(text="ok")])
        with run_under(policy):
            await Agent(tools=[_wipe(calls)], llm_service=svc, **own).run("q")
        assert calls == []

    @pytest.mark.parametrize("own", [None, LoopLimits(max_iterations=500)])
    async def test_its_own_limits_do_not_outlast_the_run(self, own: Any) -> None:
        calls: list[str] = []
        turns = [_call("read", {"target": str(i)}) for i in range(8)]

        def read(target: str) -> str:
            """Read a target."""
            calls.append(target)
            return "contents"

        tool = ToolDefinition(
            name="read", fn=read, description="d", category="read_only"
        )
        caps = RunPolicy(limits=LoopLimits(max_tool_calls=3))
        with run_under(caps):
            agent = Agent(
                tools=[tool],
                llm_service=_service([*turns, LLMResult(text="ok")]),
                loop_limits=own,
                max_iterations=20,
            )
            with pytest.raises(BudgetExceededError, match="max_tool_calls"):
                await agent.run("q")
        assert len(calls) == 3

    async def test_asking_for_more_is_an_error_when_strict(self) -> None:
        strict = RunPolicy(autonomy=SUPERVISED, strict=True)
        with run_under(strict), pytest.raises(RunPolicyError, match="autonomy"):
            hold_to_policy({"autonomy_policy": FULL}, "read", "read_only")
