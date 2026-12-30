"""
Evolution Service.

Handles agent self-improvement by monitoring performance and triggering
automatic fine-tuning and memory refinement.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from baselith.core.events import EventNames, get_event_bus
from baselith.core.memory import AgentMemory
from baselith.core.observability.logging import get_logger

if TYPE_CHECKING:
    from baselith.core.learning.auto_finetuning import AutoFineTuningService

logger = get_logger(__name__)


class EvolutionService:
    """
    Service for agent self-evolution.

    Monitors evaluation results and manages agent updates,
    fine-tuning, and memory pruning.
    """

    def __init__(
        self,
        memory_manager: AgentMemory | None = None,
        enable_auto_finetuning: bool = True,
    ):
        self.event_bus = get_event_bus()
        self.memory_manager = memory_manager
        self._running = False
        # Handle returned by ``event_bus.subscribe`` so :meth:`stop` actually
        # detaches the handler instead of leaving it on the bus forever.
        self._unsubscribe: Callable[[], None] | None = None
        self._tasks: set[asyncio.Task] = set()
        self._enable_auto_finetuning = enable_auto_finetuning
        self._auto_ft_service: AutoFineTuningService | None = None

    @property
    def auto_finetuning_service(self) -> AutoFineTuningService | None:
        """Lazy load AutoFineTuningService."""
        if self._auto_ft_service is None and self._enable_auto_finetuning:
            try:
                from baselith.core.learning.auto_finetuning import AutoFineTuningService

                self._auto_ft_service = AutoFineTuningService()
            except Exception as e:
                logger.error(f"Failed to load AutoFineTuningService: {e}")
        return self._auto_ft_service

    def start(self) -> None:
        """Start evolution monitoring."""
        if self._running:
            return

        self._running = True
        self._unsubscribe = self.event_bus.subscribe(
            EventNames.EVALUATION_COMPLETED, self._on_evaluation_completed
        )

        # Start auto fine-tuning service if enabled
        if self.auto_finetuning_service:
            self.auto_finetuning_service.start()

        logger.info("EvolutionService started")

    def stop(self) -> None:
        """Stop evolution monitoring and drop the EVALUATION_COMPLETED subscription."""
        if self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None
        self._running = False
        if self._auto_ft_service:
            self._auto_ft_service.stop()
        logger.info("EvolutionService stopped")

    async def _on_evaluation_completed(self, data: dict[str, Any]) -> None:
        """Process evaluation results.

        A low score stores a "Lesson Learned" (the judge's feedback), a high
        one a "Best Practice" (the start of the answer itself). Both quote the
        exchange they came from, so they are stamped with its owner (see
        :meth:`_owned`) instead of being shared with every caller of the tenant.
        """
        if not self._running:
            return

        score = data.get("score", 0.0)
        logger.debug(f"EvolutionService processing score: {score}")

        # Update memory based on performance if memory manager exists
        if self.memory_manager:
            if score < 0.4:
                # Store Lesson Learned
                await self.memory_manager.remember(
                    content=f"Lesson Learned from {data.get('intent', 'unknown_intent')}: {data.get('feedback', '')}",
                    metadata=self._owned(
                        {
                            "title": "Lesson Learned",
                            "score": score,
                            "type": "lesson_learned",
                            "intent": data.get("intent", ""),
                        },
                        data,
                    ),
                )
            elif score > 0.9:
                # Store Best Practice
                await self.memory_manager.remember(
                    content=f"Best Practice for {data.get('intent', 'unknown_intent')}: {data.get('response', '')[:200]}...",
                    metadata=self._owned(
                        {
                            "title": "Best Practice",
                            "score": score,
                            "type": "best_practice",
                            "intent": data.get("intent", ""),
                        },
                        data,
                    ),
                )

    @staticmethod
    def _owned(metadata: dict[str, Any], data: dict[str, Any]) -> dict[str, Any]:
        """Stamp ``metadata`` with the owner of the evaluated exchange.

        The event bus runs the handler under the tenant and user that emitted
        the event, so the owner is resolved the way chat memory resolves it
        (:func:`~baselith.core.orchestration.mixins._context_assembly.resolve_memory_scope`):
        the bound user, else the event's ``conversation_id``. The memory layer
        keeps a scoped item out of every other owner's recall and prompt
        context; the tenant boundary is the memory layer's own. With no known
        owner the item stays shared, as it always was.

        Args:
            metadata: The lesson's metadata; returned stamped.
            data: The ``EVALUATION_COMPLETED`` payload.

        Returns:
            ``metadata``, with the owner under ``memory_scope`` when known.
        """
        from baselith.core.memory.mixins.search import SCOPE_METADATA_KEY
        from baselith.core.orchestration.mixins._context_assembly import (
            resolve_memory_scope,
        )

        scope = resolve_memory_scope(data)
        if scope.key is not None:
            metadata[SCOPE_METADATA_KEY] = scope.key
        return metadata

    def get_evolution_stats(self) -> dict[str, Any]:
        """Get evolution metrics."""
        stats: dict[str, Any] = {
            "running": self._running,
            "auto_ft_enabled": self._enable_auto_finetuning,
        }

        if self._auto_ft_service:
            stats["auto_finetuning"] = self._auto_ft_service.get_stats()

        return stats

    async def trigger_manual_finetuning(self) -> str | None:
        """Manually trigger fine-tuning through the service."""
        if self.auto_finetuning_service:
            return await self.auto_finetuning_service.trigger_finetuning()
        logger.warning("AutoFineTuningService not available")
        return None
