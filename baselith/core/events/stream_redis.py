"""Redis Streams backend for :class:`~baselith.core.events.stream.EventStream`.

Redis Streams is the smallest thing that satisfies the contract without adding
infrastructure a deployment does not already run: an append-only log with
server-side consumer groups, pending-entry tracking and ``XAUTOCLAIM`` for
records a dead consumer never acknowledged. Kafka would do the same at a scale
this runtime does not assume, and a Postgres table would do it with a poller
this avoids.

    stream = RedisEventStream(client, key="baselith:events")
    await stream.ensure_group("projections")
    for record in await stream.read("projections", consumer="pod-7"):
        await handle(record.event)
        await stream.ack("projections", record.id)

Two Redis behaviours are load-bearing and easy to get wrong:

* ``XGROUP CREATE`` raises ``BUSYGROUP`` when the group exists. That is the
  *success* case for an idempotent ``ensure_group`` and is swallowed; every
  other error propagates.
* ``NOGROUP`` is what every ``XREADGROUP`` and ``XAUTOCLAIM`` answers once
  the group is gone (a Redis restarted without its data). It is raised as
  :class:`~baselith.core.events.stream.StreamGroupMissingError` — still a
  ``ResponseError`` — so a consumer can re-create its group; only a reply
  whose error code is ``NOGROUP`` is mapped, every other error propagates
  unchanged.
* ``XADD ... MAXLEN ~ n`` trims approximately, at radix-tree node boundaries.
  Exact trimming (``MAXLEN n``) walks the log on every append. The bound is a
  redelivery buffer, so approximate is right and the ``~`` is deliberate.

A stream written by a process this one does not trust can hold entries of any
size. ``max_field_bytes`` bounds what is decoded: an entry with a raw field
longer than that, or with more than ``_MAX_FIELDS`` fields, becomes an
``oversized`` placeholder record — never decoded, never JSON-parsed — that the
consuming bridge acknowledges and counts as rejected.

The client is injected rather than resolved from configuration: the cache layer
already owns Redis connection handling, and a stream that opened its own
connection would double the pool a deployment has to size.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from typing import Any

from redis.exceptions import ResponseError

from baselith.core.events.stream import (
    DEFAULT_STREAM_MAXLEN,
    StreamGroupMissingError,
    StreamRecord,
    decode_event_fields,
    encode_event_fields,
)
from baselith.core.events.types import Event
from baselith.core.observability.logging import get_logger

logger = get_logger(__name__)

__all__ = ["DEFAULT_STREAM_KEY", "RedisEventStream", "RedisGroupMissingError"]

#: Default stream key. One stream carries every event name: consumer groups,
#: not separate keys, are how consumers divide the work — a key per event name
#: would multiply the groups an operator has to reason about and lose the
#: total order that makes replay meaningful.
DEFAULT_STREAM_KEY = "baselith:events"


class RedisGroupMissingError(StreamGroupMissingError, ResponseError):
    """Redis' ``NOGROUP`` reply: the group is missing, and still a ``ResponseError``."""


@contextmanager
def _missing_group_as_error() -> Iterator[None]:
    """Re-raise a ``NOGROUP`` reply as :class:`RedisGroupMissingError`.

    Matched on the error code Redis puts first in the reply (``NOGROUP No
    such key '<key>' or consumer group '<group>'...``), never on a substring,
    so a key or group that happens to be named ``NOGROUP`` in some other error
    is not mistaken for it.
    """
    try:
        yield
    except ResponseError as exc:
        if isinstance(exc, StreamGroupMissingError) or not str(exc).startswith(
            "NOGROUP "
        ):
            raise
        raise RedisGroupMissingError(str(exc)) from exc


def _text(value: Any) -> str:
    """Decode a Redis reply that may be ``bytes`` depending on the client."""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def _fields(raw: dict[Any, Any]) -> dict[str, str]:
    """Normalise an entry's field map to ``str -> str``."""
    return {_text(k): _text(v) for k, v in raw.items()}


#: Most fields an entry may carry when ``max_field_bytes`` is set. The encoder
#: writes six; a writer adding thousands of small fields would otherwise get
#: round a per-field cap.
_MAX_FIELDS = 32


def _raw_size(value: Any) -> int:
    """Length of a raw reply value without decoding it (``0`` for others)."""
    if isinstance(value, bytes | bytearray | memoryview | str):
        return len(value)
    return 0


