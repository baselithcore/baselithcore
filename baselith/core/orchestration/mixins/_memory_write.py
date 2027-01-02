"""Background memory-write scheduling for the execution mixin.

Extracted from ``execution.py`` for the module size cap. Each exchange is one
``remember()`` call of type ``EPISODIC``: with a persistent provider that is an
embedding pass plus a vector upsert, without one an append to the in-process
working buffer. Running it post-response in a tracked background task removes
that latency from the caller without losing failures (logged via the done
callback).

Every write is owned: it carries the caller's scope (see
:func:`~baselith.core.orchestration.mixins._context_assembly.resolve_memory_scope`)
under the ``memory_scope`` metadata key, which recall filters on, so one
user's exchanges are never injected into another user's prompt. A request with
no known caller and no conversation id has no scope and is not written.
"""

from __future__ import annotations

import asyncio
import inspect
import time
from collections.abc import Mapping
from typing import Any

from baselith.core.observability.logging import get_logger

logger = get_logger(__name__)

# Max concurrent background memory writes (each = embed + vector upsert). Caps
# the heavy work a request burst can schedule at once; excess writes queue on
# the semaphore rather than all running in parallel.
_MEMORY_WRITE_CONCURRENCY = 32

# Max scheduled-but-unfinished writes (running + queued on the semaphore).
# The semaphore bounds concurrency, not the backlog: under a sustained burst
# faster than the vector store, every request parked one more task (holding
# its query and response text) with no ceiling. Beyond this bound new writes
# are dropped — memory is best-effort, the request path is not.
_MEMORY_WRITE_MAX_BACKLOG = 1024

# A dropped write is lost memory, so it is a WARNING — but a saturated store
# drops one per request, so at most one line per interval (per process); the
# Prometheus counter carries the exact count.
_DROP_WARNING_INTERVAL_S = 60.0
_last_drop_warning = 0.0


def _record_dropped_write(owner: Any) -> None:
    """Count a dropped write (owner, Prometheus) and warn, rate-limited."""
    global _last_drop_warning
    # Counted on the owner so an operator (or a test) can see the loss.
    owner._memory_writes_dropped = getattr(owner, "_memory_writes_dropped", 0) + 1
    try:
        # Local import: only a saturated backlog pays for the metrics module.
        from baselith.core.observability.metrics import MEMORY_WRITES_DROPPED_TOTAL

        MEMORY_WRITES_DROPPED_TOTAL.inc()
    except Exception as exc:  # metrics must never break the request path
        logger.debug("memory_write_drop_metric_failed error=%s", exc)
    now = time.monotonic()
    if now - _last_drop_warning < _DROP_WARNING_INTERVAL_S:
        return
    _last_drop_warning = now
    logger.warning(
        "memory_write_dropped_backlog_full backlog=%d dropped_total=%d "
        "(memory store slower than the request rate; further drops in the "
        "next %.0fs are counted in mas_memory_writes_dropped_total only)",
        len(owner._memory_write_tasks),
        owner._memory_writes_dropped,
        _DROP_WARNING_INTERVAL_S,
    )


def _accepts_memory_type(remember: Any) -> bool:
    """Whether ``remember`` takes ``memory_type`` (older managers do not)."""
    try:
        return "memory_type" in inspect.signature(remember).parameters
    except (TypeError, ValueError):  # builtins, C callables, mocks
        return False


def exchange_text(query: str, response_text: str) -> str:
    """The text stored for one exchange: the query, then the answer if any."""
    if not response_text:
        return f"User Query: {query}"
    return f"User Query: {query}\nAgent Response: {response_text}"


def owner_metadata(context: Mapping[str, Any] | None) -> dict[str, str] | None:
    """The metadata that gives a new memory to the request's caller.

    Returns:
        ``{"memory_scope": ...}``, or ``None`` when neither a caller nor a
        conversation is known: storing the item anyway would share it with the
        whole tenant, so the caller skips the write.
    """
    from baselith.core.memory.mixins.search import SCOPE_METADATA_KEY
    from baselith.core.orchestration.mixins._context_assembly import (
        resolve_memory_scope,
    )

    key = resolve_memory_scope(context).key
    return None if key is None else {SCOPE_METADATA_KEY: key}


