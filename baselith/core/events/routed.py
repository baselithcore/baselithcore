"""Join two processes' event buses through two streams, one per direction.

:class:`~baselith.core.events.durable.DurableEventBridge` puts *every* replica
of one deployment on one shared log. Some deployments instead split a system
into two processes that trust each other unequally — one exposed, one holding
the data — and each must only send, and only receive, the events their
contract names. :class:`RoutedEventBridge` is that shape:

* **outbound** carries what this side publishes, **inbound** what the peer
  publishes. Each stream has one writer, so access to it can be granted per
  direction.
* ``publish_topics`` are forwarded from the local bus to ``outbound``;
  ``accept_topics`` are the only names re-emitted from ``inbound``. A stream
  has no sender authentication, so the accept list is the trust boundary: a
  record with any other name, or a payload over ``max_record_bytes``, is
  acknowledged, never emitted, and counted.
* The two lists must be disjoint, or an event would loop.
* ``inbound_tenant`` pins the tenant inbound handlers run under. A record
  names its own tenant, and without the pin that is the writer's choice.

Forwarding never blocks the bus. The handler only enqueues; one writer task
appends, bounded by ``append_timeout``. A full queue drops its oldest entry; a
failed append keeps the entry and retries, and :attr:`RoutedEventBridge.healthy`
turns false until an append succeeds; a failed inbound read does the same until
a read succeeds.

Delivery is at-least-once in each direction, like the durable bridge it builds
on. Consumers must tolerate a repeat, and nothing published while the queue
was full, or before :meth:`RoutedEventBridge.start`, is guaranteed to arrive.

    bridge = RoutedEventBridge(
        name="worker", outbound=to_peer, inbound=from_peer,
        publish_topics={"job.finished"}, accept_topics={"job.requested"},
        group="worker", peer_group="scheduler",
    )
    await bridge.start()
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from collections import deque
from collections.abc import Awaitable, Callable, Coroutine, Iterable
from dataclasses import replace
from typing import Any

from baselith.core.events.bus import EventBus
from baselith.core.events.durable import DurableEventBridge
from baselith.core.events.stream import EventStream, StreamRecord
from baselith.core.events.types import Event
from baselith.core.observability.logging import get_logger

logger = get_logger(__name__)

__all__ = [
    "RoutedEventBridge",
    "get_routed_bridge",
    "register_routed_bridge",
    "registered_routed_bridges",
    "unregister_routed_bridge",
]

#: Wait before retrying an append that failed.
_RETRY_DELAY_S = 1.0

#: Inbound records dispatched between two trims of the inbound stream.
_TRIM_EVERY = 256


class _InboundBridge(DurableEventBridge):
    """The durable consumer, plus a periodic trim of the stream it reads.

    The reader trims rather than the writer, so the writing side never needs
    the right to delete from a stream it does not own. With ``tenant`` set,
    every record is dispatched under that tenant instead of its own.
    """

    def __init__(
        self,
        stream: EventStream,
        *,
        trim: Callable[[], Awaitable[Any]] | None,
        tenant: str | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(stream, **kwargs)
        self._trim = trim
        self._tenant = tenant
        self._since_trim = 0

    async def _dispatch(self, record: StreamRecord) -> None:
        if self._tenant is not None and record.tenant_id != self._tenant:
            record = replace(record, tenant_id=self._tenant)
        await super()._dispatch(record)
        if self._trim is None:
            return
        self._since_trim += 1
        if self._since_trim < _TRIM_EVERY:
            return
        self._since_trim = 0
        try:
            await self._trim()
        except Exception as exc:
            logger.warning(f"trimming the inbound stream failed: {exc}")


class RoutedEventBridge:
    """Forwards chosen local events to a peer and re-emits the peer's.

    Args:
        name: Registry key and log label.
        outbound: The stream this side writes.
        inbound: The stream the peer writes and this side reads.
        publish_topics: Event names forwarded from the local bus.
        accept_topics: The only event names re-emitted from ``inbound``.
        group: This side's consumer group on ``inbound``.
        peer_group: The peer's consumer group on ``outbound``, created at
            :meth:`start` so events sent before the peer first starts wait for
            it instead of being skipped. Only then: appends do not need it,
            and if the store later loses it, the peer's own consumer
            re-creates it.
        bus: The local bus. Defaults to the process bus.
        consumer: This member's name in ``group``.
        queue_size: Most entries waiting for the writer; past it the oldest
            is dropped.
        append_timeout: Seconds one append may take before it counts as
            failed.
        max_record_bytes: Largest JSON-encoded ``data`` accepted inbound.
        block_ms: How long an inbound read waits for new records.
        reclaim_idle_ms: Idle time after which an inbound record another
            member never acknowledged is taken over.
        inbound_tenant: When set, every inbound record runs under this tenant
            and the tenant the record names is ignored, so the peer cannot
            choose the tenant its events run under. ``None`` (the default)
            restores the record's own tenant.

    Raises:
        ValueError: If a topic is in both ``publish_topics`` and
            ``accept_topics``.
    """

    def __init__(
        self,
        *,
        name: str,
        outbound: EventStream,
        inbound: EventStream,
        publish_topics: Iterable[str],
        accept_topics: Iterable[str],
        group: str,
        peer_group: str,
        bus: EventBus | None = None,
        consumer: str | None = None,
        queue_size: int = 1000,
        append_timeout: float = 2.0,
        max_record_bytes: int = 65_536,
        block_ms: int = 1000,
        reclaim_idle_ms: int = 60_000,
        inbound_tenant: str | None = None,
    ) -> None:
        self._name = name
        self._publish = frozenset(publish_topics)
        self._accept = frozenset(accept_topics)
        overlap = self._publish & self._accept
        if overlap:
            raise ValueError(
                f"routed bridge '{name}': topics both published and accepted "
                f"would loop: {sorted(overlap)}"
            )
        self._outbound = outbound
        self._inbound = inbound
        self._group = group
        self._peer_group = peer_group
        self._bus = bus
        self._queue_size = max(1, queue_size)
        self._append_timeout = append_timeout
        self._max_record_bytes = max_record_bytes
        self._consumer = consumer or f"{name}-{os.getpid()}"
        self._block_ms = block_ms
        self._reclaim_idle_ms = reclaim_idle_ms
        self._inbound_tenant = inbound_tenant

        self._queue: deque[tuple[Event, str]] = deque()
        self._wakeup = asyncio.Event()
        self._stopping = asyncio.Event()
        self._writer: asyncio.Task[None] | None = None
        self._unsubscribe: list[Callable[[], None]] = []
        self._consumer_bridge: _InboundBridge | None = None
        self._running = False
        self._starting = False
        self._append_failing = False

        self.forwarded = 0
        self.dropped = 0
        self.last_forwarded_id: str | None = None
        self.last_forward_error: str | None = None

    @property
    def name(self) -> str:
        """The bridge's registry key."""
        return self._name

    def _resolve_bus(self) -> EventBus:
        if self._bus is None:
            from baselith.core.events.bus import get_event_bus

            self._bus = get_event_bus()
        return self._bus

    # -- lifecycle -----------------------------------------------------------

    async def start(self) -> None:
        """Create both groups, subscribe the forwarders and start both tasks.

        Idempotent while running, and a call made while another is still
        starting returns at once. A start that fails undoes what it did, so a
        retry never subscribes the forwarders twice. Entries still queued from
        before a :meth:`stop` are sent once the writer is back.
        """
        if self._running or self._starting:
            return
        self._starting = True
        try:
            await self._start()
        except BaseException:
            await self._undo_start()
            raise
        finally:
            self._starting = False
        logger.info(f"routed bridge '{self._name}' started")

    async def _start(self) -> None:
        bus = self._resolve_bus()
        await self._inbound.ensure_group(self._group)
        await self._outbound.ensure_group(self._peer_group)
        for topic in sorted(self._publish):
            self._unsubscribe.append(bus.subscribe(topic, self._forwarder(topic)))
        self._stopping.clear()
        self._writer = asyncio.create_task(
            self._write_loop(), name=f"routed-bridge-writer-{self._name}"
        )
        if self._consumer_bridge is None:
            self._consumer_bridge = _InboundBridge(
                self._inbound,
                trim=getattr(self._inbound, "trim", None),
                tenant=self._inbound_tenant,
                bus=bus,
                group=self._group,
                consumer=self._consumer,
                block_ms=self._block_ms,
                reclaim_idle_ms=self._reclaim_idle_ms,
                accept=self._accepts,
            )
        await self._consumer_bridge.start()
        self._running = True

    async def _undo_start(self) -> None:
        """Unsubscribe the forwarders and end the writer after a failed start."""
        for unsubscribe in self._unsubscribe:
            unsubscribe()
        self._unsubscribe.clear()
        self._running = False
        self._stopping.set()
        writer, self._writer = self._writer, None
        if writer is not None:
            writer.cancel()
            try:
                await writer
            except asyncio.CancelledError:
                # Expected: the writer was just cancelled. The caller re-raises
                # the error that failed the start.
                logger.debug(f"routed bridge '{self._name}' writer cancelled")
        if self._consumer_bridge is not None:
            await self._consumer_bridge.stop(timeout=0)

    async def stop(self, timeout: float = 5.0) -> None:
        """Unsubscribe the forwarders and stop both tasks.

        Queued entries stay queued for the next :meth:`start`; unacknowledged
        inbound records stay pending in the stream.

        Args:
            timeout: Seconds each task gets to finish before it is cancelled.
        """
        for unsubscribe in self._unsubscribe:
            unsubscribe()
        self._unsubscribe.clear()
        self._running = False
        self._stopping.set()
        self._wakeup.set()
        writer, self._writer = self._writer, None
        if writer is not None:
            try:
                await asyncio.wait_for(writer, timeout=timeout)
            except TimeoutError:
                logger.warning(f"routed bridge '{self._name}' writer cancelled")
        if self._consumer_bridge is not None:
            await self._consumer_bridge.stop(timeout=timeout)

    # -- outbound ------------------------------------------------------------

    def _forwarder(
        self, topic: str
    ) -> Callable[[dict[str, Any]], Coroutine[Any, Any, None]]:
        """Build the bus handler for one publish topic.

        It is ``async`` so the bus calls it on the loop rather than in a
        thread, and it only enqueues: the ``emit`` it runs inside must never
        wait on the stream.
        """

        async def forward(data: dict[str, Any]) -> None:
            from baselith.core.context import get_tenant_or_default

            self._enqueue(Event(name=topic, data=data), get_tenant_or_default())

        forward.__name__ = f"routed_forward_{topic}"
        return forward

    def _enqueue(self, event: Event, tenant_id: str) -> None:
        if len(self._queue) >= self._queue_size:
            self._queue.popleft()
            self.dropped += 1
        self._queue.append((event, tenant_id))
        self._wakeup.set()

    async def _write_loop(self) -> None:
        """Append queued entries in order until :meth:`stop`."""
        while not self._stopping.is_set():
            if not self._queue:
                self._wakeup.clear()
                await self._wakeup.wait()
                continue
            entry = self._queue[0]
            event, tenant_id = entry
            try:
                record_id = await asyncio.wait_for(
                    self._outbound.append(event, tenant_id=tenant_id),
                    timeout=self._append_timeout,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._append_failing = True
                self.last_forward_error = type(exc).__name__
                logger.warning(
                    f"routed bridge '{self._name}' could not forward "
                    f"'{event.name}': {type(exc).__name__}"
                )
                try:
                    await asyncio.wait_for(
                        self._stopping.wait(), timeout=_RETRY_DELAY_S
                    )
                except TimeoutError:
                    pass
                continue
            # The entry may have been dropped as the oldest while in flight.
            if self._queue and self._queue[0] is entry:
                self._queue.popleft()
            self.forwarded += 1
            self.last_forwarded_id = record_id
            self.last_forward_error = None
            self._append_failing = False

    # -- inbound -------------------------------------------------------------

    def _accepts(self, record: StreamRecord) -> bool:
        """The trust boundary: only accepted names, only bounded payloads."""
        if record.event.name not in self._accept:
            return False
        encoded = json.dumps(record.event.data, default=str).encode("utf-8")
        return len(encoded) <= self._max_record_bytes

    # -- observability -------------------------------------------------------

    @property
    def healthy(self) -> bool:
        """``True`` while started, appending and consuming.

        ``False`` before :meth:`start`, after :meth:`stop`, from a failed
        append until one succeeds, and from a failed inbound read, reclaim or
        ack until a read succeeds (a group the stream lost included, until it
        is re-created).
        """
        consumer = self._consumer_bridge
        consume_failing = consumer is not None and consumer.consume_failing
        return self._running and not self._append_failing and not consume_failing

    def oldest_queued_age(self, now: float | None = None) -> float:
        """Seconds the head of the outbound queue has waited; ``0.0`` when empty.

        Measured from the event's own timestamp, set when the bus handler
        enqueued it. A queue that drains reports a small number; one whose
        append keeps failing reports a growing one, which the queue length
        alone does not (a bounded queue sits at its cap while it drops).

        Args:
            now: Clock reading in epoch seconds (the wall clock by default).

        Returns:
            The head entry's age, never negative.
        """
        try:
            head = self._queue[0]
        except IndexError:  # drained between the check and the read
            return 0.0
        return max(0.0, (time.time() if now is None else now) - head[0].timestamp)

    def status(self) -> dict[str, Any]:
        """Counters and last results, without I/O.

        Returns:
            The keys listed in the events module documentation.
        """
        stats = self._consumer_bridge.stats if self._consumer_bridge else None
        extra = stats.extra if stats else {}
        return {
            "name": self._name,
            "running": self._running,
            "healthy": self.healthy,
            "publish_topics": sorted(self._publish),
            "accept_topics": sorted(self._accept),
            "forwarded": self.forwarded,
            "dropped": self.dropped,
            "queued": len(self._queue),
            "last_forwarded_id": self.last_forwarded_id,
            "last_forward_error": self.last_forward_error,
            "consumed": stats.consumed if stats else 0,
            "acknowledged": stats.acknowledged if stats else 0,
            "failed": stats.failed if stats else 0,
            "reclaimed": stats.reclaimed if stats else 0,
            "rejected": extra.get("rejected", 0),
            "duplicates_skipped": extra.get("duplicates_skipped", 0),
            "last_consumed_id": extra.get("last_record_id"),
            "last_consumed_at": extra.get("last_consumed_at"),
            "last_consume_error": extra.get("last_error"),
        }

    async def stream_status(self) -> dict[str, Any]:
        """Ask both streams how their readers are doing.

        ``outbound`` is read for the peer's group, ``inbound`` for this side's.
        A stream without ``group_info`` reports ``{"error": "unsupported"}``;
        a failure, or a call slower than ``append_timeout``, reports
        ``{"error": "<ExceptionName>"}``.
        """
        return {
            "outbound": await self._group_info(self._outbound, self._peer_group),
            "inbound": await self._group_info(self._inbound, self._group),
        }

    async def _group_info(self, stream: EventStream, group: str) -> dict[str, Any]:
        group_info = getattr(stream, "group_info", None)
        if group_info is None:
            return {"error": "unsupported"}
        try:
            info: dict[str, Any] = await asyncio.wait_for(
                group_info(group), timeout=self._append_timeout
            )
        except Exception as exc:
            return {"error": type(exc).__name__}
        return info


_BRIDGES: dict[str, RoutedEventBridge] = {}


def register_routed_bridge(bridge: RoutedEventBridge) -> None:
    """Make ``bridge`` reachable by name, replacing any bridge of that name."""
    _BRIDGES[bridge.name] = bridge


def get_routed_bridge(name: str) -> RoutedEventBridge | None:
    """Return the bridge registered as ``name``, if any."""
    return _BRIDGES.get(name)


def registered_routed_bridges() -> list[RoutedEventBridge]:
    """Every registered bridge, as a snapshot (read-only observability seam)."""
    return list(_BRIDGES.values())


def unregister_routed_bridge(name: str) -> None:
    """Forget the bridge registered as ``name``; unknown names are ignored."""
    _BRIDGES.pop(name, None)