def _is_oversized(raw: dict[Any, Any], max_field_bytes: int) -> bool:
    """``True`` if any raw field name or value is over the cap, or too many."""
    if len(raw) > _MAX_FIELDS:
        return True
    return any(
        _raw_size(k) > max_field_bytes or _raw_size(v) > max_field_bytes
        for k, v in raw.items()
    )


class RedisEventStream:
    """Durable, cross-replica event log backed by a Redis stream.

    Args:
        client: An ``redis.asyncio.Redis`` instance. Injected — see the module
            docstring.
        key: Stream key.
        maxlen: Approximate cap on retained records.
        max_field_bytes: Largest raw field (name or value, in bytes as the
            client returns it) an entry may carry to be decoded. ``None``
            (the default) decodes every entry. An entry over the cap is
            returned as an ``oversized`` placeholder, see the module docstring.
    """

    def __init__(
        self,
        client: Any,
        *,
        key: str = DEFAULT_STREAM_KEY,
        maxlen: int = DEFAULT_STREAM_MAXLEN,
        max_field_bytes: int | None = None,
    ) -> None:
        self._client = client
        self._key = key
        self._maxlen = max(1, maxlen)
        self._max_field_bytes = max_field_bytes

    @property
    def key(self) -> str:
        """The Redis key holding this stream."""
        return self._key

    async def append(self, event: Event, *, tenant_id: str = "default") -> str:
        """Write ``event`` to the log and return its record id."""
        record_id = await self._client.xadd(
            self._key,
            encode_event_fields(event, tenant_id),
            maxlen=self._maxlen,
            approximate=True,
        )
        return _text(record_id)

    async def ensure_group(self, group: str) -> None:
        """Create the consumer group if absent (idempotent).

        ``mkstream=True`` creates the stream key along with the group, so a
        consumer may start before the first event is ever published. The group
        starts at ``$`` — the end of the log — because a replica coming up must
        not replay the deployment's entire history.
        """
        try:
            await self._client.xgroup_create(self._key, group, id="$", mkstream=True)
        except Exception as exc:
            if "BUSYGROUP" not in str(exc):
                raise
            logger.debug(f"consumer group '{group}' already exists")

    async def read(
        self,
        group: str,
        consumer: str,
        *,
        count: int = 16,
        block_ms: int = 1000,
    ) -> list[StreamRecord]:
        """Claim up to ``count`` undelivered records for ``consumer``.

        ``>`` asks only for records no member of the group has been given yet;
        records this consumer already holds are recovered through
        :meth:`reclaim`, not here.
        """
        with _missing_group_as_error():
            response = await self._client.xreadgroup(
                group,
                consumer,
                {self._key: ">"},
                count=count,
                block=block_ms if block_ms > 0 else None,
            )
        if not response:
            return []
        records: list[StreamRecord] = []
        for _stream_key, entries in response:
            records.extend(self._to_records(entries))
        return records

    async def ack(self, group: str, *record_ids: str) -> int:
        """Mark records handled so they stop being pending."""
        if not record_ids:
            return 0
        with _missing_group_as_error():
            return int(await self._client.xack(self._key, group, *record_ids))

    async def reclaim(
        self,
        group: str,
        consumer: str,
        *,
        min_idle_ms: int = 60_000,
        count: int = 16,
    ) -> list[StreamRecord]:
        """Take over records another consumer claimed and never acknowledged.

        This is the crash-recovery path: a pod killed between handling and
        acknowledging leaves its entries pending forever, and nothing else in
        Redis reassigns them.

        Args:
            group: Consumer group.
            consumer: The member taking ownership.
            min_idle_ms: Only entries idle at least this long are taken — set
                it comfortably above the slowest legitimate handler, or a live
                consumer's work is stolen mid-flight.
            count: Maximum entries to reclaim per call.

        Returns:
            The reclaimed records, whose ``delivery_count`` is the count Redis
            holds for each entry (one ``XPENDING`` per batch), or ``2`` when
            that lookup fails.
        """
        with _missing_group_as_error():
            response = await self._client.xautoclaim(
                self._key,
                group,
                consumer,
                min_idle_time=min_idle_ms,
                count=count,
            )
        # XAUTOCLAIM replies (next_cursor, entries[, deleted]) — the third
        # element only exists from Redis 7. Index from the front, never assume
        # the length.
        entries = response[1] if len(response) > 1 else []
        records = self._to_records(entries, redelivered=True)
        if records:
            records = await self._with_delivery_counts(group, consumer, records)
        # Entries deleted from the stream still occupy the pending list and
        # would be re-claimed forever. There is nothing to hand a handler, so
        # acknowledge them here rather than leaking a growing backlog.
        tombstones = [_text(entry[0]) for entry in entries or () if entry[1] is None]
        if tombstones:
            await self.ack(group, *tombstones)
            logger.warning(f"reclaimed {len(tombstones)} deleted stream entries")
        return records

    async def _with_delivery_counts(
        self, group: str, consumer: str, records: list[StreamRecord]
    ) -> list[StreamRecord]:
        """Replace the assumed delivery count with the one Redis tracks.

        ``XAUTOCLAIM`` does not return the count, and without it every
        reclaimed record reports ``2`` — so a record that fails forever never
        reaches the poison threshold. A failed lookup keeps the old ``2``: a
        missing diagnostic must not cost the reclaim itself.

        The lookup is scoped to ``consumer``, which owns every entry it just
        claimed: other members' entries in the same id range (ones not yet
        idle enough to claim) would otherwise fill the count and push ours out.
        The count is generous for the same reason.
        """
        try:
            details = await self._client.xpending_range(
                self._key,
                group,
                min=records[0].id,
                max=records[-1].id,
                count=max(len(records) * 4, 100),
                consumername=consumer,
            )
        except Exception as exc:
            logger.debug(f"delivery counts unavailable for group '{group}': {exc}")
            return records
        counts: dict[str, int] = {}
        for detail in details or ():
            try:
                counts[_text(detail["message_id"])] = int(detail["times_delivered"])
            except (KeyError, TypeError, ValueError):
                continue
        return [
            replace(record, delivery_count=counts[record.id])
            if record.id in counts
            else record
            for record in records
        ]

    async def group_info(self, group: str) -> dict[str, Any]:
        """Describe how far ``group`` has got through the stream.

        Maps ``XINFO GROUPS`` (whose field names and values arrive as ``bytes``
        or ``str`` depending on the client) plus ``XLEN``. Not part of the
        :class:`~baselith.core.events.stream.EventStream` protocol.

        Args:
            group: Consumer group.

        Returns:
            ``length``, ``pending``, ``lag`` (``None`` when Redis cannot say,
            before 7.0 or for a group that does not exist) and
            ``last_delivered_id``.
        """
        length = int(await self._client.xlen(self._key))
        info: dict[str, Any] = {
            "length": length,
            "pending": 0,
            "lag": None,
            "last_delivered_id": None,
        }
        for raw in await self._client.xinfo_groups(self._key) or ():
            fields = {_text(k): v for k, v in raw.items()}
            if _text(fields.get("name", "")) != group:
                continue
            lag = fields.get("lag")
            last = fields.get("last-delivered-id")
            info["pending"] = int(fields.get("pending") or 0)
            info["lag"] = None if lag is None else int(lag)
            info["last_delivered_id"] = None if last is None else _text(last)
            break
        return info

    async def trim(self) -> int:
        """Trim the stream to about ``maxlen`` records (``XTRIM MAXLEN ~``).

        For the reading side of a stream whose writer is not trusted to trim.

        Returns:
            How many records Redis removed.
        """
        return int(
            await self._client.xtrim(self._key, maxlen=self._maxlen, approximate=True)
        )

    async def pending_count(self, group: str) -> int:
        """How many records this group has claimed and not acknowledged."""
        summary = await self._client.xpending(self._key, group)
        if isinstance(summary, dict):
            return int(summary.get("pending", 0))
        return int(summary[0]) if summary else 0

    def _to_records(
        self, entries: Any, *, redelivered: bool = False
    ) -> list[StreamRecord]:
        """Turn raw stream entries into records, skipping tombstones."""
        records: list[StreamRecord] = []
        for entry in entries or ():
            record_id, raw = entry
            if raw is None:
                # XAUTOCLAIM reports an entry deleted from the stream as an
                # (id, None) pair. The caller acknowledges those; there is no
                # event to deliver.
                continue
            delivery_count = 2 if redelivered else 1
            if self._max_field_bytes is not None and _is_oversized(
                raw, self._max_field_bytes
            ):
                # Checked on the raw reply: the payload is never decoded, so
                # one huge entry costs no further copies in this process.
                records.append(
                    StreamRecord(
                        id=_text(record_id),
                        event=Event(name="", data={}),
                        delivery_count=delivery_count,
                        oversized=True,
                    )
                )
                continue
            event, tenant_id = decode_event_fields(_fields(raw))
            records.append(
                StreamRecord(
                    id=_text(record_id),
                    event=event,
                    tenant_id=tenant_id,
                    delivery_count=delivery_count,
                )
            )
        return records
