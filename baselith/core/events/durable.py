"""Bridge between an :class:`~baselith.core.events.stream.EventStream` and the local bus.

The in-process :class:`~baselith.core.events.bus.EventBus` stays exactly what it is —
the fast path for handlers registered here. The bridge adds the second half a
multi-replica deployment needs:

* :meth:`DurableEventBridge.publish` writes the event to the durable log *and*
  emits it locally, so a crash cannot lose it and another replica can see it;
* :meth:`DurableEventBridge.run` consumes the log through a consumer group and
  re-emits each record on this process's bus, then acknowledges it.

Consumption never feeds back into the log: :meth:`~DurableEventBridge._dispatch`
emits on the bus directly rather than through :meth:`publish`, so a record read
from the stream is not appended again. A handler *may* publish through the
bridge — an event derived from the one it just handled belongs in the log like
any other, and suppressing it during dispatch would silently lose it.

    bridge = DurableEventBridge(stream, bus=get_event_bus(), group="projections")
    await bridge.start()          # background consumer
    await bridge.publish("order.paid", {"order_id": 7})
    ...
    await bridge.stop()

Delivery is at-least-once: a record is acknowledged *after* its handlers run,
so a process that dies in between sees it again. Handlers must therefore be
idempotent — for tool calls, that is what
:mod:`baselith.core.orchestration.idempotency` provides.
"""

from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from collections.abc import Callable
from typing import Any

from baselith.core.context import reset_tenant_context, set_tenant_context
from baselith.core.events.bus import EventBus
from baselith.core.events.stream import (
    EventStream,
    StreamGroupMissingError,
    StreamRecord,
    StreamStats,
)
from baselith.core.events.types import Event
from baselith.core.observability.logging import get_logger

logger = get_logger(__name__)

__all__ = [
    "DEFAULT_CONSUMER_GROUP",
    "DurableEventBridge",
    "POISON_DELIVERY_THRESHOLD",
]

DEFAULT_CONSUMER_GROUP = "baselith-core"

#: Redeliveries after which a record is acknowledged and dropped instead of
#: being handed round the group forever. A record that has failed this many
#: times is not going to succeed on the next attempt, and a permanently stuck
#: entry blocks the reclaim path for everything behind it.
POISON_DELIVERY_THRESHOLD = 5

#: How many handled-but-unacknowledged record ids a bridge remembers. Enough to
#: cover every record a reclaim can hand back after a burst of ack failures;
#: small enough that a backend down for hours cannot grow it without bound.
_UNACKED_MEMORY = 1024


