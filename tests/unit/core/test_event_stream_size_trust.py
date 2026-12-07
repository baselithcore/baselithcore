"""What a reader of a stream written by an untrusted process refuses to trust.

Three things a writer controls: how large an entry is, how often a record
comes back, and the tenant a record names. The first must be refused before
anything decodes it, the second must end in a drop instead of a crash loop,
and the third must be overridable by the reader.
"""

import asyncio
import logging

import pytest
from routed_bridge_test_utils import Pair, until

from baselith.core.events import stream_redis
from baselith.core.events.bus import EventBus
from baselith.core.events.durable import POISON_DELIVERY_THRESHOLD, DurableEventBridge
from baselith.core.events.stream import InMemoryEventStream, StreamRecord
from baselith.core.events.stream_redis import RedisEventStream
from baselith.core.events.types import Event


class _Client:
    """A redis client stub answering ``XREADGROUP`` with canned entries."""

    def __init__(self, entries):
        self.entries = entries
        self.acked: list[str] = []

    async def xreadgroup(self, *args, **kwargs):
        return [(b"k", self.entries)]

    async def xack(self, key, group, *ids):
        self.acked.extend(ids)
        return len(ids)


def _entry(record_id=b"1-1", data=b'{"n": 1}', extra=None):
    fields = {
        b"name": b"job.requested",
        b"data": data,
        b"source": b"",
        b"correlation_id": b"",
        b"timestamp": b"1700000000.0",
        b"tenant_id": b"acme",
    }
    fields.update(extra or {})
    return (record_id, fields)


def _no_decoding(monkeypatch):
    def explode(fields):
        raise AssertionError("an oversized entry was decoded")

    monkeypatch.setattr(stream_redis, "decode_event_fields", explode)


class TestRawFieldCap:
    async def test_an_oversized_field_is_never_decoded(self, monkeypatch):
        client = _Client([_entry(data=b'{"x": "' + b"a" * 5000 + b'"}')])
        stream = RedisEventStream(client, max_field_bytes=1024)
        _no_decoding(monkeypatch)

        [record] = await stream.read("g", "c")

        assert record.oversized is True
        assert record.id == "1-1"
        assert record.event.name == ""
        assert record.event.data == {}

    async def test_an_oversized_field_name_and_too_many_fields_count(self, monkeypatch):
        many = {f"f{i}".encode(): b"1" for i in range(stream_redis._MAX_FIELDS)}
        client = _Client(
            [
                _entry(b"1-1", extra={b"k" * 2000: b"v"}),
                _entry(b"1-2", extra=many),
            ]
        )
        stream = RedisEventStream(client, max_field_bytes=1024)
        _no_decoding(monkeypatch)

        records = await stream.read("g", "c")

        assert [r.oversized for r in records] == [True, True]

    async def test_an_entry_under_the_cap_decodes_as_before(self):
        client = _Client([_entry()])
        stream = RedisEventStream(client, max_field_bytes=1024)

        [record] = await stream.read("g", "c")

        assert record.oversized is False
        assert record.event.name == "job.requested"
        assert record.event.data == {"n": 1}
        assert record.tenant_id == "acme"

    async def test_no_cap_decodes_every_entry(self):
        client = _Client([_entry(data=b'{"x": "' + b"a" * 5000 + b'"}')])
        [record] = await RedisEventStream(client).read("g", "c")

        assert record.oversized is False
        assert len(record.event.data["x"]) == 5000

    async def test_the_bridge_rejects_acks_and_counts_it(self, monkeypatch, caplog):
        client = _Client([_entry(data=b"[" * 5000)])
        stream = RedisEventStream(client, max_field_bytes=1024)
        _no_decoding(monkeypatch)
        bus = EventBus()
        seen = []
        bus.subscribe("", lambda data: seen.append(data))
        accept_calls = []
        bridge = DurableEventBridge(
            stream,
            bus=bus,
            group="g",
            consumer="c",
            accept=lambda record: accept_calls.append(record) or True,
        )

        with caplog.at_level(logging.DEBUG, logger="baselith.core.events.durable"):
            for record in await stream.read("g", "c"):
                await bridge._dispatch(record)

        assert client.acked == ["1-1"]
        assert bridge.stats.extra["rejected"] == 1
        assert bridge.stats.consumed == 0
        assert accept_calls == []
        assert seen == []
        assert "oversized record" in caplog.text


