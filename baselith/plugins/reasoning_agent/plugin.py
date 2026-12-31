"""
Reasoning Agent Plugin.

Exposes the Tree of Thoughts engine to the BaselithCore orchestration layer.
"""

import hashlib
from collections.abc import Callable
from typing import Any

from baselith.core.orchestration.checkpoint_scope import (
    bind_checkpoint,
    resolve_checkpoint,
)
from baselith.core.plugins import AgentPlugin
from baselith.core.reasoning.tot.answer import compose_answer

from .agent import ReasoningAgent


class ReasoningAgentPlugin(AgentPlugin):
    """
    Plugin that exposes the Reasoning Agent (Tree of Thoughts).
    """

    def get_intent_patterns(self) -> list[dict[str, Any]]:
        """
        Return intent recognition patterns for the orchestrator.

        The annotation used to claim ``list[tuple[str, str, float]]``, which
        matched neither the value returned below nor the base-class contract
        (``Plugin.get_intent_patterns``); the orchestrator reads these as
        mappings.

        Returns:
            List of intent definitions with ``name``, ``patterns``,
            ``description`` and ``priority``.
        """
        return [
            {
                "name": "reasoning",
                "patterns": [
                    "analizza",
                    "analyze",
                    "confronta",
                    "compare",
                    "pianifica",
                    "plan",
                    "reason",
                    "ragiona",
                    "risolvi",
                    "solve",
                    "step by step",
                ],
                "description": "Requests requiring complex reasoning, planning, or multi-step analysis.",
                "priority": 10,
            }
        ]

    def create_agent(self, service: Any, **kwargs) -> ReasoningAgent:
        """Create reasoning agent instance."""
        try:
            from baselith.core.services.sandbox.service import SandboxService

            sandbox = SandboxService()
        except ImportError:
            sandbox = None

        return ReasoningAgent(service, sandbox_service=sandbox)

    def get_flow_handlers(self) -> dict[str, Any]:
        """Return flow handler for reasoning intent."""
        return {
            "reasoning": ReasoningFlowHandler(
                self.create_agent(None), config_provider=self.get_config
            )  # Helper to create agent lazy or we need access to service
        }

    async def initialize(self, config: dict[str, Any]) -> None:
        """Initialize the plugin."""
        await super().initialize(config)
        # Store config for agent creation if needed
        self._config = config
        print("🧠 Reasoning Agent Plugin initialized.")

    async def shutdown(self) -> None:
        """Shutdown the plugin."""
        print("🧠 Reasoning Agent Plugin shutting down.")
        await super().shutdown()


#: Ceilings on the per-request search shape. Tree-of-Thoughts cost grows with
#: branching_factor x depth (plus the MCTS iteration budget), and both values
#: may arrive from the request context or plugin config; unclamped, one caller
#: could order an arbitrarily large tree of LLM calls.
MAX_REASONING_STEPS = 10
MAX_BRANCHING_FACTOR = 5

#: What a turn answers when the search found no thought at all.
NO_SOLUTION = "No solution found."


def _bounded_int(value: Any, default: int, ceiling: int) -> int:
    """Coerce ``value`` to an int in ``[1, ceiling]``, else use ``default``."""
    if isinstance(value, bool):
        return default
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(1, min(number, ceiling))


class ReasoningFlowHandler:
    """Handles visual workflow execution for reasoning nodes."""

    def __init__(
        self,
        agent: ReasoningAgent,
        config_provider: Callable[[str, Any], Any] | None = None,
    ):
        """
        Initialize flow handler.

        Args:
            agent: The ReasoningAgent instance.
            config_provider: ``(key, default) -> value`` lookup into the plugin
                config (``configs/plugins.yaml`` ``reasoning_agent:`` entry).
                Request ``context`` keys still take precedence per call.
        """
        self.agent = agent
        self._config_provider = config_provider

    def _setting(self, key: str, default: Any) -> Any:
        if self._config_provider is None:
            return default
        try:
            value = self._config_provider(key, default)
        except Exception:
            return default
        return default if value is None else value

    async def handle(self, query: str, context: dict[str, Any]) -> dict[str, Any]:
        """Handle reasoning request."""
        # Per-request context overrides the plugin config, which overrides defaults
        max_steps = _bounded_int(
            context.get("max_steps", self._setting("max_steps", 5)),
            5,
            MAX_REASONING_STEPS,
        )
        branching_factor = _bounded_int(
            context.get("branching_factor", self._setting("branching_factor", 3)),
            3,
            MAX_BRANCHING_FACTOR,
        )

        identity = {
            "query": hashlib.sha256(query.encode("utf-8")).hexdigest()[:16],
            "max_steps": max_steps,
            "branching_factor": branching_factor,
        }
        checkpoint = resolve_checkpoint(context.get("checkpoint"))
        scope = checkpoint and checkpoint.scope("reasoning_agent", identity)

        result = await self._solve(context, query, identity, scope)
        answer, source = await self._answer(query, result, identity, scope)

        # The orchestrator reads the answer from ``response`` (the flow-handler
        # contract); ``content`` stays for callers that read it from here.
        return {
            "type": "reasoning_result",
            "response": answer,
            "content": answer,
            "metadata": {
                "answer": source,
                "steps": result.get("steps", []),
                "tree_visualization": result.get("tree_visualization", ""),
            },
        }

    async def _solve(
        self,
        context: dict[str, Any],
        query: str,
        identity: dict[str, Any],
        scope: Any | None,
    ) -> dict[str, Any]:
        """The search, recorded as one checkpoint step when the run has a checkpoint.

        A resumed run whose search had finished replays its result instead of searching
        again. The scope is bound as ambient while the search runs, so the engine's own
        per-call steps (generation, evaluation) nest under it and an interrupted search
        resumes from its recorded calls.
        """

        async def search() -> dict[str, Any]:
            return await self.agent.solve(
                problem_description=query,
                max_steps=identity["max_steps"],
                branching_factor=identity["branching_factor"],
                # Gates each model-written [EXECUTE] like any other tool.
                enforcement_context=context,
            )

        if scope is None:
            return await search()

        async def recorded_search() -> dict[str, Any]:
            with bind_checkpoint(scope):
                return await search()

        result: dict[str, Any] = await scope.run_step(
            "solve", identity, recorded_search, category="reasoning"
        )
        return result

    async def _answer(
        self,
        query: str,
        result: dict[str, Any],
        identity: dict[str, Any],
        scope: Any | None,
    ) -> tuple[str, str]:
        """The text the person reads, and where it came from.

        The search ends on a thought (one step of plan), not on an answer, so the
        answer is written from the path that led to it, as the core
        ``complex_reasoning`` handler does and under the same
        ``TOT_ANSWER_SYNTHESIS`` switch. Recorded as its own step, so a resumed run
        does not pay for it again.
        """
        from baselith.core.config.reasoning import get_reasoning_config

        thought = str(result.get("best_solution") or NO_SOLUTION)
        if not get_reasoning_config().answer_synthesis:
            return thought, "thought"

        async def write() -> list[str]:
            return list(await compose_answer(self.agent.llm_service, query, result))

        text, source = (
            await write()
            if scope is None
            else await scope.run_step("answer", identity, write, category="reasoning")
        )
        return (text, source) if text else (thought, "thought")
