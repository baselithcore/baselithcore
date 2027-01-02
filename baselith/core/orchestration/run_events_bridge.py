"""Redis bridge for cross-replica run-event delivery.

The local :class:`~baselith.core.orchestration.run_events.RunEventStream` fans out per
process only: behind the default 2+-replica HPA, an SSE client on
``GET /runs/{id}/events`` sees events only when its connection lands on the
replica executing the run. This bridge closes that gap:

* **Publish**: installed as the stream's broadcaster, every
  ``publish_run_event`` is serialized and published to the Redis channel
  ``events:run:<run_id>`` by one background task, in the order they were
  published. What waits for a slow Redis is bounded
  (:mod:`baselith.core.orchestration.run_events_outbox`).
* **Log**: with ``log_ttl_seconds`` set, each event is appended to the run's
  expiring log just before it is published, so a feed that was away can catch up
  (:mod:`baselith.core.orchestration.run_event_log`).
* **Listen**: one pattern subscription per process re-injects every received
  event into the local stream — including on the publishing replica itself
  (one Redis round trip of latency buys symmetry with no dedup machinery). An
  event of a type this release does not know is passed on as it came.

Failure policy is fail-open at both ends: a broken publish falls back to
local fan-out (see ``run_events.publish_run_event``); a dropped listener
connection is retried with backoff. Opt-in via
``BASELITH_RUN_EVENTS_BRIDGE=redis`` (wired in the app lifespan).

The same connection carries what one process asks of another about a run: cancel
it, hand it a message, obey a stop
(:mod:`baselith.core.orchestration.run_control_channel`).

The bridge runs in every API process and, for as long as it lasts, in the process
of a queued agent job (:func:`start_configured_bridge`).
"""

from __future__ import annotations

import asyncio
import contextlib
import os
from typing import Any

from baselith.core.api.events import AgentEvent, decode_event
from baselith.core.observability.logging import get_logger
from baselith.core.orchestration.run_control_channel import (
    CONTROL_PATTERNS,
    RUN_CONTROL_CHANNEL_PREFIX,
    RunControlChannel,
)
from baselith.core.orchestration.run_event_log import RunEventLog
from baselith.core.orchestration.run_events_outbox import QueuedEvent, RunEventOutbox
from baselith.core.realtime.subscriptions import close_pubsub, iter_messages

logger = get_logger(__name__)

RUN_EVENTS_CHANNEL_PREFIX = "events:run:"

_PATTERNS = (f"{RUN_EVENTS_CHANNEL_PREFIX}*", *CONTROL_PATTERNS)

#: Longest a start waits for the subscription and the first read of the stops.
READY_TIMEOUT_SECONDS = 2.0

_active_bridge: RedisRunEventsBridge | None = None


def get_active_bridge() -> RedisRunEventsBridge | None:
    """The bridge running in this process, or ``None`` when it is off."""
    return _active_bridge


def get_run_event_log() -> RunEventLog | None:
    """The run-event log of this process's bridge, ``None`` when none is kept."""
    return _active_bridge.log if _active_bridge is not None else None


#: Backoff between listener reconnect attempts.
_RECONNECT_DELAY_SECONDS = 2.0

#: Events sent to Redis in one round trip.
_PUBLISH_BATCH = 64


