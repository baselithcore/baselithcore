"""Routed event bridge lifecycle: stop and start, failed starts, trim, registry."""

import asyncio

import pytest
from routed_bridge_test_utils import FlakyGroups, HungStream, Pair
from routed_bridge_test_utils import recorder as _recorder
from routed_bridge_test_utils import until as _until
from routed_bridge_test_utils import writers as _writers

from baselith.core.events import routed
from baselith.core.events.bus import EventBus
from baselith.core.events.routed import (
    RoutedEventBridge,
    get_routed_bridge,
    register_routed_bridge,
    unregister_routed_bridge,
)
from baselith.core.events.stream import InMemoryEventStream
from baselith.core.events.types import Event


@pytest.fixture
async def pair():
    p = Pair()
    yield p
    await p.stop()


async def test_stop_then_start_resumes_without_loss(pair):
    seen_b, _ = _recorder(pair.bus_b, "a.out")
    await pair.a.start()
    await pair.b.start()

    await pair.bus_a.emit("a.out", {"n": 1})
    await _until(lambda: len(seen_b) == 1)

    await pair.b.stop(timeout=2)
    assert pair.b.status()["running"] is False
    await pair.bus_a.emit("a.out", {"n": 2})
    await pair.bus_a.emit("a.out", {"n": 3})
    await _until(lambda: pair.a.status()["forwarded"] == 3)
    await asyncio.sleep(0.1)
    assert seen_b == [{"n": 1}]

    await pair.b.start()
    await _until(lambda: len(seen_b) == 3)
    assert seen_b == [{"n": 1}, {"n": 2}, {"n": 3}]


async def test_entries_queued_at_stop_are_sent_after_start(monkeypatch):
    monkeypatch.setattr(routed, "_RETRY_DELAY_S", 0.05)
    hung = HungStream()
    p = Pair(s1=hung, append_timeout=0.1)
    seen_b, _ = _recorder(p.bus_b, "a.out")
    try:
        await p.b.start()
        await p.a.start()
        await p.bus_a.emit("a.out", {"n": 1})
        await _until(lambda: p.a.healthy is False, timeout=1)

        await p.a.stop(timeout=2)
        assert p.a.status()["queued"] == 1
        # A stopped bridge no longer forwards what its bus emits.
        await p.bus_a.emit("a.out", {"n": 2})
        assert p.a.status()["queued"] == 1

        hung.hang = False
        await p.a.start()
        await _until(lambda: len(seen_b) == 1)
        assert seen_b == [{"n": 1}]
    finally:
        await p.stop()


async def test_the_inbound_stream_is_trimmed_every_256_records():
    trims: list[int] = []

    class Trimmable(InMemoryEventStream):
        async def trim(self):
            trims.append(1)
            return 0

    inbound = Trimmable()
    bridge = RoutedEventBridge(
        name="t",
        outbound=InMemoryEventStream(),
        inbound=inbound,
        publish_topics={"t.out"},
        accept_topics={"t.in"},
        group="g1",
        peer_group="g2",
        bus=EventBus(),
        block_ms=20,
    )
    await bridge.start()
    try:
        for n in range(256 + 10):
            # Rejected records count too: they grow the stream like any other.
            name = "t.in" if n % 2 else "t.forged"
            await inbound.append(Event(name=name, data={}))
        await _until(
            lambda: bridge.status()["consumed"] + bridge.status()["rejected"] == 266
        )
    finally:
        await bridge.stop(timeout=2)
    assert trims == [1]


async def test_registry_round_trip():
    bridge = RoutedEventBridge(
        name="registry-test",
        outbound=InMemoryEventStream(),
        inbound=InMemoryEventStream(),
        publish_topics={"r.out"},
        accept_topics={"r.in"},
        group="g1",
        peer_group="g2",
        bus=EventBus(),
    )
    register_routed_bridge(bridge)
    try:
        assert get_routed_bridge("registry-test") is bridge
    finally:
        unregister_routed_bridge("registry-test")
    assert get_routed_bridge("registry-test") is None
    unregister_routed_bridge("registry-test")  # a second unregister is a no-op


async def test_a_failed_start_is_undone_and_a_retry_forwards_once():
    bus = EventBus()
    outbound = InMemoryEventStream()
    # Call 1 is start()'s own; call 2 is the consumer's, after the forwarders
    # are subscribed and the writer exists.
    inbound = FlakyGroups(fail_on={2})
    bridge = RoutedEventBridge(
        name="retry",
        outbound=outbound,
        inbound=inbound,
        publish_topics={"r.out"},
        accept_topics={"r.in"},
        group="g1",
        peer_group="g2",
        bus=bus,
        block_ms=20,
    )
    with pytest.raises(ConnectionError):
        await bridge.start()
    assert bridge.status()["running"] is False
    assert _writers("retry") == []
    await bus.emit("r.out", {"n": 0})
    assert bridge.status()["queued"] == 0

    await bridge.start()
    try:
        await bus.emit("r.out", {"n": 1})
        await _until(lambda: bridge.status()["forwarded"] == 1)
        await asyncio.sleep(0.1)
        assert bridge.status()["forwarded"] == 1
        assert (await outbound.group_info("g2"))["length"] == 1
    finally:
        await bridge.stop(timeout=2)


async def test_two_concurrent_starts_start_one_writer():
    bus = EventBus()
    outbound = InMemoryEventStream()
    bridge = RoutedEventBridge(
        name="twice",
        outbound=outbound,
        inbound=FlakyGroups(),
        publish_topics={"t.out"},
        accept_topics={"t.in"},
        group="g1",
        peer_group="g2",
        bus=bus,
        block_ms=20,
    )
    await asyncio.gather(bridge.start(), bridge.start())
    try:
        assert len(_writers("twice")) == 1
        await bus.emit("t.out", {})
        await _until(lambda: bridge.status()["forwarded"] == 1)
        await asyncio.sleep(0.1)
        assert (await outbound.group_info("g2"))["length"] == 1
    finally:
        await bridge.stop(timeout=2)
