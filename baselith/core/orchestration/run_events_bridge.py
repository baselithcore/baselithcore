"""Redis bridge for cross-replica run-event delivery.

The local :class:`~baselith.core.orchestration.run_events.RunEventStream` fans out per
process only: behind the default 2+-replica HPA, an SSE client on
``GET /runs/{id}/events`` sees events only when its connection lands on the
replica executing the run. This bridge closes that gap:

* **Publish**: installed as the stream's broadcaster, every
  ``publish_run_event`` is serialized and published to the Redis channel
  ``events:run:<run_id>`` by one background task, in the order they were
  published.
* **Log**: with ``log_ttl_seconds`` set, each event is appended to the run's
  expiring log just before it is published, so a feed that was away can catch up
  (:mod:`baselith.core.orchestration.run_event_log`).
* **Listen**: one pattern subscription per process re-injects every received
  event into the local stream — including on the publishing replica itself
  (one Redis round trip of latency buys symmetry with no dedup machinery).

Failure policy is fail-open at both ends: a broken publish falls back to
local fan-out (see ``run_events.publish_run_event``); a dropped listener
connection is retried with backoff. Opt-in via
``BASELITH_RUN_EVENTS_BRIDGE=redis`` (wired in the app lifespan).

The same connection carries the control messages: ``control:run:<run_id>`` with
``{"op": "cancel", "reason": ...}`` asks whichever replica executes the run to
cancel it (see :mod:`baselith.core.orchestration.run_control`). Every replica
hears it; only the one that has the run registered acts, and it acts on no
other run. ``{"op": "message", "id": ..., "text": ...}`` hands that replica a
message from the run's user (:mod:`baselith.core.orchestration.run_messages`).
The control channel trusts Redis exactly as the event channel does: anything that
can publish to this Redis can cancel a run or speak to it as its user.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections import deque
from typing import Any

from baselith.core.api.events import AgentEvent
from baselith.core.observability.logging import get_logger
from baselith.core.orchestration.run_event_log import RunEventLog
from baselith.core.realtime.subscriptions import close_pubsub, iter_messages

logger = get_logger(__name__)

RUN_EVENTS_CHANNEL_PREFIX = "events:run:"

#: Channel prefix of the cross-replica run-control messages.
RUN_CONTROL_CHANNEL_PREFIX = "control:run:"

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


class RedisRunEventsBridge:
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
        self._publisher = publisher
        self._subscriber = subscriber
        self._redis_url = redis_url
        self._listener_task: asyncio.Task[None] | None = None
        self._log_ttl_seconds = log_ttl_seconds
        self.log: RunEventLog | None = None
        # One task empties the outbox: a task per event let two events of a run
        # overtake each other on different connections.
        self._outbox: deque[tuple[str, AgentEvent]] = deque()
        self._sender: asyncio.Task[None] | None = None
        self._receiving: set[asyncio.Task[None]] = set()

    def _build_client(self) -> Any:
        from baselith.core.cache.redis_cache import create_redis_client
        from baselith.core.config import get_redis_cache_config

        url = self._redis_url or get_redis_cache_config().url
        return create_redis_client(url, decode_responses=True)

    async def start(self) -> None:
        """Install the broadcaster and start the listener task."""
        from baselith.core.orchestration.run_events import set_run_event_broadcaster

        if self._publisher is None:
            self._publisher = self._build_client()
        if self._subscriber is None:
            self._subscriber = self._build_client()
        if self._log_ttl_seconds > 0:
            self.log = RunEventLog(self._publisher, self._log_ttl_seconds)
        self._listener_task = asyncio.get_running_loop().create_task(
            self._listen(), name="run-events-bridge-listener"
        )
        set_run_event_broadcaster(self.broadcast)
        global _active_bridge
        _active_bridge = self
        logger.info("run_events_bridge_started")

    async def stop(self) -> None:
        """Uninstall the broadcaster and tear the listener down (idempotent)."""
        from baselith.core.orchestration.run_events import set_run_event_broadcaster

        set_run_event_broadcaster(None)
        global _active_bridge
        if _active_bridge is self:
            _active_bridge = None
        task, self._listener_task = self._listener_task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        sender, self._sender = self._sender, None
        if sender is not None:
            sender.cancel()
        self._outbox.clear()
        logger.info("run_events_bridge_stopped")

    # -- publish side ------------------------------------------------------

    def broadcast(self, run_id: str, event: AgentEvent) -> None:
        """Broadcaster hook: queue the event for the background sender.

        Synchronous by contract (``publish_run_event`` is sync); raises when
        no loop is running, which the caller treats as a fallback to local
        fan-out.
        """
        loop = asyncio.get_running_loop()
        self._outbox.append((run_id, event))
        if self._sender is None or self._sender.done():
            self._sender = loop.create_task(
                self._send_outbox(), name="run-events-bridge-sender"
            )

    async def _send_outbox(self) -> None:
        """Send everything queued, oldest first, in batches."""
        while self._outbox:
            size = min(len(self._outbox), _PUBLISH_BATCH)
            batch = [self._outbox.popleft() for _ in range(size)]
            for run_id, event, error in await self._send(batch):
                # The event was not delivered locally either (broadcast owns
                # delivery) — re-inject locally so this replica's subscribers
                # still see it.
                logger.warning(
                    "run_events_bridge_publish_failed_local_reinject",
                    extra={"run_id": run_id, "error": str(error)},
                )
                from baselith.core.orchestration.run_events import get_run_event_stream

                get_run_event_stream().publish(run_id, event)

    async def _send(
        self, batch: list[tuple[str, AgentEvent]]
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
            return [(run_id, event, exc) for run_id, event in batch]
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

    async def publish_cancel(self, run_id: str, reason: str | None = None) -> bool:
        """Ask the replica executing ``run_id`` to cancel it.

        Returns False when the message certainly reached nobody (no publisher,
        Redis refused it, or no subscriber is listening, this replica's own
        listener included). True means it was published — not that a replica
        acted: the caller watches the run's event stream for the outcome.
        """
        return await self._publish_control(run_id, {"op": "cancel", "reason": reason})

    async def publish_message(self, run_id: str, message_id: str, text: str) -> bool:
        """Hand the replica executing ``run_id`` a message from its user.

        Returns what :meth:`publish_cancel` does; the sender finds the message on
        the run's checkpoint once the replica has stored it.
        """
        return await self._publish_control(
            run_id, {"op": "message", "id": message_id, "text": text}
        )

    async def _publish_control(self, run_id: str, message: dict[str, Any]) -> bool:
        """Publish one control message; False when it certainly reached nobody."""
        publisher = self._publisher
        if publisher is None:
            return False
        try:
            receivers = await publisher.publish(
                f"{RUN_CONTROL_CHANNEL_PREFIX}{run_id}", json.dumps(message)
            )
        except Exception as exc:
            logger.warning(
                "run_control_publish_failed",
                extra={"run_id": run_id, "error": str(exc)},
            )
            return False
        return not (isinstance(receivers, int) and receivers == 0)

    def _handle_control(self, run_id: str, data: Any) -> None:
        """Apply one control message to the run registered in this process."""
        from baselith.core.orchestration.run_control import get_run_control
        from baselith.core.orchestration.run_messages import receive_message

        try:
            message = json.loads(data)
        except (TypeError, ValueError):
            logger.warning("run_control_malformed_message", extra={"run_id": run_id})
            return
        if not isinstance(message, dict):
            return
        control = get_run_control()
        if message.get("op") == "cancel":
            reason = message.get("reason")
            control.request_cancel(run_id, reason if isinstance(reason, str) else None)
        elif message.get("op") == "message" and control.is_local(run_id):
            # On its own task: a slow store must not hold the listener up.
            task = asyncio.get_running_loop().create_task(
                receive_message(run_id, message), name="run-message-receive"
            )
            self._receiving.add(task)
            task.add_done_callback(self._receiving.discard)

    # -- listen side -------------------------------------------------------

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
                await pubsub.psubscribe(
                    f"{RUN_EVENTS_CHANNEL_PREFIX}*", f"{RUN_CONTROL_CHANNEL_PREFIX}*"
                )
                # iter_messages, not pubsub.listen(): the latter inherits the
                # pool's socket_timeout and dies on the first idle gap — see
                # baselith.core.realtime.subscriptions.
                async for message in iter_messages(
                    pubsub, ignore_subscribe_messages=False
                ):
                    if message.get("type") != "pmessage":
                        continue
                    channel = str(message.get("channel", ""))
                    if channel.startswith(RUN_CONTROL_CHANNEL_PREFIX):
                        self._handle_control(
                            channel.removeprefix(RUN_CONTROL_CHANNEL_PREFIX),
                            message.get("data"),
                        )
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
                        event = AgentEvent.model_validate_json(message["data"])
                    except Exception as exc:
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


__all__ = [
    "RUN_CONTROL_CHANNEL_PREFIX",
    "RUN_EVENTS_CHANNEL_PREFIX",
    "RedisRunEventsBridge",
    "get_active_bridge",
    "get_run_event_log",
]
