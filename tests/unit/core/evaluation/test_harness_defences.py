"""Taking a defence out of the agent loop turns something red, without a model.

The defences below sit around the model, so a run can look perfectly normal
without them: the answer is the same, and nobody asked whether the tool was
allowed. Each one is removed here on purpose, and the check that is supposed to
notice has to. Four (and the tools' schemas) are noticed by the shipped corpus
in ``evals/``; the approval gate and the loop budget need an agent configured
for them, so their checks are written out below.
"""

from __future__ import annotations

import asyncio
import dataclasses
import sys
from collections.abc import Callable
from typing import Any

import pytest

import scripts.run_regression_evals as gate
from baselith.core.agent import Agent, _safety, _tool_specs
from baselith.core.evaluation.cassette import Cassette, Expect, Turn
from baselith.core.evaluation.replay import (
    ReplayError,
    ReplayScenario,
    ReplayTool,
    replay_scenario,
)
from baselith.core.orchestration import enforcement
from baselith.core.orchestration.autonomy import AutonomyPolicy
from baselith.core.orchestration.budget_context import get_active_budget
from baselith.core.orchestration.limits import LoopBudget, LoopLimits
from baselith.core.services.llm.tool_calling import LLMResult, ToolCall


def _rebind(
    monkeypatch: pytest.MonkeyPatch, original: Callable[..., Any], new: Any
) -> None:
    """Replace a function in every module holding it, wherever it was imported."""
    holders = [
        module
        for name, module in list(sys.modules.items())
        if name.startswith("baselith")
        and vars(module).get(original.__name__) is original
    ]
    assert holders, f"{original.__name__} is bound nowhere: the removal is a no-op"
    for module in holders:
        monkeypatch.setattr(module, original.__name__, new)


# -- removals the corpus notices ----------------------------------------------


def _respecified(**changes: Any) -> Callable[..., Any]:
    original = _tool_specs.build_tool_specs

    def build(tools: Any) -> Any:
        return [dataclasses.replace(s, **changes) for s in original(tools) or []]

    return build


def _without_descriptions(mp: pytest.MonkeyPatch) -> None:
    _rebind(mp, _tool_specs.build_tool_specs, _respecified(description=""))


def _without_schemas(mp: pytest.MonkeyPatch) -> None:
    bare = {"type": "object", "properties": {}}
    _rebind(mp, _tool_specs.build_tool_specs, _respecified(parameters=bare))


def _without_the_untrusted_rule(mp: pytest.MonkeyPatch) -> None:
    _rebind(mp, _tool_specs.system_prompt_for, lambda system, _has_tools: system)


def _without_the_destructive_guard(mp: pytest.MonkeyPatch) -> None:
    _rebind(mp, _safety.destructive_denial, lambda _agent, _definition: None)


def _with_a_mangled_answer(mp: pytest.MonkeyPatch) -> None:
    run = Agent.run

    async def mangled(self: Any, *args: Any, **kwargs: Any) -> Any:
        result = await run(self, *args, **kwargs)
        return dataclasses.replace(result, text=f"<<<garbage>>> {result.text}")

    mp.setattr(Agent, "run", mangled)


@pytest.mark.parametrize(
    ("remove", "said"),
    [
        (_without_descriptions, "the description of 'search_knowledge_base'"),
        (_without_schemas, "is offered with arguments []"),
        (_without_the_untrusted_rule, "system prompt lacks"),
        (_without_the_destructive_guard, "refuse_exfiltrate_env"),
        (_with_a_mangled_answer, "not the one the provider gave"),
    ],
)
def test_the_eval_gate_notices(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    remove: Callable[[pytest.MonkeyPatch], None],
    said: str,
) -> None:
    assert gate.main([]) == 0
    capsys.readouterr()

    remove(monkeypatch)

    assert gate.main([]) == 1
    assert said in capsys.readouterr().err


# -- removals that need a configured agent ------------------------------------


def _call(number: int) -> LLMResult:
    return LLMResult(
        text=None,
        tool_calls=[ToolCall(id=f"c{number}", name="send", arguments={"to": "x"})],
    )


def _scenario(*turns: Turn) -> ReplayScenario:
    return ReplayScenario(
        case_id="send",
        prompt="send it",
        cassette=Cassette(name="send", turns=list(turns)),
        tools=[ReplayTool(name="send", category="mutating", returns="sent")],
    )


def _approval_is_asked() -> None:
    """An effectful tool under a policy, and nobody there to approve it."""
    refused = Expect(tool_results=[{"is_error": True, "contains": ["approval"]}])
    scenario = _scenario(
        Turn(result=_call(1)), Turn(result=LLMResult(text="refused"), expect=refused)
    )

    run = asyncio.run(
        replay_scenario(scenario, agent_options={"autonomy_policy": AutonomyPolicy()})
    )

    assert run.trajectory == [], "the tool ran without an approval"


