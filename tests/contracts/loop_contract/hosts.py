"""The loops that host someone else's work: the orchestrator, graphs, retries, plugins."""

from __future__ import annotations

import asyncio
from itertools import pairwise
from types import SimpleNamespace
from typing import Any

import pytest

from baselith.core.loops import AttemptContext, EngineeredLoop
from baselith.core.orchestration import Orchestrator
from baselith.core.services.vision.models import VisionResponse
from baselith.core.workflows.builder import (
    NodeType,
    WorkflowDefinition,
    WorkflowEdge,
    WorkflowNode,
)
from baselith.core.workflows.executor import ExecutionStatus, WorkflowExecutor
from baselith.plugins.browser_agent import agent as browser_module
from baselith.plugins.browser_agent.agent import BrowserAgent
from baselith.plugins.coding_agent.runner.harness import TestReport
from baselith.plugins.coding_agent.runner.loop import Candidate, verified_loop

from .loop import CALLERS_WORK, Loop
from .script import RUN_ID, TOOL, Script, ScriptedModel

# -- the orchestrator --------------------------------------------------------


class _Handler:
    """A flow handler that does one unit of recorded work per request."""

    def __init__(self, script: Script) -> None:
        self._script = script

    async def _work(self, context: dict[str, Any]) -> str:
        # The run's own objects, not the ones the script made for loops that
        # run outside an orchestrator.
        self._script.adopt(context)
        return str(await self._script.recorded_work("only"))

    async def handle(self, _query: str, context: dict[str, Any]) -> dict[str, Any]:
        return {"response": await self._work(context)}


class _StreamHandler(_Handler):
    consumes_memory_context = False

    async def handle(self, _query: str, context: dict[str, Any]) -> Any:  # type: ignore[override]
        yield await self._work(context)


def _orchestrator(script: Script) -> Orchestrator:
    orchestrator = Orchestrator(
        checkpoint_store=script.new_store(),
        autonomy_policy=script.policy,
        loop_limits=script.budget.limits,
        llm_service=ScriptedModel(script, lambda _turn: "unused"),
    )
    orchestrator._flow_handlers["contract"] = _Handler(script)
    orchestrator._stream_handlers["contract"] = _StreamHandler(script)
    return orchestrator


async def _process(script: Script) -> Any:
    return await _orchestrator(script).process(
        "q", {}, intent="contract", run_id=RUN_ID
    )


async def _process_stream(script: Script) -> Any:
    context: dict[str, Any] = {}
    stream = _orchestrator(script).process_stream(
        "q", context, intent="contract", run_id=RUN_ID
    )
    text = "".join([chunk async for chunk in stream])
    return {"text": text, **context}


# -- attempts until verified -------------------------------------------------


async def _engineered(script: Script) -> Any:
    lessons: list[str] = []

    async def act(attempt: AttemptContext) -> None:
        lessons.append(attempt.lessons)
        await script.recorded_work(f"attempt {attempt.attempt}")

    async def verify() -> tuple[bool, str]:
        return False, f"not yet: {script.output}"

    loop = EngineeredLoop(act, verify, max_attempts=3, budget=script.budget)
    return SimpleNamespace(outcome=await loop.run("q"), lessons=lessons)


async def _coding(script: Script) -> Any:
    lessons: list[str] = []

    async def propose(attempt: AttemptContext, _last: Any, _report: Any) -> Candidate:
        lessons.append(attempt.lessons)
        await script.recorded_work(f"attempt {attempt.attempt}")
        return Candidate(code="x = 1", tests="assert x")

    async def run_tests(_candidate: Candidate) -> TestReport:
        return TestReport(failed=1, failures=(("test_it", f"E   {script.output}"),))

    outcome = await verified_loop("q", propose, run_tests, max_attempts=3)
    return SimpleNamespace(outcome=outcome, lessons=lessons)


def _lost(value: Any) -> bool:
    return value.outcome.status != "success"


def _out_of_budget(value: Any) -> bool:
    return value.outcome.status == "budget_exceeded"


# -- workflow graphs ---------------------------------------------------------


async def _workflow(script: Script) -> Any:
    """START -> LLM -> TOOL -> LLM -> TOOL -> LLM -> END."""
    nodes = [WorkflowNode(id="start", type=NodeType.START, label="start")]
    for i in range(3):
        prompt = {"prompt": "go on from {{ output }}"}
        nodes.append(
            WorkflowNode(id=f"m{i}", type=NodeType.LLM, label=f"m{i}", config=prompt)
        )
        if i < 2:
            nodes.append(
                WorkflowNode(
                    id=f"t{i}",
                    type=NodeType.TOOL,
                    label=f"t{i}",
                    tool_id=TOOL,
                    config={"arguments": {"n": i}, "category": "destructive"},
                )
            )
    nodes.append(WorkflowNode(id="end", type=NodeType.END, label="end"))
    workflow = WorkflowDefinition(id="w", name="w")
    for node in nodes:
        workflow.add_node(node)
    for here, there in pairwise(nodes):
        workflow.add_edge(
            WorkflowEdge(
                id=f"{here.id}-{there.id}", source_id=here.id, target_id=there.id
            )
        )
    executor = WorkflowExecutor(
        tools={TOOL: script.effect},
        services={"llm": ScriptedModel(script, lambda turn: f"text {turn.index}")},
    )
    return await executor.execute(
        workflow, "q", checkpoint=script.checkpoint, gate_context=script.gate()
    )