def schedule_memory_write(
    owner: Any,
    query: str,
    response_text: str,
    intent: str | None,
    context: Mapping[str, Any] | None = None,
) -> None:
    """Persist the interaction to memory off the request path.

    ``owner`` is the orchestrator (execution mixin): its ``memory_manager``
    performs the write; task references and the concurrency semaphore are
    kept on the owner so lifetimes follow the orchestrator instance.

    Args:
        owner: The orchestrator.
        query: The user's request.
        response_text: The guarded answer the user received (may be empty).
        intent: The intent the request was routed to.
        context: The orchestration context. Supplies ``conversation_id``,
            which is stamped on the item and is the scope of a caller with no
            known identity. Without it an anonymous exchange is not written.
    """
    memory_manager = owner.memory_manager
    if memory_manager is None:
        return
    if getattr(owner, "_memory_writes_closed", False):
        # After aclose() nothing may start a write the drain will never see.
        logger.debug("memory_write_skipped_after_close")
        return
    # Resolved now, in the request's context: the identity contextvars are
    # what decide the owner, and the write must not depend on what is bound
    # when the background task happens to run.
    ownership = owner_metadata(context)
    if ownership is None:
        # No caller and no conversation: the only place left to put it is the
        # tenant-wide pool, which is exactly what scoping exists to prevent.
        logger.debug("memory_write_skipped_no_scope")
        return
    if not hasattr(owner, "_memory_write_tasks"):
        owner._memory_write_tasks = set()
    # Bound concurrent embed+upsert work so a request burst can't spawn an
    # unbounded number of heavy background writes at once (lazy-init: the
    # semaphore binds to the loop active on first use).
    if getattr(owner, "_memory_write_sem", None) is None:
        owner._memory_write_sem = asyncio.Semaphore(_MEMORY_WRITE_CONCURRENCY)
    sem = owner._memory_write_sem
    assert sem is not None
    if len(owner._memory_write_tasks) >= _MEMORY_WRITE_MAX_BACKLOG:
        _record_dropped_write(owner)
        return

    from baselith.core.memory.types import MemoryType

    metadata: dict[str, Any] = {
        "kind": "exchange",
        "intent": intent,
        **ownership,
    }
    conversation_id = context.get("conversation_id") if context else None
    if conversation_id:
        metadata["conversation_id"] = str(conversation_id)
    remember = memory_manager.remember
    # EPISODIC, not the SHORT_TERM default: only a non-short-term item reaches
    # the persistent provider; a short-term one stays in the in-process buffer.
    kwargs: dict[str, Any] = (
        {"memory_type": MemoryType.EPISODIC} if _accepts_memory_type(remember) else {}
    )
    content = exchange_text(query, response_text)

    async def _write() -> None:
        async with sem:
            # One item per exchange: one embedding pass and one upsert.
            await remember(content, metadata=metadata, **kwargs)

    task = asyncio.create_task(_write())
    owner._memory_write_tasks.add(task)

    def _done(finished: asyncio.Task[None]) -> None:
        owner._memory_write_tasks.discard(finished)
        if not finished.cancelled() and finished.exception() is not None:
            logger.warning(f"Failed to save memory: {finished.exception()}")

    task.add_done_callback(_done)


async def drain_memory_writes(owner: Any, timeout: float) -> None:
    """Wait for in-flight background writes, then cancel the stragglers.

    Idempotent: the first call closes the owner to new writes; later calls
    find nothing left to wait for.

    Args:
        owner: The orchestrator whose ``_memory_write_tasks`` to drain.
        timeout: Seconds to wait for pending writes before cancelling them.
    """
    owner._memory_writes_closed = True
    pending = set(getattr(owner, "_memory_write_tasks", ()))
    if not pending:
        return
    _, still_running = await asyncio.wait(pending, timeout=max(0.0, timeout))
    if not still_running:
        return
    logger.warning(
        "memory_writes_cancelled_on_shutdown pending=%d timeout_s=%.1f",
        len(still_running),
        timeout,
    )
    for task in still_running:
        task.cancel()
    # Let the cancellations land so no task outlives the pools it writes to.
    await asyncio.gather(*still_running, return_exceptions=True)


__all__ = [
    "drain_memory_writes",
    "exchange_text",
    "owner_metadata",
    "schedule_memory_write",
]
