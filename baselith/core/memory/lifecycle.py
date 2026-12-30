"""Tier lifecycle policies for hierarchical memory.

Pure policy helpers used by
:class:`~baselith.core.memory.hierarchy.HierarchicalMemory` during consolidation and
compression. This is where the declarative :class:`TierConfig` knobs become
behavior:

* ``auto_promote_threshold`` — items leaving STM are **promoted** to MTM only
  when their importance clears the threshold; the rest are evicted (the
  rolling working-set window still moves, but trivia no longer pollutes
  mid-term storage).
* write-side **dedup** — an item whose normalized content already exists in
  the target tier is dropped at promotion time instead of accumulating and
  being re-deduplicated on every recall.
* ``ttl_seconds`` — expired items are swept from a tier during maintenance
  (and via :meth:`HierarchicalMemory.purge_expired`). Kill-switch:
  ``BASELITH_MEMORY_TTL_ENFORCE=false`` restores the legacy
  capacity-only eviction.

Kept out of ``hierarchy.py`` to respect the module size cap and keep the
policies unit-testable without a memory instance.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from baselith.core.observability.logging import get_logger

from .hierarchy_search import _normalize_content

if TYPE_CHECKING:
    from .types import MemoryItem

logger = get_logger(__name__)

_TRUTHY = ("1", "true", "yes", "on")


def ttl_enforcement_enabled() -> bool:
    """Whether ``TierConfig.ttl_seconds`` is enforced (default: yes)."""
    from baselith.core.utils.env_flags import env_bool

    # An empty value used to switch enforcement off despite the default.
    return env_bool("BASELITH_MEMORY_TTL_ENFORCE", True)


def select_promotable(
    candidates: list[tuple[MemoryItem, list[float]]],
    threshold: float,
) -> tuple[list[tuple[MemoryItem, list[float]]], int]:
    """Split items leaving a tier into (promote, evicted_count).

    An item is promoted when its ``importance`` metadata (default 0.5)
    clears *threshold*; anything below is evicted. With the default
    importance and the default threshold (both 0.5) every item still
    promotes, so callers that never set importance see no behavior change.
    """
    promote: list[tuple[MemoryItem, list[float]]] = []
    evicted = 0
    for item, embedding in candidates:
        importance = float(item.metadata.get("importance", 0.5))
        if importance >= threshold:
            promote.append((item, embedding))
        else:
            evicted += 1
    return promote, evicted


def drop_duplicates(
    candidates: list[tuple[MemoryItem, list[float]]],
    existing: list[MemoryItem],
) -> tuple[list[tuple[MemoryItem, list[float]]], int]:
    """Filter out candidates already present in the target tier.

    Presence is judged by whitespace/case-normalized content (the same key
    hybrid recall uses for read-side dedup). Duplicates within the candidate
    batch itself are also collapsed, keeping the first occurrence.
    """
    seen = {_normalize_content(item.content) for item in existing}
    unique: list[tuple[MemoryItem, list[float]]] = []
    dropped = 0
    for item, embedding in candidates:
        key = _normalize_content(item.content)
        if key in seen:
            dropped += 1
            continue
        seen.add(key)
        unique.append((item, embedding))
    return unique, dropped


def is_expired(
    item: MemoryItem, ttl_seconds: int | None, now: datetime | None = None
) -> bool:
    """True when *item* has outlived *ttl_seconds* (False when no TTL)."""
    if ttl_seconds is None:
        return False
    now = now or datetime.now(UTC)
    return (now - item.created_at).total_seconds() > ttl_seconds


def partition_expired(
    items: list[MemoryItem],
    embeddings: list[list[float]] | None,
    ttl_seconds: int | None,
    now: datetime | None = None,
) -> tuple[list[MemoryItem], list[list[float]], int]:
    """Return (alive_items, alive_embeddings, expired_count) for a tier.

    ``embeddings`` may be None for tiers without an embedding cache; an
    empty list is returned in that case so callers can unpack uniformly.
    """
    if ttl_seconds is None or not items:
        return items, embeddings if embeddings is not None else [], 0

    now = now or datetime.now(UTC)
    alive_items: list[MemoryItem] = []
    alive_embeddings: list[list[float]] = []
    expired = 0
    paired = embeddings if embeddings is not None else [[] for _ in items]
    for item, embedding in zip(items, paired, strict=True):
        if is_expired(item, ttl_seconds, now):
            expired += 1
            continue
        alive_items.append(item)
        alive_embeddings.append(embedding)
    return alive_items, alive_embeddings, expired


def decay_prune_enabled() -> bool:
    """Whether relevance-decay pruning runs during maintenance (default: no).

    Opt-in (``BASELITH_MEMORY_DECAY_PRUNE=true``): dropping memories by decay
    score is a behavior change an operator should choose explicitly;
    :meth:`HierarchicalMemory.prune_low_relevance` stays callable directly
    either way.
    """
    from baselith.core.utils.env_flags import env_bool

    return env_bool("BASELITH_MEMORY_DECAY_PRUNE", False)


def prune_low_relevance(memory: object, calculator: object = None) -> dict[str, int]:
    """Drop MTM/LTM items whose decayed relevance classifies as ``prune``.

    Wires :class:`~baselith.core.memory.compression.RelevanceCalculator` (exponential
    age decay × importance, access boosts) into the hierarchy: items older
    than ``max_age_days`` or scoring below ``pruning_threshold`` are removed.
    STM is never pruned (it is the live working set). Returns per-tier
    eviction counts.
    """
    from collections import deque

    from .compression import RelevanceCalculator

    calc = calculator or RelevanceCalculator()
    counts = {"mtm": 0, "ltm": 0}

    mtm = memory._mtm  # type: ignore[attr-defined]
    if mtm:
        _, _, prune = calc.classify_memories(mtm)  # type: ignore[attr-defined]
        doomed = {str(r.item.id) for r in prune}
        if doomed:
            kept = [
                (item, emb)
                for item, emb in zip(mtm, memory._mtm_embeddings, strict=True)  # type: ignore[attr-defined]
                if str(item.id) not in doomed
            ]
            counts["mtm"] = len(mtm) - len(kept)
            memory._mtm = [item for item, _ in kept]  # type: ignore[attr-defined]
            memory._mtm_embeddings = [emb for _, emb in kept]  # type: ignore[attr-defined]

    ltm = memory._ltm  # type: ignore[attr-defined]
    if ltm:
        _, _, prune = calc.classify_memories(list(ltm))  # type: ignore[attr-defined]
        doomed = {str(r.item.id) for r in prune}
        if doomed:
            alive = [item for item in ltm if str(item.id) not in doomed]
            counts["ltm"] = len(ltm) - len(alive)
            memory._ltm = deque(alive, maxlen=ltm.maxlen)  # type: ignore[attr-defined]

    total = counts["mtm"] + counts["ltm"]
    if total:
        logger.info(f"Relevance-decay prune evicted {total} items: {counts}")
    return counts


async def summarize_items(llm_service: Any, items: list[MemoryItem]) -> str | None:
    """Summarize memory items via the LLM, with a concatenation fallback."""
    if not items:
        return None

    contents = [item.content for item in items]

    if llm_service is not None:
        try:
            prompt = (
                "Summarize the following memory fragments into a concise summary:\n\n"
                + "\n".join(f"- {c}" for c in contents)
                + "\n\nProvide a brief, information-dense summary that preserves "
                "key facts."
            )
            summary: str = await llm_service.generate_response(prompt)
            return summary
        except Exception as e:
            logger.warning(f"LLM summarization failed: {e}")

    combined = " | ".join(contents)
    if len(combined) > 500:
        combined = combined[:497] + "..."
    return f"[Summary of {len(items)} items]: {combined}"


__all__ = [
    "decay_prune_enabled",
    "drop_duplicates",
    "is_expired",
    "partition_expired",
    "prune_low_relevance",
    "select_promotable",
    "summarize_items",
    "ttl_enforcement_enabled",
]
