"""The loops of one agent: model turns, tool calls, searches and corrections."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from baselith.core.agent import Agent
from baselith.core.orchestration.autonomy import DESTRUCTIVE
from baselith.core.orchestration.parallel import ParallelToolExecutor
from baselith.core.orchestration.parallel_types import ToolCall
from baselith.core.reasoning.react import ReActAgent, ToolDefinition
from baselith.core.reasoning.self_correction import SelfCorrector
from baselith.core.reasoning.tot import TreeOfThoughtsAsync
from baselith.core.reasoning.tot.cache import get_thought_cache
from baselith.core.workflows.generator import generate_workflow

from .loop import NO_TOOL_REASONS, RECORDS_NOTHING, Loop
from .script import TOOL, Script, ScriptedModel, Turn, tool_then_answer


def effect_tool(script: Script) -> ToolDefinition:
    """The script's effect as a tool a model may call."""

    async def effect(n: str | int) -> Any:
        return await script.effect(n=n)

    return ToolDefinition(
        name=TOOL,
        fn=effect,
        description="Has an effect.",
        parameters={"type": "object", "properties": {"n": {}}},
        category=DESTRUCTIVE,
    )


def scripted_agent(script: Script, times: int = 2) -> Agent[Any]:
    """A typed agent that uses the tool ``times`` times, then answers.

    It is given no policy of its own, so the request's governs it.
    """
    return Agent(
        llm_service=ScriptedModel(script, tool_then_answer(times)),
        tools=[effect_tool(script)],
    )


async def _agent(script: Script) -> Any:
    agent = scripted_agent(script)
    return await agent.run("q", checkpoint=script.checkpoint)


def told_by_native_turn(script: Script) -> bool:
    return script.told_of_error


# -- ReAct ------------------------------------------------------------------


def _react(script: Script, *, native: bool) -> ReActAgent:
    def text(turn: Turn) -> str:
        if turn.index < 2:
            return f"Thought: look\nAction: {TOOL}({turn.index})"
        return "Thought: enough\nFinal Answer: all done"

    model = ScriptedModel(script, tool_then_answer() if native else text)
    return ReActAgent(
        tools=[effect_tool(script)],
        llm_service=model,
        native_tools=native,
        autonomy_policy=script.policy,
        checkpoint=script.checkpoint,
    )


async def _react_text(script: Script) -> Any:
    return await _react(script, native=False).run("q")


async def _react_native(script: Script) -> Any:
    return await _react(script, native=True).run("q")


def _react_says_failed(result: Any) -> bool:
    return result.error is not None


def _told_by_text(script: Script) -> bool:
    return any("Observation: Error" in prompt for prompt in script.prompts)


# -- one batch of tool calls -------------------------------------------------


async def _parallel_tools(script: Script) -> Any:
    executor = ParallelToolExecutor(
        autonomy_policy=script.policy, loop_budget=script.budget
    )
    executor.register_tool(TOOL, script.effect, category=DESTRUCTIVE)
    # One after the other, so a stop has later calls left to stop.
    return await executor.execute_parallel(
        [
            ToolCall(id="a", tool_name=TOOL, parameters={"n": 0}),
            ToolCall(id="b", tool_name=TOOL, parameters={"n": 1}, dependencies=["a"]),
        ]
    )


# -- Tree of Thoughts --------------------------------------------------------


def _thoughts(turn: Turn) -> str:
    if "expert evaluator" in turn.prompt:
        return "0.6"
    n = turn.index
    return f"1. try {n}a [EXECUTE]run({n})[/EXECUTE]\n2. try {n}b [EXECUTE]run({n}b)[/EXECUTE]"


class _Sandbox:
    """The code sandbox, its one call being the script's effect."""

    def __init__(self, script: Script) -> None:
        self._script = script

    async def execute_code_async(self, code: str, **_options: Any) -> Any:
        output = await self._script.effect(code=code)
        if getattr(output, "success", True) is False:
            return SimpleNamespace(exit_code=1, stdout="", stderr=output.message)
        return SimpleNamespace(exit_code=0, stdout=str(output), stderr="")


