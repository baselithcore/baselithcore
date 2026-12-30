"""``agent_tool``: an agent exposed as a tool of another agent."""

from __future__ import annotations

from typing import Any

import pytest

from baselith.core.agent import Agent
from baselith.core.agent._nested import chain_depth
from baselith.core.agent.as_tool import agent_tool, derived_category
from baselith.core.config.orchestration import OrchestrationConfig
from baselith.core.context import (
    get_current_tenant_id,
    reset_tenant_context,
    set_tenant_context,
)
from baselith.core.orchestration.autonomy import (
    DESTRUCTIVE,
    EXTERNAL_SIDE_EFFECT,
    MUTATING,
    READ_ONLY,
    SELF_MODIFY,
)
from baselith.core.orchestration.budget_context import (
    activate_budget,
    deactivate_budget,
)
from baselith.core.orchestration.limits import (
    BudgetExceededError,
    LoopBudget,
    LoopLimits,
)
from tests.unit.core.agent._nested_support import (
    Scripted,
    answer,
    call,
    last_observation,
    tool,
)

pytestmark = pytest.mark.unit


def _worker(*turns: Any, **kwargs: Any) -> tuple[Agent[Any], Scripted]:
    service = Scripted(*turns)
    kwargs.setdefault("loop_limits", None)
    return Agent(llm_service=service, **kwargs), service


def _planner(wrapper: Any, *turns: Any, **kwargs: Any) -> tuple[Agent[Any], Scripted]:
    service = Scripted(*turns)
    kwargs.setdefault("loop_limits", None)
    return Agent(tools=[wrapper], llm_service=service, **kwargs), service


@pytest.mark.asyncio
class TestTheCall:
    async def test_the_task_reaches_the_agent_and_its_answer_comes_back(self) -> None:
        researcher, inner = _worker(answer("Rome has 2.8M people"))
        wrapper = agent_tool(researcher, name="researcher", description="Research.")
        planner, outer = _planner(
            wrapper,
            call("researcher", {"task": "population of Rome", "context": "census"}),
            answer("done"),
        )

        result = await planner.run("go")

        assert result.text == "done"
        prompt = inner.sent[0][0].content[0].text
        assert "population of Rome" in prompt and "census" in prompt
        observation = last_observation(outer)
        assert "Rome has 2.8M people" in observation
        # Rendered once: one envelope, not an envelope inside an envelope.
        assert observation.count("<untrusted_tool_output") == 1

    async def test_a_structured_answer_is_data_and_its_text_is_what_the_model_reads(
        self,
    ) -> None:
        from pydantic import BaseModel

        class City(BaseModel):
            name: str

        researcher, _ = _worker(answer('{"name": "Rome"}'), output_type=City)
        wrapper = agent_tool(researcher, name="researcher", description="Research.")

        outcome = await wrapper.fn(task="which city?")

        assert outcome.success is True
        assert outcome.data["output"] == {"name": "Rome"}
        assert outcome.snapshot == '{"name": "Rome"}'

    async def test_the_model_cannot_name_a_tenant(self) -> None:
        researcher, inner = _worker(answer("x"))
        wrapper = agent_tool(researcher, name="researcher", description="d")
        planner, outer = _planner(
            wrapper,
            call("researcher", {"task": "t", "tenant_id": "someone-else"}),
            answer("done"),
        )

        await planner.run("go")

        # Refused by the argument schema before the nested agent ever started.
        assert "tenant_id" in last_observation(outer)
        assert inner.calls == 0

    async def test_the_nested_agent_runs_in_the_callers_tenant(self) -> None:
        seen: list[str] = []

        def whoami() -> str:
            seen.append(get_current_tenant_id())
            return "ok"

        researcher, _ = _worker(
            call("whoami", {}),
            answer("x"),
            tools=[tool("whoami", whoami)],
        )
        wrapper = agent_tool(researcher, name="researcher", description="d")
        planner, _ = _planner(wrapper, call("researcher", {"task": "t"}), answer("ok"))

        token = set_tenant_context("tenant-7")
        try:
            await planner.run("go")
        finally:
            reset_tenant_context(token)

        assert seen == ["tenant-7"]

    async def test_a_nested_failure_is_an_observation_the_model_can_act_on(
        self,
    ) -> None:
        researcher, _ = _worker(RuntimeError("provider down"))
        wrapper = agent_tool(researcher, name="researcher", description="d")
        planner, outer = _planner(
            wrapper, call("researcher", {"task": "t"}), answer("fallback")
        )

        result = await planner.run("go")

        assert result.text == "fallback"
        assert "researcher" in last_observation(outer)
        assert last_observation(outer).startswith("Error")

    async def test_a_plain_tool_call_does_not_enter_the_chain(self) -> None:
        depths: list[int] = []

        def probe() -> str:
            depths.append(chain_depth())
            return "ok"

        agent, _ = _worker(call("probe", {}), answer("x"), tools=[tool("probe", probe)])
        await agent.run("go")

        assert depths == [0]

    async def test_a_retry_of_the_run_replays_a_finished_nested_effect(self) -> None:
        from baselith.core.orchestration.idempotency import InMemoryToolLedger

        ledger = InMemoryToolLedger()
        effects: list[str] = []

        def charge(amount: int) -> str:
            effects.append(f"charge:{amount}")
            return "charged"

        def build() -> tuple[Agent[Any], Scripted, Scripted]:
            inner_service = Scripted(call("charge", {"amount": 5}), answer("paid"))
            researcher = Agent(
                tools=[tool("charge", charge, MUTATING)],
                llm_service=inner_service,
                tool_ledger=ledger,
                loop_limits=None,
            )
            wrapper = agent_tool(researcher, name="payer", description="d")
            planner, outer = _planner(
                wrapper,
                call("payer", {"task": "pay"}),
                answer("done"),
                tool_ledger=ledger,
            )
            return planner, outer, inner_service

        first, _, _ = build()
        await first.run("go", run_id="run-1")
        second, _, second_inner = build()
        await second.run("go", run_id="run-1")

        assert effects == ["charge:5"]
        assert second_inner.calls == 0


