"""
Boot-time warm-up of the sentence-transformer embedder.

Split out of ``startup_checks.py`` (which re-exports it) to respect the module
size cap.
"""

from __future__ import annotations

from baselith.core.observability.logging import get_logger

logger = get_logger(__name__)


async def warm_memory_embedder(resources: set[str]) -> None:
    """Warm the sentence-transformer embedder off the event loop.

    When a memory tier is in play, the embedder's lazy first-load is a
    multi-second synchronous model load that would otherwise stall *every*
    in-flight request the first time a recall/RAG path touches it after
    boot. Best-effort: a failure keeps the lazy path as fallback.

    The ``memory`` resource embeds only through its persistent provider: with
    ``MEMORY_PERSISTENCE_ENABLED`` off it is an in-process deque searched by
    substring, so a process that asks for nothing else is spared the model
    (and torch). ``hierarchical_memory`` embeds in-process either way.
    """
    if not {"memory", "hierarchical_memory"} & resources:
        return
    try:
        import asyncio

        from baselith.core.config.memory import get_memory_runtime_config

        if (
            "hierarchical_memory" not in resources
            and not get_memory_runtime_config().persistence_enabled
        ):
            logger.info("Embedder warmup skipped: memory persistence is off")
            return

        from baselith.core.nlp.models import get_embedder

        await asyncio.to_thread(get_embedder)
        logger.info("🧠 Embedder warmed at startup")
    except Exception as exc:
        logger.warning("Embedder warmup skipped: %s", exc)


__all__ = ["warm_memory_embedder"]