async def _search(script: Script, strategy: str) -> Any:
    # Scores are shared by the whole process: start from none of them.
    get_thought_cache().clear()
    engine = TreeOfThoughtsAsync(llm_service=ScriptedModel(script, _thoughts))
    return await engine.solve(
        "q",
        k=2,
        max_steps=3,
        iterations=3,
        strategy=strategy,
        tools=[_Sandbox(script)],
        checkpoint=script.checkpoint,
        enforcement_context=script.gate(),
    )


async def _tot_mcts(script: Script) -> Any:
    return await _search(script, "mcts")


async def _tot_bfs(script: Script) -> Any:
    return await _search(script, "bfs")


def _steps_say_error(result: Any) -> bool:
    return "Error" in str(result["tree_data"])


# -- corrections -------------------------------------------------------------


async def _self_corrector(script: Script) -> Any:
    model = ScriptedModel(script, lambda turn: f"better {turn.index}")
    return await SelfCorrector(llm_service=model, max_corrections=3).correct("draft")


async def _generate_workflow(script: Script) -> Any:
    good = (
        "id: w\nname: w\nnodes:\n"
        "  - {id: s, type: start, label: s}\n  - {id: e, type: end, label: e}\n"
        "edges:\n  - {id: se, source_id: s, target_id: e}\n"
    )
    model = ScriptedModel(script, lambda turn: good if turn.index else "nodes: [")
    return await generate_workflow("do it", llm=model)


LOOPS: tuple[Loop, ...] = (
    Loop(
        name="agent",
        run=_agent,
        counts_steps=True,
        sites=(
            "baselith/core/agent/_loop.py::drive",
            "baselith/core/agent/_tool_runtime.py::_run_turn",
        ),
        told_model=told_by_native_turn,
    ),
    Loop(
        name="react_text",
        run=_react_text,
        counts_steps=True,
        sites=("baselith/core/reasoning/react.py::ReActAgent._iterate",),
        recorded=("tool",),
        says_failed=_react_says_failed,
        told_model=_told_by_text,
    ),
    Loop(
        name="react_native",
        run=_react_native,
        counts_steps=True,
        sites=(
            "baselith/core/reasoning/react_native.py::run_native_loop",
            "baselith/core/reasoning/react_tools.py::ToolExecutionMixin._run_turn",
        ),
        recorded=("tool",),
        says_failed=_react_says_failed,
        told_model=told_by_native_turn,
    ),
    Loop(
        name="parallel_tools",
        run=_parallel_tools,
        sites=(
            "baselith/core/orchestration/parallel.py::"
            "ParallelToolExecutor.execute_parallel",
        ),
        points=("tool",),
        says_failed=lambda results: not all(r.success for r in results),
        says_tool_failed=lambda results: not all(r.success for r in results),
        shows=lambda results: [result.for_prompt() for result in results],
        not_applicable={
            "provider_failure": "it calls no model",
            "lost_lease": RECORDS_NOTHING,
        },
    ),
    Loop(
        name="tot_mcts",
        run=_tot_mcts,
        sites=(
            "baselith/core/reasoning/tot/mcts.py::mcts_search_async",
            "baselith/core/reasoning/tot/engine.py::TreeOfThoughts._evaluate_thoughts",
        ),
        points=("model",),
        recorded=("model",),
        not_applicable=NO_TOOL_REASONS,
    ),
    Loop(
        name="tot_bfs",
        run=_tot_bfs,
        sites=(
            "baselith/core/reasoning/tot/engine.py::TreeOfThoughts._solve",
            "baselith/core/reasoning/tot/engine.py::TreeOfThoughts._expand_contents",
        ),
        says_tool_failed=_steps_say_error,
    ),
    Loop(
        name="self_corrector",
        run=_self_corrector,
        sites=("baselith/core/reasoning/self_correction.py::SelfCorrector.correct",),
        points=("model",),
        says_failed=lambda result: not result.is_valid,
        not_applicable={**NO_TOOL_REASONS, "lost_lease": RECORDS_NOTHING},
    ),
    Loop(
        name="generate_workflow",
        run=_generate_workflow,
        sites=("baselith/core/workflows/generator.py::generate_workflow",),
        points=("model",),
        not_applicable={**NO_TOOL_REASONS, "lost_lease": RECORDS_NOTHING},
    ),
)