class TestPoisonBeforeAccept:
    @staticmethod
    def _poisoned():
        return StreamRecord(
            id="9-9",
            event=Event(name="job.requested", data={}),
            delivery_count=POISON_DELIVERY_THRESHOLD + 1,
        )

    async def test_a_poisoned_record_is_dropped_without_running_accept(self):
        stream = InMemoryEventStream()
        calls = []

        def accept(record):
            calls.append(record)
            raise MemoryError("the predicate is what killed the consumer")

        bridge = DurableEventBridge(stream, bus=EventBus(), group="g", accept=accept)
        acked = []

        async def ack(group, *ids):
            acked.extend(ids)
            return len(ids)

        stream.ack = ack  # type: ignore[method-assign]

        await bridge._dispatch(self._poisoned())

        assert calls == []
        assert acked == ["9-9"]
        assert "rejected" not in bridge.stats.extra

    async def test_a_record_under_the_threshold_still_meets_accept(self):
        stream = InMemoryEventStream()
        bridge = DurableEventBridge(
            stream, bus=EventBus(), group="g", accept=lambda r: False
        )
        record = StreamRecord(
            id="1-1",
            event=Event(name="job.requested", data={}),
            delivery_count=POISON_DELIVERY_THRESHOLD,
        )
        await bridge._dispatch(record)
        assert bridge.stats.extra["rejected"] == 1


class TestInboundTenant:
    async def _deliver(self, **a_kwargs):
        from baselith.core.context import get_tenant_or_default

        pair = Pair(**a_kwargs)
        tenants: list[str] = []

        async def handle(data):
            tenants.append(get_tenant_or_default())

        pair.bus_a.subscribe("b.out", handle)
        await pair.a.start()
        try:
            # A forged record naming another tenant, written straight to the
            # stream as a compromised peer would.
            await pair.s2.append(Event(name="b.out", data={}), tenant_id="victim")
            await until(lambda: tenants)
        finally:
            await pair.stop()
        return tenants

    async def test_a_pinned_tenant_overrides_the_record(self):
        assert await self._deliver(inbound_tenant="home") == ["home"]

    async def test_no_pin_keeps_the_record_tenant(self):
        assert await self._deliver() == ["victim"]


class _DownStream(InMemoryEventStream):
    """A stream whose reads fail until ``up`` is set."""

    def __init__(self):
        super().__init__()
        self.up = False
        self.reads = 0

    async def reclaim(self, *args, **kwargs):
        if not self.up:
            raise ConnectionError("down")
        return []

    async def read(self, *args, **kwargs):
        self.reads += 1
        await asyncio.sleep(0.01)  # an idle Redis read blocks; so does this
        return []


class TestOutageLogging:
    async def test_one_warning_per_outage_and_a_sleep_floor(self, caplog):
        stream = _DownStream()
        bridge = DurableEventBridge(
            stream, bus=EventBus(), group="g", consumer="c", block_ms=0
        )
        with caplog.at_level(logging.DEBUG, logger="baselith.core.events.durable"):
            await bridge.start()
            await asyncio.sleep(0.35)
            failed_during_outage = bridge.stats.failed
            stream.up = True
            await until(lambda: stream.reads > 0)
            stream.up = False
            await until(lambda: bridge.stats.failed > failed_during_outage)
            await bridge.stop(timeout=1)

        warnings = [
            r
            for r in caplog.records
            if r.levelno == logging.WARNING and "iteration failed" in r.getMessage()
        ]
        # First outage, then the second one after the recovery: two warnings.
        assert len(warnings) == 2
        # A 0 ms block would spin; the 0.1 s floor caps it near 4 in 0.35 s.
        assert 2 <= failed_during_outage <= 5
        assert bridge.stats.extra["last_error"] == "ConnectionError"


@pytest.mark.parametrize("block_ms, expected", [(0, 0.1), (50, 0.1), (30_000, 5.0)])
def test_retry_delay_bounds(block_ms, expected):
    bridge = DurableEventBridge(InMemoryEventStream(), group="g", block_ms=block_ms)
    assert bridge._retry_delay() == expected