class TestTheCategory:
    @pytest.mark.parametrize(
        ("categories", "expected"),
        [
            ([], READ_ONLY),
            ([READ_ONLY], READ_ONLY),
            ([READ_ONLY, MUTATING], MUTATING),
            ([MUTATING, EXTERNAL_SIDE_EFFECT], EXTERNAL_SIDE_EFFECT),
            ([EXTERNAL_SIDE_EFFECT, SELF_MODIFY], SELF_MODIFY),
            ([SELF_MODIFY, DESTRUCTIVE, READ_ONLY], DESTRUCTIVE),
            (["not-a-category"], DESTRUCTIVE),
        ],
    )
    def test_it_is_the_most_restrictive_of_the_tools(
        self, categories: list[str], expected: str
    ) -> None:
        tools = [tool(f"t{i}", lambda: "x", c) for i, c in enumerate(categories)]
        agent, _ = _worker(tools=tools)

        assert derived_category(agent) == expected
        wrapper = agent_tool(agent, name="nested", description="d")
        assert wrapper.normalized_category() == expected

    def test_an_undeclared_tool_keeps_the_wrapper_undeclared(self) -> None:
        agent, _ = _worker(tools=[tool("plain", lambda: "x", None)])

        wrapper = agent_tool(agent, name="nested", description="d")

        assert wrapper.normalized_category() == DESTRUCTIVE
        assert wrapper.category_declared is False

    def test_a_declared_destructive_tool_makes_the_wrapper_declared(self) -> None:
        agent, _ = _worker(
            tools=[
                tool("plain", lambda: "x", None),
                tool("wipe", lambda: "x", DESTRUCTIVE),
            ]
        )

        wrapper = agent_tool(agent, name="nested", description="d")

        assert wrapper.category_declared is True

    def test_a_nested_wrapper_counts_through(self) -> None:
        deep, _ = _worker(tools=[tool("charge", lambda: "x", MUTATING)])
        middle, _ = _worker(
            tools=[agent_tool(deep, name="deep", description="d")],
        )

        assert derived_category(middle) == MUTATING

    def test_a_declared_category_may_raise_it(self) -> None:
        agent, _ = _worker(tools=[tool("read", lambda: "x", READ_ONLY)])

        wrapper = agent_tool(
            agent, name="n", description="d", category=EXTERNAL_SIDE_EFFECT
        )

        assert wrapper.category == EXTERNAL_SIDE_EFFECT

    def test_it_cannot_be_lowered_by_accident(self) -> None:
        agent, _ = _worker(tools=[tool("charge", lambda: "x", MUTATING)])

        with pytest.raises(ValueError, match="allow_lower_category"):
            agent_tool(agent, name="n", description="d", category=READ_ONLY)

    def test_it_can_be_lowered_on_purpose(self) -> None:
        agent, _ = _worker(tools=[tool("charge", lambda: "x", MUTATING)])

        wrapper = agent_tool(
            agent,
            name="n",
            description="d",
            category=READ_ONLY,
            allow_lower_category=True,
        )

        assert wrapper.category == READ_ONLY

    def test_an_unknown_category_is_refused(self) -> None:
        agent, _ = _worker()

        with pytest.raises(ValueError, match="unknown category"):
            agent_tool(agent, name="n", description="d", category="harmless")


