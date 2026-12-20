"""
Memory Manager Module.

This module acts as the central orchestrator for BaselithCore's
hierarchical memory system. It integrates multiple specialized
mixins to provide a unified 'AgentMemory' interface that handles
everything from raw storage to semantic context synthesis.
"""

from typing import TYPE_CHECKING, Any, Optional

from baselith.core.observability.logging import get_logger

from .interfaces import MemoryProvider
from .mixins.context import ContextMixin
from .mixins.optimization import OptimizationMixin
from .mixins.search import RecallScope, SearchMixin
from .mixins.storage import StorageMixin
from .tenant_state import TenantScopedState
from .types import MemoryItem

if TYPE_CHECKING:
    from baselith.core.interfaces.services import EmbedderProtocol
    from baselith.core.memory.folding import ContextFolder

    from .interfaces import GraphMemoryProvider

logger = get_logger(__name__)


class AgentMemory(StorageMixin, SearchMixin, OptimizationMixin, ContextMixin):
    """
    Unified manager for tiered agent memory.

    This class coordinates between volatile short-term (working) memory
    and persistent long-term storage providers. It leverages mixins
    to separate concerns like semantic search, content optimization,
    and prompt-ready context extraction.

    Patterns:
    - Layered Memory: Dynamic switching between episodic and semantic stores.
    - Proactive Compression: Folding and summarization via OptimizationMixin.

    Tenancy:
        The working-memory buffer is **per tenant**. An ``AgentMemory`` is
        commonly a process-wide singleton (:func:`baselith.core.memory.get_memory`), so
        a single shared list handed one tenant's turns to the next tenant's
        context builder. Both buffers below resolve to the tenant bound to the
        current context (see :mod:`baselith.core.memory.tenant_state`); every method
        keeps its signature and its per-tenant view of the data.

        Inside one tenant the buffer is shared by every caller. Items written
        for one owner carry a ``memory_scope`` metadata key (see
        :class:`~baselith.core.memory.mixins.search.RecallScope`); ``recall``,
        ``get_context`` and ``get_context_async`` given a ``scope`` return only
        that owner's items plus unscoped (shared) ones. Without a ``scope``
        they behave as before and see the whole tenant buffer.
    """

    # Data descriptors, not instance attributes: reads, writes, ``append``,
    # ``pop`` and whole-list rebinds by the mixins all land in the calling
    # tenant's buffer.
    _working_memory: TenantScopedState[list[MemoryItem]] = TenantScopedState(
        lambda _self: []
    )
    _working_memory_embeddings: TenantScopedState[list[list[float]]] = (
        TenantScopedState(lambda _self: [])
    )

    def __init__(
        self,
        provider: MemoryProvider | None = None,
        graph_provider: Optional["GraphMemoryProvider"] = None,
        embedder: Optional["EmbedderProtocol"] = None,
        similarity_threshold: float = 0.7,
        short_term_limit: int = 50,  # Legacy param support
        working_memory_limit: int = 10,  # Legacy param support
        context_folder: Optional["ContextFolder"] = None,
        llm_service: Any | None = None,
    ):
        """
        Configure the memory orchestration layer.

        Args:
            provider: The persistent storage implementation (e.g., PostgreSQL, Redis).
            embedder: A service for generating vector embeddings (e.g., OpenAI, Ollama).
            similarity_threshold: Minimum cosine similarity for semantic matches (0.0-1.0).
            short_term_limit: Maximum items retained in the rolling buffer.
            working_memory_limit: Size limit for active 'top-of-mind' context.
            context_folder: Service for hierarchical organization and folding.
            llm_service: Summarizer used by compaction. Without one,
                :meth:`compress_old_memories` refuses to run rather than
                replace a batch of memories with a truncation of three of
                them.
        """
        self.provider = provider
        self.llm_service = llm_service
        self.graph_provider = graph_provider
        self.embedder = embedder
        self.similarity_threshold = similarity_threshold
        if context_folder is None:
            # Config-driven default so every construction site (bootstrap,
            # module singleton, direct use) gets folding without wiring code.
            # Off by default: context stays on the truncation fast-path.
            try:
                from baselith.core.config.memory import get_memory_runtime_config

                runtime_config = get_memory_runtime_config()
                if runtime_config.context_folding_enabled:
                    from baselith.core.memory.folding import (
                        ContextFolder,
                        FoldingConfig,
                    )

                    context_folder = ContextFolder(
                        config=FoldingConfig(
                            fold_threshold_chars=(
                                runtime_config.context_fold_threshold_chars
                            )
                        )
                    )
            except Exception:  # pragma: no cover - config unavailable
                logger.debug("context_folding_config_unavailable", exc_info=True)
                context_folder = None
        self.context_folder = context_folder
        # The working-memory buffers are class-level tenant-scoped descriptors
        # (see above) — created lazily per tenant on first access, so nothing
        # is initialized here. Initializing them would also bind a tenant at
        # construction time, which for a process-wide singleton is exactly the
        # wrong moment to resolve one.
        self._working_memory_limit = working_memory_limit or 10

    def get_context(
        self, max_tokens: int = 2000, scope: RecallScope | None = None
    ) -> str:
        """Format working memory for a prompt, optionally for one owner only.

        Args:
            max_tokens: Token budget for the returned context.
            scope: Keep only the items this scope admits. ``None`` renders the
                whole tenant buffer (the inherited behaviour).

        Returns:
            The formatted context, or ``""`` when nothing is left to render.
        """
        if scope is None:
            return super().get_context(max_tokens)
        return _render_working_context(scope.filter(self._working_memory), max_tokens)

    async def get_context_async(
        self, max_tokens: int = 2000, scope: RecallScope | None = None
    ) -> str:
        """Async :meth:`get_context`, with context folding when configured.

        Args:
            max_tokens: Token budget for the returned context.
            scope: Keep only the items this scope admits before folding or
                rendering. ``None`` uses the whole tenant buffer.

        Returns:
            The folded or formatted context.
        """
        if scope is None:
            return await super().get_context_async(max_tokens)
        if self.context_folder:
            try:
                folded, _was_folded = await self.context_folder.fold_if_needed(
                    scope.filter(self._working_memory)
                )
                return str(folded)
            except Exception as e:
                logger.warning(f"Context folding failed: {e}")
        return self.get_context(max_tokens, scope=scope)


def _render_working_context(items: list[MemoryItem], max_tokens: int) -> str:
    """Render ``items`` the way :meth:`ContextMixin.get_context` does.

    Most important first, then most recent, cut at the token budget.
    """
    if not items:
        return ""
    from baselith.core.utils.tokens import estimate_tokens

    parts = ["## Current Context\n"]
    used = estimate_tokens(parts[0])
    ranked = sorted(
        items,
        key=lambda e: (e.metadata.get("importance", 0.5), e.created_at),
        reverse=True,
    )
    for entry in ranked:
        line = f"- {entry.content}\n"
        cost = estimate_tokens(line)
        if used + cost > max_tokens:
            break
        parts.append(line)
        used += cost
    return "".join(parts)