def _workflow_failed(result: Any) -> bool:
    return result.status is ExecutionStatus.FAILED


# -- the browser plugin ------------------------------------------------------


class _Page:
    """A page whose title is outside text and whose clicks are the effect."""

    url = "https://example.com/"

    def __init__(self, script: Script) -> None:
        self._script = script

    async def screenshot(self, **_options: Any) -> bytes:
        return b"png"

    async def evaluate(self, *_args: Any) -> str:
        return str(self._script.output)

    async def title(self) -> str:
        return str(self._script.output)

    async def click(self, selector: str, **_options: Any) -> None:
        await self._script.effect(selector=selector)


class _Vision:
    """A vision service that clicks twice, then says it is done."""

    def __init__(self, script: Script) -> None:
        self._script = script

    async def analyze(self, request: Any) -> VisionResponse:
        index = await self._script.model_turn(request.prompt)
        action = (
            f'{{"action": "click", "selector": "#b{index}", "reasoning": "r"}}'
            if index < 2
            else '{"action": "done", "reasoning": "finished"}'
        )
        return VisionResponse(success=True, content=action, provider="p", model="m")


class _NoPauses:
    """``asyncio`` for the browser loop, minus the seconds it gives a page to settle."""

    def __getattr__(self, name: str) -> Any:
        return getattr(asyncio, name)

    async def sleep(self, _seconds: float) -> None:
        await asyncio.sleep(0)


async def _browser(script: Script) -> Any:
    agent = BrowserAgent(max_steps=5, vision_service=_Vision(script))  # type: ignore[arg-type]
    agent._page = _Page(script)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(browser_module, "asyncio", _NoPauses())
        return await agent.execute_task("q")


LOOPS: tuple[Loop, ...] = (
    Loop(
        name="orchestrator",
        run=_process,
        sites=(),
        says_failed=lambda result: bool(result.get("error")),
        says_over_budget=lambda result: result.get("error_code") == "budget_exceeded",
        says_paused=lambda result: result.get("awaiting_approval") is True,
        says_tool_failed=lambda result: bool(result.get("error")),
        tool_failures=("raise",),
        not_applicable={"ledger": CALLERS_WORK, "envelope": CALLERS_WORK},
    ),
    Loop(
        name="orchestrator_stream",
        run=_process_stream,
        sites=(),
        says_failed=lambda result: bool(result.get("run_error_code")),
        says_over_budget=lambda result: (
            result.get("run_error_code") == "budget_exceeded"
        ),
        says_paused=lambda result: result.get("awaiting_approval") is True,
        says_tool_failed=lambda result: bool(result.get("run_error_code")),
        tool_failures=("raise",),
        not_applicable={"ledger": CALLERS_WORK, "envelope": CALLERS_WORK},
    ),
    Loop(
        name="engineered_loop",
        run=_engineered,
        counts_steps=True,
        sites=(
            "baselith/core/loops/engineered.py::EngineeredLoop.run",
            "baselith/core/loops/flow_handler.py::LoopFlowHandler.handle",
        ),
        says_failed=_lost,
        says_over_budget=_out_of_budget,
        says_tool_failed=_lost,
        shows=lambda value: value.lessons,
        tool_failures=("raise",),
        not_applicable={"ledger": CALLERS_WORK},
    ),
    Loop(
        name="workflow",
        run=_workflow,
        sites=(
            "baselith/core/workflows/executor.py::WorkflowExecutor._run_chain",
            "baselith/core/workflows/nodes_data.py::handle_iteration",
        ),
        says_failed=_workflow_failed,
        says_over_budget=lambda result: result.error_code == "budget_exceeded",
        says_tool_failed=_workflow_failed,
        outside_content=("result",),
    ),
    Loop(
        name="coding_agent",
        run=_coding,
        sites=("baselith/plugins/coding_agent/runner/loop.py::verified_loop",),
        says_failed=_lost,
        says_over_budget=_out_of_budget,
        says_tool_failed=_lost,
        shows=lambda value: value.lessons,
        outside_content=("result",),
        tool_failures=("raise",),
        not_applicable={"ledger": CALLERS_WORK},
    ),
    Loop(
        name="browser_agent",
        run=_browser,
        sites=(
            "baselith/plugins/browser_agent/agent/__init__.py::BrowserAgent._run_task",
        ),
        says_failed=lambda result: not result.success,
        says_tool_failed=lambda result: not result.success,
        told_model=lambda script: any("click: failed" in p for p in script.prompts),
        outside_content=("result",),
        # A click that fails raises: the page has no other way to say it.
        tool_failures=("raise",),
        not_applicable={
            "approval": "the task is approved as a whole before it starts, and its "
            "single actions are not asked about"
        },
    ),
)