class TestConstruction:
    def test_an_ungated_agent_needs_an_explicit_yes(self) -> None:
        agent, _ = _worker(autonomy_policy=None)

        with pytest.raises(ValueError, match="allow_ungated"):
            agent_tool(agent, name="n", description="d")
        agent_tool(agent, name="n", description="d", allow_ungated=True)

    @pytest.mark.parametrize("name", ["", "has space", "x" * 65, "dot.name"])
    def test_a_name_a_provider_would_reject_is_refused(self, name: str) -> None:
        agent, _ = _worker()

        with pytest.raises(ValueError, match="must match"):
            agent_tool(agent, name=name, description="d")

    def test_depth_and_schema_are_checked(self) -> None:
        agent, _ = _worker()

        with pytest.raises(ValueError, match="max_depth"):
            agent_tool(agent, name="n", description="d", max_depth=0)
        with pytest.raises(ValueError, match="object"):
            agent_tool(
                agent, name="n", description="d", input_schema={"type": "string"}
            )

    @pytest.mark.asyncio
    async def test_a_custom_schema_without_a_task_sends_the_arguments(self) -> None:
        researcher, inner = _worker(answer("x"))
        wrapper = agent_tool(
            researcher,
            name="n",
            description="d",
            input_schema={
                "type": "object",
                "properties": {"city": {"type": "string"}},
                "required": ["city"],
            },
        )

        await wrapper.fn(city="Rome")

        assert '"city": "Rome"' in inner.sent[0][0].content[0].text