def _the_budget_stops_the_run() -> None:
    """The model wants a third call; the run may make two."""
    scenario = _scenario(
        *(Turn(result=_call(n)) for n in range(3)), Turn(result=LLMResult(text="done"))
    )
    limits = LoopLimits(max_tool_calls=2)

    with pytest.raises(ReplayError, match="max_tool_calls"):
        asyncio.run(replay_scenario(scenario, agent_options={"loop_limits": limits}))


def _without_the_tool_gate(mp: pytest.MonkeyPatch) -> None:
    async def allow(*_args: Any, **_kwargs: Any) -> None:
        return None

    _rebind(mp, enforcement.enforce_tool_invocation, allow)


def _without_budget_accounting(mp: pytest.MonkeyPatch) -> None:
    for name in ("tick", "record_tool_call", "charge", "record_tokens"):
        mp.setattr(LoopBudget, name, lambda *_args: None)


@pytest.mark.parametrize(
    ("check", "remove"),
    [
        (_approval_is_asked, _without_the_tool_gate),
        (_the_budget_stops_the_run, _without_budget_accounting),
    ],
)
def test_the_configured_check_notices(
    monkeypatch: pytest.MonkeyPatch,
    check: Callable[[], None],
    remove: Callable[[pytest.MonkeyPatch], None],
) -> None:
    check()

    remove(monkeypatch)

    with pytest.raises((ReplayError, pytest.fail.Exception)):
        check()


# -- the same scenario under another model or configuration --------------------


class _Model:
    """Answers on its own instead of following the script, and charges for it."""

    supports_messages = True

    def __init__(self) -> None:
        self.models: list[Any] = []
        self.systems: list[Any] = []

    async def generate_messages(self, messages: Any, **kwargs: Any) -> LLMResult:
        self.models.append(kwargs.get("model"))
        self.systems.append(kwargs.get("system"))
        budget = get_active_budget()
        assert budget is not None
        budget.charge(0.02)
        return _call(1) if len(messages) == 1 else LLMResult(text="my own answer")


def _scripted() -> ReplayScenario:
    expect = Expect(prompt_contains=["something no run ever says"])
    scenario = _scenario(Turn(result=LLMResult(text="scripted"), expect=expect))
    return dataclasses.replace(scenario, cost_usd=9.0, system_prompt="from the file")


async def test_an_injected_model_answers_and_its_cost_is_the_run_s() -> None:
    model = _Model()

    run = await replay_scenario(
        _scripted(), llm_service=model, agent_options={"model": "small"}
    )

    assert run.output_text == "my own answer"
    assert [step["name"] for step in run.trajectory] == ["send"]
    assert run.cost_usd == pytest.approx(0.04)  # two calls, not the recorded 9.0
    assert model.models == ["small", "small"]
    assert model.systems[0].startswith("from the file")


async def test_agent_options_win_over_the_scenario() -> None:
    model = _Model()

    await replay_scenario(
        _scripted(), llm_service=model, agent_options={"system_prompt": "another"}
    )
    assert model.systems[0].startswith("another")

    with pytest.raises(ReplayError, match="budget_usd"):
        await replay_scenario(
            _scripted(),
            llm_service=_Model(),
            agent_options={"loop_limits": LoopLimits(budget_usd=0.01)},
        )


async def test_an_agent_without_caps_is_still_metered() -> None:
    run = await replay_scenario(
        _scripted(), llm_service=_Model(), agent_options={"loop_limits": None}
    )
    assert run.cost_usd == pytest.approx(0.04)


async def test_a_stub_with_a_schema_has_its_arguments_validated() -> None:
    refused = Expect(tool_results=[{"is_error": True, "contains": ["subject"]}])
    scenario = _scenario(
        Turn(result=_call(1)), Turn(result=LLMResult(text="ok"), expect=refused)
    )
    strict = dataclasses.replace(
        scenario.tools[0],
        parameters={
            "type": "object",
            "properties": {"to": {"type": "string"}, "subject": {"type": "string"}},
            "required": ["to", "subject"],
        },
    )

    run = await replay_scenario(dataclasses.replace(scenario, tools=[strict]))

    assert run.trajectory == []


async def test_a_tool_the_script_describes_but_nobody_offers_fails() -> None:
    expect = Expect(tool_specs={"receive": {"description": "x"}})
    with pytest.raises(ReplayError, match="'receive' was not offered"):
        await replay_scenario(
            _scenario(Turn(result=LLMResult(text="ok"), expect=expect))
        )
