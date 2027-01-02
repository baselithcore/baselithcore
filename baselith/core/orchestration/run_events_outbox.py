"""The events the Redis bridge has yet to send, within a limit.

A Redis that stops answering does not stop the runs: they keep publishing, and
what they publish waits here. Past :data:`OUTBOX_LIMIT` the oldest event that is
only progress is dropped. An event that ends or pauses a run is never dropped: when
nothing but those is left, the oldest one is handed back to be delivered in this
process, where its run was followed, and followers elsewhere read the outcome from
the run's checkpoint.

**A client can tell.** The next event of a run that lost some carries
``missed_events`` in its ``data``: how many were lost just before it. The run-event
log never held them, so asking for them again (``Last-Event-ID``) cannot help.
"""

from __future__ import annotations

import time
from collections import deque
from typing import Final

from baselith.core.api.events import AgentEvent
from baselith.core.observability.logging import get_logger
from baselith.core.orchestration.run_events import TERMINAL_EVENT_TYPES

logger = get_logger(__name__)

#: Events waiting for Redis; the batch being sent comes on top.
OUTBOX_LIMIT: Final = 2048

#: ``data`` key: how many events of the run were lost just before this one.
MISSED_EVENTS: Final = "missed_events"

#: Drops come one per event, so at most one warning per interval; the counter
#: has the exact number.
_WARNING_INTERVAL_SECONDS: Final = 60.0

QueuedEvent = tuple[str, AgentEvent]


class RunEventOutbox:
    """Bounded queue of ``(run_id, event)``, oldest first."""

    def __init__(self, limit: int = OUTBOX_LIMIT) -> None:
        """
        Args:
            limit: Most events that may wait.
        """
        from baselith.core.observability.metrics import (
            RUN_EVENTS_BRIDGE_DROPPED_TOTAL,
            RUN_EVENTS_BRIDGE_OUTBOX,
        )

        self._limit = limit
        self._queue: deque[QueuedEvent] = deque()
        #: Events lost per run, until its next event says so.
        self._missed: dict[str, int] = {}
        self._warned_at: float | None = None
        self._depth = RUN_EVENTS_BRIDGE_OUTBOX
        self._dropped = {
            reason: RUN_EVENTS_BRIDGE_DROPPED_TOTAL.labels(reason=reason)
            for reason in ("outbox_full", "outcome_displaced", "shutdown")
        }

    def __len__(self) -> int:
        return len(self._queue)

    def add(self, run_id: str, event: AgentEvent) -> QueuedEvent | None:
        """Queue ``event``, making room for it when the outbox is full.

        Returns:
            An outcome that had to leave, which the caller must deliver itself.
        """
        displaced = None
        if len(self._queue) >= self._limit:
            victim = self._oldest_progress()
            if victim is not None:
                self._lose(self._queue[victim][0])
                del self._queue[victim]
            elif event.type not in TERMINAL_EVENT_TYPES:
                self._lose(run_id)
                return None
            else:
                displaced = self._annotated(*self._queue.popleft())
                self._record("outcome_displaced")
        self._queue.append((run_id, event))
        self._depth.set(len(self._queue))
        return displaced

    def take(self, size: int) -> list[QueuedEvent]:
        """Remove and return up to ``size`` events, oldest first."""
        batch = [
            self._annotated(*self._queue.popleft())
            for _ in range(min(size, len(self._queue)))
        ]
        self._depth.set(len(self._queue))
        return batch

    def close(self) -> None:
        """Drop what is left, because nobody will send it any more."""
        if self._queue:
            outcomes = sum(e.type in TERMINAL_EVENT_TYPES for _, e in self._queue)
            self._dropped["shutdown"].inc(len(self._queue))
            logger.warning(
                "run_events_bridge_stopped_with_events_unsent",
                extra={"events": len(self._queue), "outcomes": outcomes},
            )
        self._queue.clear()
        self._missed.clear()
        self._depth.set(0)

    def _oldest_progress(self) -> int | None:
        return next(
            (
                n
                for n, (_, event) in enumerate(self._queue)
                if event.type not in TERMINAL_EVENT_TYPES
            ),
            None,
        )

    def _lose(self, run_id: str) -> None:
        self._missed[run_id] = self._missed.pop(run_id, 0) + 1
        # Runs that never publish again would otherwise stay here for good.
        if len(self._missed) > self._limit:
            del self._missed[next(iter(self._missed))]
        self._record("outbox_full")

    def _annotated(self, run_id: str, event: AgentEvent) -> QueuedEvent:
        missed = self._missed.pop(run_id, 0)
        if missed:
            data = {**event.data, MISSED_EVENTS: missed}
            event = event.model_copy(update={"data": data})
        return run_id, event

    def _record(self, reason: str) -> None:
        self._dropped[reason].inc()
        now = time.monotonic()
        if (
            self._warned_at is not None
            and now - self._warned_at < _WARNING_INTERVAL_SECONDS
        ):
            return
        self._warned_at = now
        logger.warning(
            "run_events_bridge_outbox_full",
            extra={"limit": self._limit, "reason": reason},
        )


__all__ = ["MISSED_EVENTS", "OUTBOX_LIMIT", "QueuedEvent", "RunEventOutbox"]