class DurableEventBridge:
    """Publishes to a durable stream and replays it onto a local event bus.

    Args:
        stream: The durable log.
        bus: The local bus events are emitted on. Defaults to the process bus.
        group: Consumer group name. Every replica of one deployment shares a
            group — that is what makes each record handled once rather than
            once *per replica*.
        consumer: This member's name within the group; defaults to a name
            derived from the process id.
        block_ms: How long a read waits for new records before looping.
        reclaim_idle_ms: Records idle longer than this are taken from the
            consumer that never acknowledged them.
        accept: Optional predicate, checked after the poison threshold and
            the stream's size cap. A record it refuses is acknowledged, never
            emitted, and counted in ``stats.extra["rejected"]`` — the place to
            enforce which events a stream written by someone else may put on
            this bus.
    """

    def __init__(
        self,
        stream: EventStream,
        *,
        bus: EventBus | None = None,
        group: str = DEFAULT_CONSUMER_GROUP,
        consumer: str | None = None,
        block_ms: int = 1000,
        reclaim_idle_ms: int = 60_000,
        accept: Callable[[StreamRecord], bool] | None = None,
    ) -> None:
        import os

        self._stream = stream
        self._bus = bus
        self._group = group
        self._consumer = consumer or f"consumer-{os.getpid()}"
        self._block_ms = block_ms
        self._reclaim_idle_ms = reclaim_idle_ms
        self._accept = accept
        # Records whose handlers ran but whose ack failed. Redelivered, they
        # are acknowledged without running the handlers a second time.
        self._unacked: OrderedDict[str, None] = OrderedDict()
        self._task: asyncio.Task[None] | None = None
        self._stopping = asyncio.Event()
        # Set by a failed read, reclaim or ack, cleared by the next good read.
        self._consume_failing = False
        # One warning for the loss of the group in an outage, not one per
        # retry, and one more for the first failed re-creation in it.
        self._group_loss_reported = False
        self._group_recreate_failure_reported = False
        self.stats = StreamStats()

    @property
    def consume_failing(self) -> bool:
        """``True`` from a failed read, reclaim or ack until a read succeeds."""
        return self._consume_failing

    def _resolve_bus(self) -> EventBus:
        if self._bus is not None:
            return self._bus
        from baselith.core.events.bus import get_event_bus

        self._bus = get_event_bus()
        return self._bus

    # -- publish -----------------------------------------------------------

    async def publish(
        self,
        event_name: str,
        data: dict[str, Any] | None = None,
        *,
        source: str | None = None,
        correlation_id: str | None = None,
    ) -> str:
        """Record the event durably, then emit it on the local bus.

        The append happens **first**: an event emitted locally and lost before
        it reached the log is exactly the failure this bridge exists to remove.

        Safe to call from a handler running on a consumed record — the derived
        event is appended like any other, and nothing loops back, because
        consumption emits on the bus rather than republishing.

        Returns:
            The stream record id.
        """
        from baselith.core.context import get_tenant_or_default

        event = Event(
            name=event_name,
            data=data or {},
            source=source,
            correlation_id=correlation_id,
        )
        record_id = await self._stream.append(event, tenant_id=get_tenant_or_default())
        await self._resolve_bus().emit(
            event_name,
            event.data,
            source=source,
            correlation_id=correlation_id,
        )
        return record_id

    # -- consume -----------------------------------------------------------

    async def start(self) -> None:
        """Create the consumer group and start the background consumer."""
        if self._task is not None and not self._task.done():
            return
        await self._stream.ensure_group(self._group)
        self._stopping.clear()
        self._task = asyncio.create_task(self.run(), name="event-stream-consumer")
        logger.info(
            f"durable event consumer '{self._consumer}' joined group '{self._group}'"
        )

    async def stop(self, timeout: float = 5.0) -> None:
        """Ask the consumer to finish the current batch and stop.

        In-flight records are left unacknowledged rather than dropped: the
        group hands them to another member (or to this one on restart) via the
        reclaim path, which is the whole point of pending entries.
        """
        self._stopping.set()
        task = self._task
        self._task = None
        if task is None:
            return
        try:
            await asyncio.wait_for(task, timeout=timeout)
        except TimeoutError:
            task.cancel()
            logger.warning("durable event consumer did not stop in time; cancelled")
        except asyncio.CancelledError:  # pragma: no cover - shutdown race
            pass

    async def run(self) -> None:
        """Consume until :meth:`stop` is called.

        Errors from one iteration never end the loop: a consumer that exits on
        a transient Redis failure stops the deployment's event processing until
        someone notices, which is strictly worse than retrying. A group the
        stream lost (:class:`StreamGroupMissingError`) is re-created before the
        next iteration, since nothing else would ever re-create it.

        Any other failure is logged at warning on the first iteration of an
        outage (until a read succeeds again) and at debug after that. The wait
        before the next attempt is ``block_ms`` capped at 5 s, and never under
        0.1 s, so ``block_ms=0`` cannot spin on a dead backend.
        """
        while not self._stopping.is_set():
            try:
                records = await self._stream.reclaim(
                    self._group,
                    self._consumer,
                    min_idle_ms=self._reclaim_idle_ms,
                )
                if records:
                    self.stats.reclaimed += len(records)
                else:
                    records = await self._stream.read(
                        self._group, self._consumer, block_ms=self._block_ms
                    )
                self._consume_failing = False
                self._group_loss_reported = False
                self._group_recreate_failure_reported = False
                for record in records:
                    await self._dispatch(record)
            except asyncio.CancelledError:
                raise
            except StreamGroupMissingError as exc:
                await self._recover_group(exc)
                await asyncio.sleep(self._retry_delay())
            except Exception as exc:
                log = logger.debug if self._consume_failing else logger.warning
                self._consume_failed(exc)
                log(
                    "durable event consumer iteration failed "
                    f"({type(exc).__name__}): {exc}"
                )
                await asyncio.sleep(self._retry_delay())

    def _retry_delay(self) -> float:
        """Seconds to wait after a failed iteration: ``block_ms``, 0.1–5 s."""
        return max(0.1, min(5.0, self._block_ms / 1000))

    def _consume_failed(self, exc: BaseException) -> None:
        """Count a failed read, reclaim or ack and mark consumption failing."""
        self.stats.failed += 1
        self.stats.extra["last_error"] = type(exc).__name__
        self._consume_failing = True

    async def _recover_group(self, exc: StreamGroupMissingError) -> None:
        """Re-create a consumer group the stream lost, idempotently.

        The loss is logged at warning once per outage (until a read succeeds
        again), at debug on every further attempt. A failed re-creation is
        retried on the next iteration; the first failure of an outage is a
        second warning, with its exception class, later ones are at debug. An
        outage therefore logs at most two warnings.
        ``stats.extra["group_recreated"]`` counts successes.
        """
        self._consume_failed(exc)
        log = logger.debug if self._group_loss_reported else logger.warning
        self._group_loss_reported = True
        log(
            f"consumer group '{self._group}' is missing from the stream ({exc}); "
            "re-creating it at the end of the stream"
        )
        try:
            await self._stream.ensure_group(self._group)
        except Exception as create_exc:
            if not self._group_recreate_failure_reported:
                self._group_recreate_failure_reported = True
                logger.warning(
                    f"re-creating consumer group '{self._group}' failed "
                    f"({type(create_exc).__name__}); retrying on the next iteration"
                )
            else:
                logger.debug(
                    f"re-creating consumer group '{self._group}' failed: {create_exc}"
                )
            return
        self._count("group_recreated")

    def _count(self, key: str) -> None:
        self.stats.extra[key] = self.stats.extra.get(key, 0) + 1

    async def _ack(self, record: StreamRecord) -> bool:
        """Acknowledge one record; a failure is counted, never raised.

        Raising here would end the batch the record came in, leaving every
        record after it claimed and unhandled until the reclaim timeout.
        """
        try:
            self.stats.acknowledged += await self._stream.ack(self._group, record.id)
        except StreamGroupMissingError as exc:
            await self._recover_group(exc)
            return False
        except Exception as exc:
            self._consume_failed(exc)
            logger.warning(f"acknowledging record {record.id} failed: {exc}")
            return False
        return True

    def _accepts(self, record: StreamRecord) -> bool:
        """Run the ``accept`` predicate; one that raises rejects the record.

        Otherwise a predicate error would leave the record unacknowledged
        ahead of the poison check, so it could never be dropped.
        """
        if self._accept is None:
            return True
        try:
            return self._accept(record)
        except Exception as exc:
            logger.debug(
                f"accept predicate raised {type(exc).__name__} on record {record.id}"
            )
            return False

    async def _dispatch(self, record: StreamRecord) -> None:
        """Emit one record on the local bus, then acknowledge it.

        The tenant that emitted the event is restored first: a handler running
        on a different replica has no request context, and a projection that
        wrote to the wrong tenant would be a cross-tenant defect rather than a
        lost event.

        The checks run in this order, each acknowledging the record without
        emitting it: the poison threshold first (so a record that crashed the
        consumer, or one on which ``accept`` raises, is dropped after
        :data:`POISON_DELIVERY_THRESHOLD` deliveries without being looked at
        again), then a record the stream marked ``oversized`` (counted in
        ``rejected``), then the ``accept`` predicate, then a record whose
        handlers already ran here but whose ack failed.
        """
        if record.delivery_count > POISON_DELIVERY_THRESHOLD:
            logger.error(
                f"dropping event {record.event.name[:80]!r} after "
                f"{record.delivery_count} deliveries (record {record.id})"
            )
            if await self._ack(record):
                self._unacked.pop(record.id, None)
            return

        if record.oversized or not self._accepts(record):
            self._count("rejected")
            # The name is the writer's to choose: truncated and repr'd so it
            # cannot forge or flood log lines, and logged at warning only on
            # the 1st, 2nd, 4th, 8th... rejection.
            n = self.stats.extra["rejected"]
            log = logger.warning if n & (n - 1) == 0 else logger.debug
            reason = "oversized record" if record.oversized else "rejected event"
            log(
                f"{reason} {record.event.name[:80]!r} "
                f"(record {record.id}; {n} rejected so far)"
            )
            await self._ack(record)
            return

        if record.id in self._unacked:
            self._count("duplicates_skipped")
            if await self._ack(record):
                self._unacked.pop(record.id, None)
            return

        token = set_tenant_context(record.tenant_id)
        try:
            await self._resolve_bus().emit(
                record.event.name,
                record.event.data,
                source=record.event.source,
                correlation_id=record.event.correlation_id,
            )
        except Exception as exc:
            # Not acknowledged: the record stays pending and comes back through
            # the reclaim path, up to the poison threshold.
            self.stats.failed += 1
            self.stats.extra["last_error"] = type(exc).__name__
            logger.warning(
                f"handling event {record.event.name[:80]!r} failed: "
                f"{type(exc).__name__}"
            )
            return
        finally:
            reset_tenant_context(token)

        self.stats.consumed += 1
        self.stats.extra["last_record_id"] = record.id
        self.stats.extra["last_consumed_at"] = time.time()
        if not await self._ack(record):
            self._unacked[record.id] = None
            while len(self._unacked) > _UNACKED_MEMORY:
                self._unacked.popitem(last=False)