class RedisRunEventsBridge(RunControlChannel):
    """Cross-replica run-event fan-out over Redis pub/sub."""

    def __init__(
        self,
        publisher: Any | None = None,
        subscriber: Any | None = None,
        redis_url: str | None = None,
        log_ttl_seconds: int = 0,
    ) -> None:
        """
        Args:
            publisher: Async Redis client used to publish (tests/DI).
            subscriber: Async Redis client used to listen (tests/DI). The
                subscriber holds its connection for the listener's lifetime,
                so it must be distinct from short-lived pooled clients.
            redis_url: Connection URL used to build missing clients lazily;
                defaults to the configured cache Redis.
            log_ttl_seconds: Seconds each run's event log outlives its last
                event; ``0`` keeps no log.
        """
        from baselith.core.observability.metrics import (
            RUN_EVENTS_BRIDGE_CONNECTED,
            RUN_EVENTS_BRIDGE_DROPPED_TOTAL,
        )

        super().__init__(publisher)
        self._subscriber = subscriber
        self._redis_url = redis_url
        self._listener_task: asyncio.Task[None] | None = None
        self._log_ttl_seconds = log_ttl_seconds
        self.log: RunEventLog | None = None
        # One task empties the outbox: a task per event let two events of a run
        # overtake each other on different connections.
        self._outbox = RunEventOutbox()
        self._sender: asyncio.Task[None] | None = None
        self._watcher: asyncio.Task[None] | None = None
        self._ready = asyncio.Event()
        self._publishing = RUN_EVENTS_BRIDGE_CONNECTED.labels(direction="publish")
        self._listening = RUN_EVENTS_BRIDGE_CONNECTED.labels(direction="listen")
        self._malformed = RUN_EVENTS_BRIDGE_DROPPED_TOTAL.labels(reason="malformed")

    def _build_client(self) -> Any:
        from baselith.core.cache.redis_cache import create_redis_client
        from baselith.core.config import get_redis_cache_config

        url = self._redis_url or get_redis_cache_config().url
        return create_redis_client(url, decode_responses=True)

    async def start(self) -> None:
        """Install the broadcaster and start the listener task."""
        from baselith.core.orchestration.run_control import get_run_control
        from baselith.core.orchestration.run_events import set_run_event_broadcaster
        from baselith.core.orchestration.run_stops import StopFlags

        if self._publisher is None:
            self._publisher = self._build_client()
        if self._subscriber is None:
            self._subscriber = self._build_client()
        if self._log_ttl_seconds > 0:
            self.log = RunEventLog(self._publisher, self._log_ttl_seconds)
        self.stops = get_run_control().stops = StopFlags(self._publisher)
        loop = asyncio.get_running_loop()
        self._listener_task = loop.create_task(
            self._listen(), name="run-events-bridge-listener"
        )
        self._watcher = loop.create_task(
            self._watch_stops(), name="run-events-bridge-stops"
        )
        set_run_event_broadcaster(self.broadcast)
        global _active_bridge
        _active_bridge = self
        logger.info("run_events_bridge_started")

    async def wait_ready(self, timeout: float = READY_TIMEOUT_SECONDS) -> bool:
        """Wait until cancels are heard and the stops were read; False if not yet."""
        try:
            await asyncio.wait_for(self._ready.wait(), timeout)
        except TimeoutError:
            logger.warning("run_events_bridge_not_ready", extra={"timeout_s": timeout})
            return False
        return True

    async def stop(self, *, drain_timeout: float = 0.0) -> None:
        """Uninstall the broadcaster and tear the listener down (idempotent).

        Args:
            drain_timeout: Longest to wait for the events still queued. A process
                that ends right after its run would lose the run's outcome.
        """
        from baselith.core.orchestration.run_control import get_run_control
        from baselith.core.orchestration.run_events import set_run_event_broadcaster

        if drain_timeout > 0 and self._sender is not None and not self._sender.done():
            await asyncio.wait({self._sender}, timeout=drain_timeout)
        set_run_event_broadcaster(None)
        global _active_bridge
        if _active_bridge is self:
            _active_bridge = None
        control = get_run_control()
        if self.stops is not None and control.stops is self.stops:
            control.stops = None
        tasks = (self._listener_task, self._watcher)
        self._listener_task = self._watcher = None
        for task in tasks:
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
        sender, self._sender = self._sender, None
        if sender is not None:
            sender.cancel()
        self._outbox.close()
        logger.info("run_events_bridge_stopped")

    # -- publish side ------------------------------------------------------

    def broadcast(self, run_id: str, event: AgentEvent) -> None:
        """Broadcaster hook: queue the event for the background sender.

        Synchronous by contract (``publish_run_event`` is sync); raises when
        no loop is running, which the caller treats as a fallback to local
        fan-out.
        """
        loop = asyncio.get_running_loop()
        displaced = self._outbox.add(run_id, event)
        if displaced is not None:
            self._deliver_here(*displaced)
        if self._sender is None or self._sender.done():
            self._sender = loop.create_task(
                self._send_outbox(), name="run-events-bridge-sender"
            )

    async def _send_outbox(self) -> None:
        """Send everything queued, oldest first, in batches."""
        while batch := self._outbox.take(_PUBLISH_BATCH):
            try:
                refused = await self._send(batch)
            except asyncio.CancelledError:
                # Stopped mid-send: whether Redis took these is unknown.
                logger.warning(
                    "run_events_bridge_stopped_while_sending",
                    extra={"events": len(batch)},
                )
                raise
            for run_id, event, error in refused:
                # The event was not delivered locally either (broadcast owns
                # delivery) — re-inject locally so this replica's subscribers
                # still see it.
                logger.warning(
                    "run_events_bridge_publish_failed_local_reinject",
                    extra={"run_id": run_id, "error": str(error)},
                )
                self._deliver_here(run_id, event)

    @staticmethod
    def _deliver_here(run_id: str, event: AgentEvent) -> None:
        """Give an event Redis will not carry to this process's followers."""
        from baselith.core.orchestration.run_events import get_run_event_stream

        get_run_event_stream().publish(run_id, event)

    async def _send(
        self, batch: list[QueuedEvent]
    ) -> list[tuple[str, AgentEvent, Exception]]:
        """Log and publish ``batch`` in one round trip; returns what was refused.

        Not a transaction on purpose: a Redis that refuses the log write (out of
        memory, no permission on the key) must still deliver the event.
        """
        publisher = self._publisher
        if publisher is None:  # stopped between schedule and execution
            return []
        published_at: list[int] = []
        try:
            async with publisher.pipeline(transaction=False) as pipe:
                for run_id, event in batch:
                    wire = event.model_dump_json()
                    if self.log is not None:
                        self.log.append(pipe, run_id, event, wire=wire)
                    published_at.append(len(pipe))
                    pipe.publish(f"{RUN_EVENTS_CHANNEL_PREFIX}{run_id}", wire)
                results = await pipe.execute(raise_on_error=False)
        except Exception as exc:  # silent-ok: the caller logs each failure
            self._publishing.set(0)
            return [(run_id, event, exc) for run_id, event in batch]
        self._publishing.set(1)
        publishes = set(published_at)
        refused = next(
            (
                result
                for n, result in enumerate(results)
                if n not in publishes and isinstance(result, Exception)
            ),
            None,
        )
        if refused is not None:
            logger.warning("run_event_log_write_failed", extra={"error": str(refused)})
        return [
            (run_id, event, results[n])
            for n, (run_id, event) in zip(published_at, batch, strict=True)
            if isinstance(results[n], Exception)
        ]

    # -- listen side -------------------------------------------------------

    async def _watch_stops(self) -> None:
        """Read the stops every few seconds, for the announcement that was lost."""
        from baselith.core.orchestration.run_stops import REFRESH_SECONDS

        while True:
            await asyncio.sleep(REFRESH_SECONDS)
            await self._sync_stops()

    async def _sync_stops(self) -> bool:
        """Read the stops; it also tells, on an idle bridge, if Redis answers."""
        read = await super()._sync_stops()
        self._publishing.set(read)
        return read

    async def _subscribed(self) -> None:
        """The subscription is up: read what was said while nobody listened."""
        if await self._sync_stops():
            self._ready.set()

    async def _listen(self) -> None:
        """Re-inject every bridged event into the local stream, forever.

        Reconnects with backoff on connection loss; cancelled on stop.
        """
        from baselith.core.orchestration.run_events import get_run_event_stream

        while True:
            subscriber = self._subscriber
            if subscriber is None:  # stopped
                return
            pubsub: Any = None
            try:
                pubsub = subscriber.pubsub()
                await pubsub.psubscribe(*_PATTERNS)
                # iter_messages, not pubsub.listen(): the latter inherits the
                # pool's socket_timeout and dies on the first idle gap — see
                # baselith.core.realtime.subscriptions.
                async for message in iter_messages(
                    pubsub, ignore_subscribe_messages=False
                ):
                    if message.get("type") == "psubscribe":
                        # One confirmation per pattern; ``data`` counts them.
                        if message.get("data") == len(_PATTERNS):
                            self._listening.set(1)
                            self._in_background(self._subscribed(), "run-stops-read")
                        continue
                    if message.get("type") != "pmessage":
                        continue
                    channel = str(message.get("channel", ""))
                    if not channel.startswith(RUN_EVENTS_CHANNEL_PREFIX):
                        self._handle_control(channel, message.get("data"))
                        continue
                    run_id = channel.removeprefix(RUN_EVENTS_CHANNEL_PREFIX)
                    if not run_id:
                        continue
                    stream = get_run_event_stream()
                    # Every replica hears every run. Only the ones a client is
                    # following here are worth parsing; the rest would be
                    # validated and then dropped for want of a subscriber.
                    if not stream.has_subscribers(run_id):
                        continue
                    try:
                        event = decode_event(message["data"])
                    except Exception as exc:
                        self._malformed.inc()
                        logger.warning(
                            "run_events_bridge_malformed_event",
                            extra={"channel": channel, "error": str(exc)},
                        )
                        continue
                    stream.publish(run_id, event)
            except asyncio.CancelledError:
                await close_pubsub(pubsub)
                raise
            except Exception as exc:
                self._listening.set(0)
                logger.warning(
                    "run_events_bridge_listener_reconnect",
                    extra={"error": str(exc)},
                )
                # Each attempt closes its own subscription: this loop runs for
                # the life of the process, so one connection abandoned per
                # reconnect drains the bounded pool until every Redis caller in
                # the worker fails — see baselith.core.realtime.subscriptions.
                await close_pubsub(pubsub)
                await asyncio.sleep(_RECONNECT_DELAY_SECONDS)


async def start_configured_bridge() -> RedisRunEventsBridge | None:
    """Start this process's bridge, or ``None`` when the deployment has it off.

    Returns once cancels are heard here and the stops in force are known, or
    after :data:`READY_TIMEOUT_SECONDS`: a Redis that is down does not keep a
    process from starting.
    """
    if os.environ.get("BASELITH_RUN_EVENTS_BRIDGE", "").strip().lower() != "redis":
        return None
    from baselith.core.config.orchestration import get_orchestration_config
    from baselith.core.orchestration.run_event_log import configured_log_ttl

    # The feeds read a run's checkpoint first: without a store nobody could read
    # the log.
    checkpointed = get_orchestration_config().checkpoint_enabled
    bridge = RedisRunEventsBridge(
        log_ttl_seconds=configured_log_ttl() if checkpointed else 0
    )
    await bridge.start()
    await bridge.wait_ready()
    return bridge


__all__ = [
    "RUN_CONTROL_CHANNEL_PREFIX",
    "RUN_EVENTS_CHANNEL_PREFIX",
    "RedisRunEventsBridge",
    "get_active_bridge",
    "get_run_event_log",
    "start_configured_bridge",
]
