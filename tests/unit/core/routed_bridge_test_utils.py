"""Shared helpers for the routed event bridge tests: two bridges, slow streams."""

import asyncio
import time

from baselith.core.events.bus import EventBus
from baselith.core.events.routed import RoutedEventBridge
from baselith.core.events.stream import InMemoryEventStream


class Pair:
    """Bus A publishes ``a.out`` on s1 and accepts ``b.out`` from s2; B mirrors."""

    def __init__(self, b_kwargs=None, **a_kwargs):
        self.bus_a = EventBus()
        self.bus_b = EventBus()
        self.s1 = a_kwargs.pop("s1", None) or InMemoryEventStream()
        self.s2 = InMemoryEventStream()
        self.a = RoutedEventBridge(
            name="a",
            outbound=self.s1,
            inbound=self.s2,
            publish_topics={"a.out"},
            accept_topics={"b.out"},
            group="ga",
            peer_group="gb",
            bus=self.bus_a,
            consumer="ca",
            block_ms=20,
            **a_kwargs,
        )
        self.b = RoutedEventBridge(
            name="b",
            outbound=self.s2,
            inbound=self.s1,
            publish_topics={"b.out"},
            accept_topics={"a.out"},
            group="gb",
            peer_group="ga",
            bus=self.bus_b,
            consumer="cb",
            block_ms=20,
            **(b_kwargs or {}),
        )

    async def stop(self):
        await self.a.stop(timeout=2)
        await self.b.stop(timeout=2)


def recorder(bus, name):
    """Subscribe a handler that records payloads and signals each arrival."""
    seen: list[dict] = []
    arrived = asyncio.Event()

    async def handle(data):
        # async, so the bus runs it on the loop: asyncio.Event is not
        # thread-safe and a sync handler runs in an executor thread.
        seen.append(data)
        arrived.set()

    bus.subscribe(name, handle)
    return seen, arrived


async def until(predicate, timeout=2.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("condition not reached in time")
        await asyncio.sleep(0.01)


class HungStream(InMemoryEventStream):
    """A stream whose appends hang until released, like a stalled Redis."""

    def __init__(self):
        super().__init__()
        self.hang = True

    async def append(self, event, *, tenant_id="default"):
        if self.hang:
            await asyncio.sleep(10)
        return await super().append(event, tenant_id=tenant_id)


class FlakyGroups(InMemoryEventStream):
    """``ensure_group`` fails on chosen calls and yields on every call."""

    def __init__(self, fail_on=()):
        super().__init__()
        self.calls = 0
        self.fail_on = set(fail_on)

    async def ensure_group(self, group):
        self.calls += 1
        await asyncio.sleep(0.01)
        if self.calls in self.fail_on:
            raise ConnectionError("redis went away")
        await super().ensure_group(group)


def writers(name):
    return [
        t
        for t in asyncio.all_tasks()
        if t.get_name() == f"routed-bridge-writer-{name}" and not t.done()
    ]