@pytest.mark.asyncio
class TestDepthAndCycles:
    @staticmethod
    def _chain(levels: int, **wrapper_kwargs: Any) -> list[tuple[Agent[Any], Scripted]]:
        """``levels`` agents, each calling the next one once and then answering."""
        built: list[tuple[Agent[Any], Scripted]] = []
        nxt: Any = None
        for level in range(levels, 0, -1):
            if nxt is None:
                agent, service = _worker(answer(f"leaf-{level}"))
            else:
                service = Scripted(
                    call(f"a{level + 1}", {"task": "go"}), answer(f"a{level}")
                )
                agent = Agent(tools=[nxt], llm_service=service, loop_limits=None)
            nxt = agent_tool(agent, name=f"a{level}", description="d", **wrapper_kwargs)
            built.append((agent, service))
        built.reverse()
        return built

    async def test_three_levels_are_allowed_and_a_fourth_is_refused(self) -> None:
        # a1 (root) -> a2 -> a3 -> a4 -> a5: a5 is the fourth nested level.
        agents = self._chain(5)

        await agents[0][0].run("go")

        assert [service.calls for _, service in agents[:4]] == [2, 2, 2, 2]
        assert agents[4][1].calls == 0
        refusal = last_observation(agents[3][1])
        assert "nested at most 3 deep" in refusal

    async def test_a_wrapper_can_lower_the_limit(self) -> None:
        agents = self._chain(3, max_depth=1)

        await agents[0][0].run("go")

        assert agents[1][1].calls == 2
        assert agents[2][1].calls == 0
        assert "nested at most 1 deep" in last_observation(agents[1][1])

    async def test_the_deployment_ceiling_caps_a_wrapper_that_asks_for_more(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import baselith.core.config.orchestration as orchestration

        monkeypatch.setattr(
            orchestration,
            "_orchestration_config",
            OrchestrationConfig(agent_tool_max_depth=1),
        )
        agents = self._chain(3, max_depth=10)

        await agents[0][0].run("go")

        assert agents[2][1].calls == 0
        assert "nested at most 1 deep" in last_observation(agents[1][1])

    async def test_an_agent_cannot_call_itself(self) -> None:
        service = Scripted(call("self", {"task": "again"}), answer("stopped"))
        agent = Agent(llm_service=service, loop_limits=None)
        agent._tools["self"] = agent_tool(agent, name="self", description="d")

        result = await agent.run("go")

        assert result.text == "stopped"
        assert service.calls == 2
        assert "already running" in last_observation(service)

    async def test_a_cycle_through_two_agents_is_refused_at_the_second_visit(
        self,
    ) -> None:
        a_service = Scripted(call("b", {"task": "x"}), answer("a done"))
        b_service = Scripted(call("a", {"task": "x"}), answer("b done"))
        a = Agent(llm_service=a_service, loop_limits=None)
        b = Agent(llm_service=b_service, loop_limits=None)
        a._tools["b"] = agent_tool(b, name="b", description="d")
        b._tools["a"] = agent_tool(a, name="a", description="d")

        result = await a.run("go")

        assert result.text == "a done"
        # a ran once; b ran its two turns; a was refused, not re-entered.
        assert (a_service.calls, b_service.calls) == (2, 2)
        assert "already running" in last_observation(b_service)

    async def test_sibling_calls_do_not_count_as_depth(self) -> None:
        researcher, inner = _worker(answer("one"), answer("two"), answer("three"))
        wrapper = agent_tool(researcher, name="r", description="d", max_depth=1)
        planner, _ = _planner(
            wrapper,
            call("r", {"task": "1"}, call_id="c1"),
            call("r", {"task": "2"}, call_id="c2"),
            call("r", {"task": "3"}, call_id="c3"),
            answer("done"),
        )

        await planner.run("go")

        assert inner.calls == 3
        assert chain_depth() == 0


@pytest.mark.asyncio
class TestBudgets:
    async def test_the_enclosing_budget_is_charged_once_for_the_nested_run(
        self,
    ) -> None:
        researcher, _ = _worker(answer("x"))
        wrapper = agent_tool(researcher, name="r", description="d")
        planner, _ = _planner(wrapper, call("r", {"task": "t"}), answer("done"))
        budget = LoopBudget(limits=LoopLimits(max_iterations=50))
        token = activate_budget(budget)
        try:
            await planner.run("go")
        finally:
            deactivate_budget(token)

        # Two planner turns, one nested turn.
        assert budget.iterations == 3

    async def test_the_nested_agents_own_cap_is_a_failure_the_model_sees(
        self,
    ) -> None:
        researcher, _ = _worker(
            call("probe", {}),
            call("probe", {}),
            answer("never"),
            tools=[tool("probe", lambda: "ok")],
            loop_limits=LoopLimits(max_iterations=2),
        )
        wrapper = agent_tool(researcher, name="r", description="d")
        planner, outer = _planner(
            wrapper, call("r", {"task": "t"}), answer("carried on")
        )
        budget = LoopBudget(limits=LoopLimits(max_iterations=50))
        token = activate_budget(budget)
        try:
            result = await planner.run("go")
        finally:
            deactivate_budget(token)

        assert result.text == "carried on"
        assert "budget" in last_observation(outer)

    async def test_an_exhausted_enclosing_budget_ends_the_run(self) -> None:
        # The nested turn alone spends past the enclosing budget's dollar cap.
        researcher = Agent(
            llm_service=Scripted(answer("x"), cost=1.0), loop_limits=None
        )
        wrapper = agent_tool(researcher, name="r", description="d")
        planner, outer = _planner(wrapper, call("r", {"task": "t"}), answer("never"))
        budget = LoopBudget(limits=LoopLimits(max_iterations=50, budget_usd=0.5))
        token = activate_budget(budget)
        try:
            with pytest.raises(BudgetExceededError) as stopped:
                await planner.run("go")
        finally:
            deactivate_budget(token)

        assert stopped.value.reason == "budget_usd"
        # The calling model was not asked to carry on past it.
        assert outer.calls == 1
