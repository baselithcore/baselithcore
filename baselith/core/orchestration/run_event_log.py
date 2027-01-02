"""Bounded, expiring log of a run's progress events, so a feed can catch up.

Run events are fan-out only: a client that was away misses what was published
meanwhile. The Redis bridge (:mod:`baselith.core.orchestration.run_events_bridge`)
therefore also appends each event to a Redis stream, ``run:events:<run_id>``,
which :class:`RunReplay` reads for a feed that attaches or reconnects.

**No gap.** The bridge appends an event *before* it publishes it, on one
connection. A reader that subscribes first and reads the log second finds every
event in at least one of the two; :meth:`RunReplay.fresh` drops the copies. For the
same reason an event that arrives live is already in the log, so a feed that reads
the log on each arrival sends everything in order, and the last id its client holds
never stands after an event it was not sent.

**What is kept.** Progress only. The answer, the text of an error and streamed
chunks never enter the log: an event that ends or pauses a run is kept as a bare
marker (its id, its type and ``missed_events``), because a client may name it in
``Last-Event-ID``. The
outcome itself is always read from the checkpoint. A log expires
``BASELITH_RUN_EVENTS_LOG_TTL_SECONDS`` after the run's last event (24 hours by
default, ``0`` keeps no log) and holds about the last
:data:`MAX_LOGGED_EVENTS` events.

The log is an aid, never a dependency: a read that fails yields nothing and the
feed goes on live.
"""

from __future__ import annotations

import os
from typing import Any, Final, NamedTuple

from baselith.core.api.events import AgentEvent, EventType, decode_event
from baselith.core.observability.logging import get_logger
from baselith.core.orchestration.run_events import TERMINAL_EVENT_TYPES
from baselith.core.orchestration.run_events_outbox import MISSED_EVENTS

logger = get_logger(__name__)

#: Redis key prefix of the per-run logs.
RUN_EVENT_LOG_PREFIX: Final = "run:events:"

#: Seconds a log outlives its run's last event, unless configured.
DEFAULT_LOG_TTL_SECONDS: Final = 24 * 60 * 60

#: Events kept per run (trimmed approximately, so a few more may remain).
MAX_LOGGED_EVENTS: Final = 1000

_FIELD = "event"


def configured_log_ttl() -> int:
    """``BASELITH_RUN_EVENTS_LOG_TTL_SECONDS``; the default when it is unusable."""
    raw = os.environ.get("BASELITH_RUN_EVENTS_LOG_TTL_SECONDS", "").strip()
    if not raw:
        return DEFAULT_LOG_TTL_SECONDS
    try:
        seconds = int(raw)
    except ValueError:
        seconds = -1
    if seconds < 0:
        logger.warning(
            "Ignoring BASELITH_RUN_EVENTS_LOG_TTL_SECONDS: expected a whole number "
            "of seconds, 0 or more; using %d.",
            DEFAULT_LOG_TTL_SECONDS,
        )
        return DEFAULT_LOG_TTL_SECONDS
    return seconds


class LoggedEvent(NamedTuple):
    """One entry: its place in the log and the event as it was stored."""

    position: str
    event: AgentEvent


def _stored_form(event: AgentEvent) -> AgentEvent | None:
    """``event`` as the log may keep it; ``None`` for one it must not keep."""
    if event.type is EventType.RESPONSE_CHUNK:
        return None
    if event.type not in TERMINAL_EVENT_TYPES:
        return event
    kept = {"run_id": event.data.get("run_id"), **_missed(event)}
    return event.model_copy(update={"content": None, "data": kept})


def _missed(event: AgentEvent) -> dict[str, Any]:
    """The note that events were lost before ``event``, if it carries one."""
    if MISSED_EVENTS not in event.data:
        return {}
    return {MISSED_EVENTS: event.data[MISSED_EVENTS]}


