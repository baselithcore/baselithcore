"""Two processes' buses joined by two streams, one per direction.

Two failures get most of the attention, because both are silent in production:
a record whose name the receiving side never agreed to accept must not reach
its bus (the stream has no sender authentication, so the accept list is the
trust boundary), and a stream that hangs must never hold up the ``emit`` that
fed the forwarder.
"""

import asyncio
import time

import pytest
from routed_bridge_test_utils import HungStream, Pair
from routed_bridge_test_utils import recorder as _recorder
from routed_bridge_test_utils import until as _until

from baselith.core.events import routed
from baselith.core.events.bus import EventBus
from baselith.core.events.routed import RoutedEventBridge
from baselith.core.events.stream import InMemoryEventStream
from baselith.core.events.types import Event


@pytest.fixture
async def pair():
    p = Pair()
    yield p
    await p.stop()


async def test_an_event_crosses_once_and_only_in_its_direction(pair):
    seen_b, arrived_b = _recorder(pair.bus_b, "a.out")
    seen_a, _ = _recorder(pair.bus_a, "a.out")
    await pair.a.start()
    await pair.b.start()

    await pair.bus_a.emit("a.out", {"n": 1})
    await asyncio.wait_for(arrived_b.wait(), timeout=2)
    await asyncio.sleep(0.1)  # room for a duplicate to show up

    assert seen_b == [{"n": 1}]
    assert seen_a == [{"n": 1}]
    assert (await pair.s2.group_info("ga"))["length"] == 0
    assert pair.a.status()["forwarded"] == 1
    assert pair.b.status()["consumed"] == 1
    assert pair.b.status()["acknowledged"] == 1


async def test_a_topic_outside_the_publish_set_stays_local(pair):
    seen_b, _ = _recorder(pair.bus_b, "a.private")
    seen_a, _ = _recorder(pair.bus_a, "a.private")
    await pair.a.start()
    await pair.b.start()

    await pair.bus_a.emit("a.private", {"n": 1})
    await asyncio.sleep(0.1)

    assert seen_a == [{"n": 1}]
    assert seen_b == []
    assert (await pair.s1.group_info("gb"))["length"] == 0
    assert pair.a.status()["queued"] == 0


async def test_overlapping_publish_and_accept_is_refused():
    with pytest.raises(ValueError, match="x.both"):
        RoutedEventBridge(
            name="loop",
            outbound=InMemoryEventStream(),
            inbound=InMemoryEventStream(),
            publish_topics={"x.out", "x.both"},
            accept_topics={"x.in", "x.both"},
            group="g1",
            peer_group="g2",
            bus=EventBus(),
        )


async def test_a_forged_topic_is_dropped_and_counted(pair):
    forged, _ = _recorder(pair.bus_b, "auth.user.created")
    everything: list[dict] = []
    pair.bus_b.subscribe("*", lambda data: everything.append(data))
    await pair.b.start()

    await pair.s1.append(Event(name="auth.user.created", data={}))
    await _until(lambda: pair.b.status()["rejected"] == 1)

    assert forged == []
    assert everything == []
    assert pair.b.status()["consumed"] == 0
    assert (await pair.s1.group_info("gb"))["pending"] == 0


async def test_an_oversized_record_is_dropped_and_counted():
    p = Pair(b_kwargs={"max_record_bytes": 64})
    seen_b, _ = _recorder(p.bus_b, "a.out")
    try:
        await p.b.start()
        await p.s1.append(Event(name="a.out", data={"blob": "x" * 100}))
        await p.s1.append(Event(name="a.out", data={"small": 1}))
        await _until(lambda: p.b.status()["consumed"] == 1)

        assert seen_b == [{"small": 1}]
        assert p.b.status()["rejected"] == 1
        assert (await p.s1.group_info("gb"))["pending"] == 0
    finally:
        await p.stop()


async def test_events_published_before_the_peer_starts_are_delivered(pair):
    seen_b, arrived_b = _recorder(pair.bus_b, "a.out")
    await pair.a.start()

    await pair.bus_a.emit("a.out", {"early": True})
    await _until(lambda: pair.a.status()["forwarded"] == 1)
    await pair.b.start()

    await asyncio.wait_for(arrived_b.wait(), timeout=2)
    assert seen_b == [{"early": True}]


async def test_a_hung_stream_never_blocks_emit():
    hung = HungStream()
    p = Pair(s1=hung, append_timeout=0.1)
    try:
        await p.a.start()
        assert p.a.healthy is True

        started = time.monotonic()
        await p.bus_a.emit("a.out", {})
        assert time.monotonic() - started < 0.1

        await _until(lambda: p.a.healthy is False, timeout=1)
        status = p.a.status()
        assert status["healthy"] is False
        assert status["queued"] == 1
        assert status["last_forward_error"] == "TimeoutError"
        assert status["forwarded"] == 0
    finally:
        await p.stop()


