"""Learning from a message after its answer was sent.

Reading a message costs a model call, so it never happens in front of the user:
:func:`schedule_learning` starts a task and returns. The task keeps the request's
context (tenant, user, cost attribution). Messages of one user are read in the
order they were sent, so "I live in Rome" followed by "I moved to Milan" ends in
Milan.

Best effort by design: a failure is logged without the text of the message, and
the new messages are not read past :data:`MAX_PENDING_PER_OWNER` waiting for one
user or :data:`MAX_BACKLOG` waiting in all.
"""

from __future__ import annotations

import asyncio
import time
from weakref import WeakValueDictionary

from baselith.core.config.memory import get_user_memory_config
from baselith.core.observability.logging import get_logger

logger = get_logger(__name__)

__all__ = [
    "MAX_BACKLOG",
    "MAX_PENDING_PER_OWNER",
    "drain_learning",
    "schedule_learning",
]

#: Messages read at the same time by one process.
_CONCURRENCY = 4
#: Messages waiting or being read, past which new ones are skipped.
MAX_BACKLOG = 256
#: Messages of one user waiting or being read, past which that user's new ones
#: are skipped. One user's messages are read one at a time, so a burst from one
#: user would otherwise sit in the whole backlog and nobody else would be read.
MAX_PENDING_PER_OWNER = 4

_tasks: set[asyncio.Task[None]] = set()
_order: WeakValueDictionary[tuple[str, str], asyncio.Lock] = WeakValueDictionary()
#: Per (tenant, user): messages waiting or being read. Only users who have some.
_pending: dict[tuple[str, str], int] = {}
_slots: tuple[asyncio.AbstractEventLoop, asyncio.Semaphore] | None = None


def _semaphore() -> asyncio.Semaphore:
    """The process's slots; rebuilt when the event loop changes (jobs, tests)."""
    global _slots, _pending
    loop = asyncio.get_running_loop()
    if _slots is None or _slots[0] is not loop:
        _slots = (loop, asyncio.Semaphore(_CONCURRENCY))
        _order.clear()
        # A new map, not a cleared one: a task of the loop that went away still
        # holds the old map, and what it gives back must not be taken from here.
        _pending = {}
    return _slots[1]


def _done(pending: dict[tuple[str, str], int], key: tuple[str, str]) -> None:
    """One of ``key``'s messages is no longer waiting; forget a user with none."""
    left = pending.get(key, 0) - 1
    if left > 0:
        pending[key] = left
    else:
        pending.pop(key, None)


def schedule_learning(
    message: str, conversation_id: str | None = None, *, said_at: float | None = None
) -> None:
    """Read ``message`` for lasting facts about its author, in the background.

    Does nothing unless the feature is on for the deployment and the caller is a
    person. Whether the tenant and the user agreed is checked by the task, before
    any model is called.

    Args:
        message: What the user wrote.
        conversation_id: The conversation it belongs to.
        said_at: When it was sent (epoch seconds); now when omitted.
    """
    if not get_user_memory_config().enabled:
        return
    from baselith.core.context import get_current_tenant_id
    from baselith.core.services.user_memory.extraction import worth_reading
    from baselith.core.services.user_memory.owner import current_owner

    owner = current_owner()
    if owner is None or not worth_reading(message):
        return
    slots = _semaphore()
    key = (get_current_tenant_id(), owner)
    pending = _pending
    waiting = pending.get(key, 0)
    # The user's own limit first: their burst must not be what fills the backlog.
    if waiting >= MAX_PENDING_PER_OWNER:
        logger.warning(
            "user_memory_backlog_full", extra={"reason": "owner", "backlog": waiting}
        )
        return
    if len(_tasks) >= MAX_BACKLOG:
        logger.warning(
            "user_memory_backlog_full",
            extra={"reason": "process", "backlog": len(_tasks)},
        )
        return
    lock = _order.setdefault(key, asyncio.Lock())
    sent = time.time() if said_at is None else said_at

    async def _learn() -> None:
        from baselith.core.services.user_memory.service import get_user_memory_service

        async with lock, slots:
            try:
                await get_user_memory_service().learn(
                    owner, message, conversation_id=conversation_id, said_at=sent
                )
            except Exception as exc:
                # The class only: a validation error quotes the model's answer.
                logger.warning(
                    "user_memory_learning_failed", extra={"error": type(exc).__name__}
                )

    task = asyncio.create_task(_learn(), name="user-memory-learning")
    pending[key] = waiting + 1
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    # A callback, not a ``finally`` in the task: a task cancelled before its
    # first step never runs its body, and its message would be counted for good.
    task.add_done_callback(lambda _: _done(pending, key))


async def drain_learning(timeout: float) -> None:
    """Wait for the messages being read, then cancel what is still running.

    Called before the pools close, and by a queued run before its loop ends.
    """
    pending = {t for t in _tasks if t.get_loop() is asyncio.get_running_loop()}
    if not pending:
        return
    _, running = await asyncio.wait(pending, timeout=max(0.0, timeout))
    if running:
        logger.warning("user_memory_learning_cancelled", extra={"count": len(running)})
    for task in running:
        task.cancel()
    await asyncio.gather(*running, return_exceptions=True)