class RunEventLog:
    """The per-run event logs in one Redis."""

    def __init__(self, client: Any, ttl_seconds: int) -> None:
        """
        Args:
            client: Async Redis client that decodes responses to ``str``.
            ttl_seconds: Seconds a log outlives its last event (at least 1).
        """
        self._client = client
        self._ttl = ttl_seconds

    def append(
        self, pipe: Any, run_id: str, event: AgentEvent, *, wire: str | None = None
    ) -> None:
        """Queue on ``pipe`` the commands that log ``event`` (none, or two).

        Args:
            pipe: The pipeline to queue on.
            run_id: The run the event belongs to.
            event: The event.
            wire: ``event`` already serialized, when the caller has it, so an
                event logged as it is published is not serialized twice.
        """
        stored = _stored_form(event)
        if stored is None:
            return
        key = f"{RUN_EVENT_LOG_PREFIX}{run_id}"
        pipe.xadd(
            key,
            {_FIELD: wire if wire and stored is event else stored.model_dump_json()},
            maxlen=MAX_LOGGED_EVENTS,
            approximate=True,
        )
        pipe.expire(key, self._ttl)

    async def read(self, run_id: str, after: str = "") -> list[LoggedEvent]:
        """The entries that follow position ``after``, oldest first.

        Raises:
            Exception: Whatever the client raises; the caller decides.
        """
        # Inclusive range, then skip ``after`` itself: the exclusive form needs
        # Redis 6.2.
        rows = await self._client.xrange(
            f"{RUN_EVENT_LOG_PREFIX}{run_id}", min=after or "-", max="+"
        )
        entries: list[LoggedEvent] = []
        for position, fields in rows:
            if position == after:
                continue
            try:
                event = decode_event(fields[_FIELD])
            except (KeyError, ValueError) as exc:
                logger.warning(
                    "run_event_log_malformed_entry run=%s error=%s", run_id, exc
                )
                continue
            entries.append(LoggedEvent(position, event))
        return entries


class RunReplay:
    """What one feed has not been sent yet, over the live stream and the log."""

    def __init__(
        self, log: RunEventLog | None, run_id: str, last_event_id: str | None = None
    ) -> None:
        """
        Args:
            log: The log to catch up from; ``None`` when none is kept.
            run_id: The run the feed follows.
            last_event_id: The last event its client holds. One the log does not
                know (expired, trimmed, never logged) replays the whole log: a
                client may see an event twice, never miss one silently.
        """
        self._log = log
        self._run_id = run_id
        self._cursor = last_event_id
        self._position = ""
        self._seen: set[str] = set()
        self._marker: AgentEvent | None = None

    async def missed(self) -> list[AgentEvent]:
        """The logged progress this feed has not sent, oldest first.

        Called again later it returns what the log gained since, which is how a
        feed recovers events the live channel dropped.
        """
        if self._log is None:
            return []
        try:
            entries = await self._log.read(self._run_id, self._position)
        except Exception as exc:
            logger.warning(
                "run_event_log_read_failed run=%s error=%s", self._run_id, exc
            )
            return []
        if not entries:
            return []
        self._position = entries[-1].position
        events = [entry.event for entry in entries]
        cursor, self._cursor = self._cursor, None
        held = next(
            (n for n in range(len(events), 0, -1) if events[n - 1].id == cursor), 0
        )
        self._seen.update(event.id for event in events[:held])
        for event in reversed(events):
            if event.type in TERMINAL_EVENT_TYPES:
                self._marker = event
                break
        return [
            event
            for event in events[held:]
            if event.type not in TERMINAL_EVENT_TYPES and self.fresh(event)
        ]

    def sent(self, event: AgentEvent) -> bool:
        """Whether the client already holds ``event`` (never, without a log)."""
        return event.id in self._seen

    def fresh(self, event: AgentEvent) -> bool:
        """Whether ``event`` is new to this feed; it counts as sent from now on."""
        if self._log is None:
            return True
        if self.sent(event):
            return False
        self._seen.add(event.id)
        return True

    def identified(self, outcome: AgentEvent) -> AgentEvent:
        """``outcome``, rebuilt from the checkpoint, under its original id.

        The id lets a client that reconnects after a pause name the exact place
        it left. An outcome the log has no marker for keeps the id it has. The
        marker's ``missed_events`` comes along.
        """
        marker = self._marker
        if marker is None or marker.type is not outcome.type:
            return outcome
        data = {**outcome.data, **_missed(marker)}
        return outcome.model_copy(update={"id": marker.id, "data": data})


__all__ = [
    "DEFAULT_LOG_TTL_SECONDS",
    "MAX_LOGGED_EVENTS",
    "RUN_EVENT_LOG_PREFIX",
    "LoggedEvent",
    "RunEventLog",
    "RunReplay",
    "configured_log_ttl",
]