async def test_a_full_queue_drops_the_oldest_and_counts_it(monkeypatch):
    monkeypatch.setattr(routed, "_RETRY_DELAY_S", 0.05)
    hung = HungStream()
    p = Pair(s1=hung, append_timeout=0.1, queue_size=2)
    seen_b, _ = _recorder(p.bus_b, "a.out")
    try:
        await p.b.start()
        await p.a.start()
        for n in range(3):
            await p.bus_a.emit("a.out", {"n": n})

        assert p.a.status()["dropped"] == 1
        assert p.a.status()["queued"] == 2

        hung.hang = False
        await _until(lambda: len(seen_b) == 2)
        await asyncio.sleep(0.1)

        assert seen_b == [{"n": 1}, {"n": 2}]
        status = p.a.status()
        assert status["forwarded"] == 2
        assert status["queued"] == 0
        assert status["healthy"] is True
        assert status["last_forward_error"] is None
    finally:
        await p.stop()


async def test_a_handler_may_reply_in_the_other_direction(pair):
    async def answer(data):
        await pair.bus_b.emit("b.out", {"reply_to": data["n"]})

    pair.bus_b.subscribe("a.out", answer)
    replies, replied = _recorder(pair.bus_a, "b.out")
    await pair.a.start()
    await pair.b.start()

    await pair.bus_a.emit("a.out", {"n": 7})
    await asyncio.wait_for(replied.wait(), timeout=2)

    # The counter moves once the handlers have returned, just after the signal.
    await _until(lambda: pair.a.status()["consumed"] == 1)
    assert replies == [{"reply_to": 7}]
    assert pair.b.status()["forwarded"] == 1


async def test_the_tenant_is_captured_when_the_event_is_emitted(pair):
    from baselith.core.context import (
        get_tenant_or_default,
        reset_tenant_context,
        set_tenant_context,
    )

    tenants: list[str] = []
    pair.bus_b.subscribe("a.out", lambda data: tenants.append(get_tenant_or_default()))
    await pair.a.start()
    await pair.b.start()

    token = set_tenant_context("acme")
    try:
        await pair.bus_a.emit("a.out", {})
    finally:
        reset_tenant_context(token)
    await _until(lambda: tenants == ["acme"])


async def test_status_has_exactly_the_documented_keys(pair):
    status = pair.a.status()
    assert set(status) == {
        "name",
        "running",
        "healthy",
        "publish_topics",
        "accept_topics",
        "forwarded",
        "dropped",
        "queued",
        "last_forwarded_id",
        "last_forward_error",
        "consumed",
        "acknowledged",
        "failed",
        "reclaimed",
        "rejected",
        "duplicates_skipped",
        "last_consumed_id",
        "last_consumed_at",
        "last_consume_error",
    }
    assert status["name"] == "a"
    assert status["running"] is False
    assert status["healthy"] is False
    assert status["publish_topics"] == ["a.out"]
    assert status["accept_topics"] == ["b.out"]
    assert status["last_consumed_at"] is None

    await pair.a.start()
    await pair.b.start()
    await pair.bus_b.emit("b.out", {})
    await _until(lambda: pair.a.status()["consumed"] == 1)
    status = pair.a.status()
    assert status["running"] is True and status["healthy"] is True
    assert isinstance(status["last_consumed_at"], float)
    assert status["last_consumed_id"]


async def test_stream_status_reports_both_directions(pair):
    await pair.a.start()
    await pair.bus_a.emit("a.out", {})
    await _until(lambda: pair.a.status()["forwarded"] == 1)

    info = await pair.a.stream_status()
    # Outbound is read for the peer's group: one record waiting for B.
    assert info["outbound"] == {
        "length": 1,
        "pending": 0,
        "lag": 1,
        "last_delivered_id": None,
    }
    assert info["inbound"]["length"] == 0
    assert info["inbound"]["pending"] == 0


async def test_stream_status_turns_a_failure_into_its_name():
    class Broken(InMemoryEventStream):
        async def group_info(self, group):
            raise ConnectionError("redis went away")

    class Plain:
        """A stream without the optional ``group_info`` diagnostic."""

    bridge = RoutedEventBridge(
        name="x",
        outbound=Broken(),
        inbound=Plain(),  # type: ignore[arg-type]
        publish_topics={"x.out"},
        accept_topics={"x.in"},
        group="g1",
        peer_group="g2",
        bus=EventBus(),
    )
    assert await bridge.stream_status() == {
        "outbound": {"error": "ConnectionError"},
        "inbound": {"error": "unsupported"},
    }
