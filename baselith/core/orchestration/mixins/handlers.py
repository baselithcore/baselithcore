"""Handlers Mixin for Orchestrator."""

from typing import TYPE_CHECKING, Optional

from baselith.core.observability.logging import get_logger

if TYPE_CHECKING:
    from baselith.core.orchestration.protocols import FlowHandler, StreamHandler
    from baselith.core.plugins import PluginRegistry
    from baselith.core.workflows.builder import WorkflowDefinition
    from baselith.core.workflows.executor import WorkflowExecutor

logger = get_logger(__name__)


class HandlersMixin:
    """Mixin for flow and stream handlers registry."""

    plugin_registry: Optional["PluginRegistry"]
    _flow_handlers: dict[str, "FlowHandler"]
    _stream_handlers: dict[str, "StreamHandler"]

    def _load_plugin_handlers(self) -> None:
        """Load flow handlers from plugin registry."""
        # ``is None``: a registry holding only discovered plugins has a length of
        # zero, and its handlers activate their plugin when they are called.
        if self.plugin_registry is None:
            return

        try:
            plugin_handlers = self.plugin_registry.get_all_flow_handlers()
            for intent, handler in plugin_handlers.items():
                self.register_handler(intent, handler)
                logger.info(f"Loaded plugin handler for intent: {intent}")
        except Exception as e:
            logger.warning(f"Failed to load plugin handlers: {e}")

    def register_handler(
        self,
        intent: str,
        handler: "FlowHandler",
        stream_handler: Optional["StreamHandler"] = None,
    ) -> None:
        """
        Register a flow handler for an intent.

        Args:
            intent: Intent name to handle
            handler: Flow handler instance
            stream_handler: Optional streaming handler for the same intent
        """
        self._flow_handlers[intent] = handler
        if stream_handler:
            self._stream_handlers[intent] = stream_handler
        logger.debug(f"Registered handler for intent: {intent}")

    def register_workflow(
        self,
        intent: str,
        workflow: "WorkflowDefinition",
        executor: "WorkflowExecutor | None" = None,
    ) -> None:
        """Register a workflow graph as the handler for an intent.

        The recommended way to route an intent into a declarative graph
        (unification: graphs are first-class handlers). Sugar over
        ``register_handler(intent, WorkflowFlowHandler(workflow, executor))``
        — the graph inherits the request's durable checkpoint from the
        orchestration context like any other handler.

        Args:
            intent: Intent name to route into the graph.
            workflow: The ``WorkflowDefinition`` to execute.
            executor: Optional pre-configured ``WorkflowExecutor``
                (agents/tools registries, ``max_steps``).
        """
        from baselith.core.workflows.flow_handler import WorkflowFlowHandler

        self.register_handler(intent, WorkflowFlowHandler(workflow, executor=executor))

    def get_registered_intents(self) -> list[str]:
        """Get list of registered intent names."""
        return list(self._flow_handlers.keys())

    def has_stream_handler(self, intent: str) -> bool:
        """Check if a streaming handler exists for an intent."""
        return intent in self._stream_handlers
