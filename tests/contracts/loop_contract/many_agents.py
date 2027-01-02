"""The loops of several agents: swarms, crews, chats and debates."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

from baselith.core.agent import Agent, Crew
from baselith.core.agent.crew import Task as CrewTask
from baselith.core.agent.group_chat import GroupChat, LLMManagerSelector
from baselith.core.config.swarm import AuctionConfig, SwarmConfig
from baselith.core.meta.debate import InternalDebate
from baselith.core.meta.ensemble import PersonaEnsemble
from baselith.core.meta.generator_challenger import (
    Critique,
    GeneratorChallengerProtocol,
    Verdict,
)
from baselith.core.meta.types import DebateRole, Perspective
from baselith.core.orchestration.handlers.simulation_handler import SimulationHandler
from baselith.core.orchestration.handlers.swarm_handler import SwarmHandler
from baselith.core.personas.manager import Persona
from baselith.core.swarm.colony import Colony
from baselith.core.swarm.types import AgentProfile, Capability, Task

from .loop import CALLERS_WORK, NO_TOOL_REASONS, RECORDS_NOTHING, Loop
from .script import Script, ScriptedModel, Turn
from .single_agent import scripted_agent, told_by_native_turn

# -- swarm and simulation ----------------------------------------------------


class _Memory:
    """A memory manager whose recall and graph answer with outside text."""

    def __init__(self, script: Script) -> None:
        self._script = script
        self.graph_provider = self if script.outside == "graph" else None

    async def recall(self, *_args: Any, **_options: Any) -> list[Any]:
        if self._script.outside != "memory":
            return []
        return [SimpleNamespace(content=self._script.output, score=1.0, metadata={})]

    async def query_graph(self, **_options: Any) -> list[dict[str, str]]:
        return [{"source": "a", "relation": "says", "target": str(self._script.output)}]

    async def add_memory(self, **_options: Any) -> None:
        return None


def _swarm_reply(turn: Turn) -> str:
    prompt, n = turn.prompt, turn.index
    if "JSON" in prompt and "capability" in prompt:
        return json.dumps(
            [
                {"description": f"part {n}a", "capability": "research"},
                {"description": f"part {n}b", "capability": "analysis"},
            ]
        )
    return f"contribution {n}"


def _swarm(script: Script, kind: type[SwarmHandler]) -> SwarmHandler:
    return kind(
        colony_config=SwarmConfig(auction=AuctionConfig(tie_breaker="first")),
        llm_service=ScriptedModel(script, _swarm_reply),
        memory_manager=_Memory(script) if script.outside else None,
    )


async def _run_swarm(script: Script) -> Any:
    return await _swarm(script, SwarmHandler).handle("q", script.gate())


async def _run_simulation(script: Script) -> Any:
    context = {**script.gate(), "rounds": 2}
    return await _swarm(script, SimulationHandler).handle("q", context)


def _handler_failed(result: Any) -> bool:
    return bool(result.get("error"))


_SWARM_REASONS = {
    "approval": "its sub-tasks are model calls, gated as reads that need no approval",
    "ledger": "its sub-tasks are model calls with no effect to record",
    "tool_failure": "it calls no tool; a failed sub-task is a failed model call",
}

# -- colony batch ------------------------------------------------------------


async def _colony_batch(script: Script) -> Any:
    colony = Colony(config=SwarmConfig(auction=AuctionConfig(tie_breaker="first")))
    for name in ("a1", "a2"):
        colony.register_agent(
            AgentProfile(
                id=name,
                name=name,
                capabilities=[Capability(name="work", proficiency=0.9)],
            )
        )
    tasks = [
        Task(description=f"t{i}", required_capabilities=["work"]) for i in range(2)
    ]

    async def execute(task: Task, _agent: AgentProfile) -> Any:
        return await script.recorded_work(task.description)

    return await colony.execute_batch(tasks, execute)


# -- crews -------------------------------------------------------------------


def _manager(script: Script) -> Agent[Any]:
    def reply(turn: Turn) -> str:
        if "STRICT JSON" in turn.prompt:
            return '{"reasoning": "fine", "verdict": "APPROVED", "feedback": ""}'
        return "please do it well"

    return Agent(llm_service=ScriptedModel(script, reply))


async def _crew(script: Script, process: str) -> Any:
    workers = [scripted_agent(script, times=1) for _ in range(2)]
    crew = Crew(
        agents=workers,
        tasks=[
            CrewTask(description=f"part {i}", agent=worker)
            for i, worker in enumerate(workers)
        ],
        process=process,
        manager=_manager(script) if process == "hierarchical" else None,
    )
    return await crew.run(checkpoint=script.checkpoint)


async def _crew_sequential(script: Script) -> Any:
    return await _crew(script, "sequential")


async def _crew_parallel(script: Script) -> Any:
    return await _crew(script, "parallel")


async def _crew_hierarchical(script: Script) -> Any:
    return await _crew(script, "hierarchical")


# -- conversations -----------------------------------------------------------


class _Speaker:
    """A participant that is a typed agent with a tool."""

    capabilities = ["work"]

    def __init__(self, name: str, script: Script) -> None:
        self.name = name
        self._script = script

    async def respond(self, topic: str, transcript: list[Any]) -> str:
        agent = scripted_agent(self._script, times=1)
        result = await agent.run(f"{self.name} turn {len(transcript)}: {topic}")
        return str(result.text)


async def _group_chat(script: Script) -> Any:
    def moderate(turn: Turn) -> str:
        speaker = "s1" if "s0:" in turn.prompt else "s0"
        return json.dumps({"reasoning": "r", "speaker": speaker})

    chat = GroupChat(
        [_Speaker("s0", script), _Speaker("s1", script)],
        LLMManagerSelector(ScriptedModel(script, moderate)),
        max_rounds=2,
    )
    return await chat.run("q", checkpoint=script.checkpoint)


async def _ensemble(script: Script) -> Any:
    personas = [Persona(name=f"p{i}", description="d") for i in range(3)]
    ensemble = PersonaEnsemble(personas)
    ensemble._llm_service = ScriptedModel(script, lambda turn: f"view {turn.index}")  # type: ignore[assignment]
    return await ensemble.generate_perspectives("q")


async def _debate(script: Script) -> Any:
    def reply(turn: Turn) -> str:
        n = turn.index
        if "AGREEMENTS" in turn.prompt:
            return f"AGREEMENTS:\n- a{n}\nDISAGREEMENTS:\n- d{n}"
        return f"counter {n}"

    debate = InternalDebate(max_rounds=2)
    debate._llm_service = ScriptedModel(script, reply)  # type: ignore[assignment]
    views = [
        Perspective(persona_name="a", role=DebateRole.ADVOCATE, content="yes"),
        Perspective(persona_name="c", role=DebateRole.CRITIC, content="no"),
    ]
    return await debate.run(views, "q")


async def _generator_challenger(script: Script) -> Any:
    async def generator(_prompt: str, rounds: Any) -> str:
        return str(await script.recorded_work(f"g{len(rounds)}"))

    async def challenger(_answer: str, rounds: Any) -> Critique:
        await script.model_turn(f"criticise {len(rounds)}")
        return Critique("weak")

    return await GeneratorChallengerProtocol(max_rounds=2).run(
        "q",
        generator=generator,
        challenger=challenger,
        judge=lambda _answer, _critique: Verdict.REVISE,
    )


_CALLERS = {"ledger": CALLERS_WORK, "envelope": CALLERS_WORK}

LOOPS: tuple[Loop, ...] = (
    Loop(
        name="swarm",
        run=_run_swarm,
        counts_steps=True,
        sites=(
            "baselith/core/orchestration/handlers/swarm_execution.py::"
            "SubtaskExecutionMixin._execute_subtasks",
        ),
        points=("model",),
        capped=("model", "tool"),
        recorded=("model",),
        says_failed=_handler_failed,
        outside_content=("memory", "graph"),
        not_applicable=_SWARM_REASONS,
    ),
    Loop(
        name="simulation",
        run=_run_simulation,
        counts_steps=True,
        sites=(
            "baselith/core/orchestration/handlers/simulation_handler.py::"
            "SimulationHandler._simulate_in_colony",
        ),
        points=("model",),
        capped=("model", "tool"),
        recorded=("model",),
        says_failed=_handler_failed,
        outside_content=("memory", "graph"),
        not_applicable=_SWARM_REASONS,
    ),
    Loop(
        name="colony_batch",
        run=_colony_batch,
        sites=("baselith/core/swarm/colony_batch.py::run_batch",),
        says_failed=lambda batch: bool(batch.failed),
        says_tool_failed=lambda batch: bool(batch.failed),
        tool_failures=("raise",),
        not_applicable=_CALLERS,
    ),
    Loop(
        name="crew_sequential",
        run=_crew_sequential,
        counts_steps=True,
        sites=("baselith/core/agent/crew.py::Crew._run",),
        told_model=told_by_native_turn,
    ),
    Loop(
        name="crew_parallel",
        run=_crew_parallel,
        counts_steps=True,
        sites=("baselith/core/agent/crew.py::Crew._run",),
        told_model=told_by_native_turn,
    ),
    Loop(
        name="crew_hierarchical",
        run=_crew_hierarchical,
        counts_steps=True,
        sites=("baselith/core/agent/crew_hierarchical.py::run_hierarchical",),
        told_model=told_by_native_turn,
    ),
    Loop(
        name="group_chat",
        run=_group_chat,
        counts_steps=True,
        sites=("baselith/core/agent/group_chat.py::GroupChat._converse",),
        says_over_budget=lambda result: result.terminated_by == "budget",
        told_model=told_by_native_turn,
    ),
    Loop(
        name="ensemble",
        run=_ensemble,
        sites=(
            "baselith/core/meta/ensemble.py::PersonaEnsemble.generate_perspectives",
        ),
        points=("model",),
        not_applicable={**NO_TOOL_REASONS, "lost_lease": RECORDS_NOTHING},
    ),
    Loop(
        name="debate",
        run=_debate,
        sites=(
            "baselith/core/meta/debate.py::InternalDebate.run",
            "baselith/core/meta/debate.py::InternalDebate._run_round",
        ),
        points=("model",),
        not_applicable={**NO_TOOL_REASONS, "lost_lease": RECORDS_NOTHING},
    ),
    Loop(
        name="generator_challenger",
        run=_generator_challenger,
        sites=(
            "baselith/core/meta/generator_challenger.py::"
            "GeneratorChallengerProtocol.run",
        ),
        tool_failures=("raise",),
        not_applicable=_CALLERS,
    ),
)
