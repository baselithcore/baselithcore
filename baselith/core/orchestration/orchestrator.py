"""
Central Behavioral Coordination and Intent Routing.

Acts as the 'Brain' of the Baselith-Core. Orchestrates the end-to-end
lifecycle of a user request: from intent classification and context
retrieval to parallel execution of specialized flow/stream handlers.
Implements a modular, mixin-based architecture for high extensibility.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from baselith.core.observability.logging import get_logger

from .autonomy import AutonomyLevel, AutonomyPolicy
from .contract import AgentContract, ContractValidator
from .intent_classifier import IntentClassifier
from .limits import LoopLimits
from .mixins.execution import ExecutionMixin
from .mixins.handlers import HandlersMixin
from .mixins.intent import IntentMixin
from .protocols import FlowHandler, StreamHandler

if TYPE_CHECKING:
    from baselith.core.human import HumanIntervention
    from baselith.core.learning import FeedbackCollector
    from baselith.core.memory import AgentMemory
    from baselith.core.orchestration.checkpoint import CheckpointStore
    from baselith.core.plugins import PluginRegistry, SkillService

logger = get_logger(__name__)

#: Intents the orchestrator registers itself, with no plugin involved.
#:
#: Constructing an ``Orchestrator`` is the only way to observe these at runtime,
#: and it is expensive and stateful — it builds a colony, a classifier and a
#: memory manager. A reader that only needs to know *which agents the framework
#: ships* (a catalogue, a topology view) can read this instead. Kept honest by
#: ``tests/unit/core/orchestration/test_builtin_intents.py``, which asserts it
#: matches what a real orchestrator ends up registering.
BUILTIN_INTENTS: tuple[str, ...] = (
    "qa_docs",
    "complex_reasoning",
    "vision_analysis",
    "multimodal_reasoning",
    "collaborative_task",
    "scenario_simulation",
)


class Orchestrator(IntentMixin, HandlersMixin, ExecutionMixin):
    """
    Primary Coordination Engine for Agentic Operations.

    Facilitates the seamless integration of memory, plugins, and LLM
    reasoning. Routes user prompts to the most appropriate handler
    (RAG, Vision, Swarm, etc.) based on classified intent, while
    maintaining observability and human-in-the-loop safety boundaries.
    """

    def _register_builtin_handler(self, intent: str, loader: Callable[[], Any]) -> None:
        """Register a built-in handler without letting optional dependencies break init."""
        try:
            self.register_handler(intent, loader())
        except ImportError:
            return
        except Exception as exc:
            logger.warning(
                "Failed to initialize built-in handler for intent '%s': %s",
                intent,
                exc,
            )

    def __init__(
        self,
        intent_classifier: IntentClassifier | None = None,
        plugin_registry: PluginRegistry | None = None,
        default_intent: str | None = None,
        memory_manager: AgentMemory | None = None,
        human_intervention: HumanIntervention | None = None,
        feedback_collector: FeedbackCollector | None = None,
        llm_service: Any | None = None,
        loop_limits: LoopLimits | None = None,
        agent_contract: AgentContract | None = None,
        autonomy_policy: AutonomyPolicy | None = None,
        checkpoint_store: CheckpointStore | None = None,
        skill_service: SkillService | None = None,
    ) -> None:
        """
        Initialize the system's main coordinator.

        Args:
            intent_classifier: Logic for mapping text to intents.
                Defaults to an LLM-powered classifier if None.
            plugin_registry: Source of truth for active plugins and their handlers.
            default_intent: Fallback routing (typically standard RAG).
                Defaults to ``ORCHESTRATOR_DEFAULT_INTENT`` (``qa_docs``).
            memory_manager: Interface for long-term and short-term memory retrieval.
            human_intervention: Controller for managing tasks requiring user approval.
            feedback_collector: Component for tracking performance metrics and reinforcement.
            llm_service: Explicit LLM provider used during classification.
            loop_limits: Per-request iteration/cost/tool-call caps. Defaults to
                the ``ORCHESTRATOR_LOOP_*`` settings. Brought under the run
                policy's caps when it has any.
            agent_contract: Optional machine-readable contract that gates tool
                calls and output shape.
            autonomy_policy: Optional autonomy spectrum policy. Defaults to
                ``ORCHESTRATOR_AUTONOMY_LEVEL`` (``supervised``) when omitted.
            skill_service: Catalog/activation facade over plugin-shipped
                declarative skills. Defaults to a registry-backed
                ``SkillService`` when a plugin registry is available.
        """
        from baselith.core.config.orchestration import get_orchestration_config

        orchestration_config = get_orchestration_config()
        if default_intent is None:
            default_intent = orchestration_config.default_intent
        self.plugin_registry = plugin_registry
        self.default_intent = default_intent
        self.memory_manager = memory_manager
        self.human_intervention = human_intervention
        self.feedback_collector = feedback_collector
        self.loop_limits = loop_limits or LoopLimits()
        self.agent_contract = agent_contract
        self.contract_validator = (
            ContractValidator(agent_contract) if agent_contract else None
        )
        if autonomy_policy is None:
            level = getattr(orchestration_config, "autonomy_level", "supervised")
            autonomy_policy = AutonomyPolicy(level=AutonomyLevel[level.upper()])
        self.autonomy_policy = autonomy_policy
        # Optional durable checkpoint store. When set, process(run_id=..., ...)
        # persists run state and supports resume; None keeps the loop in-memory.
        self.checkpoint_store = checkpoint_store

        # Declarative skills: default to a registry-backed catalog so any
        # plugin shipping skills/**/SKILL.md is surfaced to the loop.
        if skill_service is None and plugin_registry is not None:
            from baselith.core.plugins import SkillService as _SkillService

            skill_service = _SkillService(plugin_registry)
        self.skill_service = skill_service

        # Initialize intent classifier: the first stage of the pipeline.
        self.intent_classifier = intent_classifier or IntentClassifier(
            plugin_registry=plugin_registry,
            default_intent=default_intent,
            llm_service=llm_service,
            confidence_threshold=orchestration_config.confidence_threshold,
            telemetry_enabled=orchestration_config.enable_telemetry,
        )

        # Handler registries for specialized execution logic.
        self._flow_handlers: dict[str, FlowHandler] = {}
        self._stream_handlers: dict[str, StreamHandler] = {}

        # 1. Extensibility: Load handlers provided by registered plugins.
        self._load_plugin_handlers()

        # 2. Core Logic: Register the default RAG handler if not overridden.
        if default_intent not in self._flow_handlers and default_intent == "qa_docs":
            self._register_builtin_handler(
                default_intent,
                lambda: __import__(
                    "baselith.core.orchestration.handlers.rag",
                    fromlist=["StandardRagHandler"],
                ).StandardRagHandler(),
            )
            if default_intent in self._flow_handlers:
                logger.info(
                    "Registered StandardRagHandler for default intent 'qa_docs'"
                )
                # Streaming twin: token streaming for the default intent
                # instead of the single-chunk non-streaming fallback. Only
                # paired with the builtin handler — a plugin overriding
                # 'qa_docs' owns its own streaming story.
                try:
                    from baselith.core.orchestration.handlers.rag_stream import (
                        StandardRagStreamHandler,
                    )

                    self._stream_handlers[default_intent] = StandardRagStreamHandler()
                except ImportError:
                    pass
                except Exception as exc:
                    logger.warning(
                        "Failed to initialize streaming RAG handler: %s", exc
                    )

        # 3. Native Intelligence: Register built-in specialized handlers.
        # These are conditionally loaded based on core module availability.
        self._register_builtin_handler(
            "complex_reasoning",
            lambda: __import__(
                "baselith.core.orchestration.handlers.reasoning",
                fromlist=["ReasoningHandler"],
            ).ReasoningHandler(),
        )
        self._register_builtin_handler(
            "vision_analysis",
            lambda: __import__(
                "baselith.core.orchestration.handlers.vision",
                fromlist=["VisionHandler"],
            ).VisionHandler(),
        )
        self._register_builtin_handler(
            "multimodal_reasoning",
            lambda: __import__(
                "baselith.core.orchestration.handlers.multimodal_reasoning",
                fromlist=["MultiModalReasoningHandler"],
            ).MultiModalReasoningHandler(),
        )
        self._register_builtin_handler(
            "collaborative_task",
            lambda: __import__(
                "baselith.core.orchestration.handlers.swarm_handler",
                fromlist=["SwarmHandler"],
            ).SwarmHandler(memory_manager=memory_manager),
        )
        self._register_builtin_handler(
            "scenario_simulation",
            lambda: __import__(
                "baselith.core.orchestration.handlers.simulation_handler",
                fromlist=["SimulationHandler"],
            ).SimulationHandler(memory_manager=memory_manager),
        )

        # Synchronize classifiers with the registered handlers.
        self._register_core_intent_patterns()

    async def aclose(self, timeout: float = 5.0) -> None:
        """Drain background memory writes before shutdown.

        Each successful request schedules its memory write as a background
        task. Closing the process without waiting for them drops the last
        interactions — or fails them mid-write once the database and vector
        pools close. Call this before those pools shut down. Idempotent: new
        writes are refused once it has run.

        Args:
            timeout: Seconds to wait for pending writes before cancelling
                whatever is still running.
        """
        from baselith.core.orchestration.mixins._memory_write import drain_memory_writes

        await drain_memory_writes(self, timeout)
