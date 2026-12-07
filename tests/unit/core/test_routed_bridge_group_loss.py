"""Two routed bridges survive the loss of a consumer group, and say so.

The failure this guards against was silent: after the stream store lost its
groups (a Redis restart without its data), both readers failed on every read
while ``healthy`` stayed ``True``, and nothing was delivered until a process
restart. Here a real pair of :class:`RoutedEventBridge` over
:class:`InMemoryEventStream` has one side's group dropped while running.
"""

from __future__ import annotations

import asyncio
import logging
import time

import pytest
from routed_bridge_test_utils import Pair
from routed_bridge_test_utils import recorder as _recorder
from routed_bridge_test_utils import until as _until

from baselith.core.events.stream import InMemoryEventStream


class _GroupComesBackLate(InMemoryEventStream):
    """``ensure_group`` fails ``failures`` times after the group is dropped."""

    def __init__(self) -> None:
        super().__init__()
        self.failures = 0
        self.ensure_calls = 0

    async def ensure_group(self, group: str) -> None:
        self.ensure_calls += 1
        if self.failures:
            self.failures -= 1
            raise ConnectionError("not yet")
        await super().ensure_group(group)


class _ReadFails(InMemoryEventStream):
    """``reclaim`` raises a transport error ``failures`` times."""

    def __init__(self) -> None:
        super().__init__()
        self.failures = 0

    async def reclaim(self, group, consumer, *, min_idle_ms=60_000, count=16):
        if self.failures:
            self.failures -= 1
            await asyncio.sleep(0.005)
            raise ConnectionError("redis went away")
        return await super().reclaim(
            group, consumer, min_idle_ms=min_idle_ms, count=count
        )


async def _sample_health(bridge, until_recovered: asyncio.Event) -> list[bool]:
    samples: list[bool] = []
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline and not until_recovered.is_set():
        samples.append(bridge.healthy)
        await asyncio.sleep(0.001)
    samples.append(bridge.healthy)
    return samples


def _warnings(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [
        r
        for r in caplog.records
        if r.name == "baselith.core.events.durable" and r.levelno == logging.WARNING
    ]


async def test_a_dropped_group_is_re_created_and_delivery_resumes(caplog):
    s1 = _GroupComesBackLate()
    pair = Pair(s1=s1)
    seen_b, _ = _recorder(pair.bus_b, "a.out")
    try:
        await pair.a.start()
        await pair.b.start()
        await pair.bus_a.emit("a.out", {"n": 1})
        await _until(lambda: seen_b == [{"n": 1}])
        assert pair.b.healthy is True

        recovered = asyncio.Event()
        s1.failures = 5  # the group cannot be re-created for a few rounds
        with caplog.at_level(logging.DEBUG, logger="baselith.core.events.durable"):
            await s1.drop_group("gb")  # B's group on the stream it reads
            sampler = asyncio.create_task(_sample_health(pair.b, recovered))
            await _until(
                lambda: (
                    pair.b._consumer_bridge.stats.extra.get("group_recreated") == 1
                    and pair.b.healthy
                ),
                timeout=3,
            )
            recovered.set()
            samples = await sampler

        assert False in samples, "healthy never turned false during the outage"
        assert samples[-1] is True
        status = pair.b.status()
        assert status["running"] is True
        assert status["last_consume_error"] == "StreamGroupMissingError"
        assert status["failed"] >= 6
        # Once per outage, not per retry: the lost group, and the first of the
        # five failed re-creations with its cause.
        warnings = [r.message for r in _warnings(caplog)]
        assert len(warnings) == 2, warnings
        assert "'gb' is missing from the stream" in warnings[0]
        assert "'gb' failed (ConnectionError)" in warnings[1]

        # Delivery resumes on the re-created group.
        await pair.bus_a.emit("a.out", {"n": 2})
        await _until(lambda: seen_b == [{"n": 1}, {"n": 2}])
        assert pair.b.healthy is True
        # The other direction and the other side were never affected.
        assert pair.a.healthy is True
    finally:
        await pair.stop()


async def test_a_second_outage_warns_again(caplog):
    s1 = InMemoryEventStream()
    pair = Pair(s1=s1)
    try:
        await pair.a.start()
        await pair.b.start()
        extra = pair.b._consumer_bridge.stats.extra
        with caplog.at_level(logging.DEBUG, logger="baselith.core.events.durable"):
            for outage in (1, 2):
                await s1.drop_group("gb")
                await _until(
                    lambda o=outage: (
                        extra.get("group_recreated") == o and pair.b.healthy
                    )
                )
        assert len(_warnings(caplog)) == 2
    finally:
        await pair.stop()


async def test_a_transport_error_turns_health_false_without_creating_a_group():
    s1 = _ReadFails()
    pair = Pair(s1=s1)
    try:
        await pair.a.start()
        await pair.b.start()
        recovered = asyncio.Event()
        s1.failures = 4
        sampler = asyncio.create_task(_sample_health(pair.b, recovered))
        await _until(lambda: s1.failures == 0 and pair.b.healthy, timeout=3)
        recovered.set()
        samples = await sampler

        assert False in samples
        assert samples[-1] is True
        # Never re-created (the Redis-level count is in
        # test_event_stream_group_loss.py).
        assert "group_recreated" not in pair.b._consumer_bridge.stats.extra
        assert pair.b.status()["last_consume_error"] == "ConnectionError"
    finally:
        await pair.stop()


async def test_the_writer_needs_no_peer_group_to_append(caplog):
    # Appending never depends on a group: with the peer's group gone, the
    # writer still forwards and stays healthy. The peer's own consumer is what
    # re-creates its group.
    s1 = InMemoryEventStream()
    pair = Pair(s1=s1)
    try:
        await pair.a.start()
        await s1.drop_group("gb")  # the peer (B) is not running
        await pair.bus_a.emit("a.out", {"n": 1})
        await _until(lambda: pair.a.status()["forwarded"] == 1)
        assert pair.a.healthy is True
        assert (await s1.group_info("gb"))["lag"] is None
    finally:
        await pair.stop()
