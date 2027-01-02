"""Cancel across replicas: the Redis bridge's control channel.

A cancel for a run executing on another replica is published on
``control:run:<run_id>``. Every replica hears it; only the one that has the run
registered acts, on that run alone, and says so on ``control:ack:<id>``. Failures
are fail-closed for the caller (a cancel nobody confirmed is reported as such) and
fail-quiet for the listener (a malformed message never stops it).
"""

from __future__ import annotations

import asyncio
import json

import pytest

from baselith.core.orchestration import run_control_channel
from baselith.core.orchestration.run_control import get_run_control, reset_run_control
from baselith.core.orchestration.run_control_channel import (
    RUN_ACK_CHANNEL_PREFIX,
    RUN_STOPS_CHANNEL,
)
from baselith.core.orchestration.run_events import (
    EventType,
    publish_run_event,
    reset_run_event_stream,
    set_run_event_broadcaster,
)
from baselith.core.orchestration.run_events_bridge import (
    RUN_CONTROL_CHANNEL_PREFIX,
    RUN_EVENTS_CHANNEL_PREFIX,
    RedisRunEventsBridge,
    get_active_bridge,
)
from tests.unit.core.orchestration._fake_run_redis import FakePipeline

pytestmark = [pytest.mark.unit]


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setattr(run_control_channel, "ACK_TIMEOUT_SECONDS", 0.3)
    reset_run_control()
    reset_run_event_stream()
    set_run_event_broadcaster(None)
    yield
    set_run_event_broadcaster(None)
    reset_run_event_stream()
    reset_run_control()


class _FakePubSub:
    def __init__(self, queue: asyncio.Queue) -> None:
        self._queue = queue
        self.patterns: list[str] = []

    async def psubscribe(self, *patterns: str) -> None:
        self.patterns.extend(patterns)

    async def get_message(self, *, ignore_subscribe_messages=False, timeout=0.0):
        try:
            return await asyncio.wait_for(self._queue.get(), timeout=timeout)
        except TimeoutError:
            return None

    async def aclose(self) -> None:
        return None


class _FakeRedis:
    """Publish routes into the pubsub queue (a single-process double)."""

    def __init__(self, receivers: int = 1, fail: bool = False) -> None:
        self.queue: asyncio.Queue = asyncio.Queue()
        self.published: list[tuple[str, str]] = []
        self.pubsubs: list[_FakePubSub] = []
        self._receivers = receivers
        self._fail = fail

    async def publish(self, channel: str, payload: str) -> int:
        if self._fail:
            raise ConnectionError("redis down")
        self.published.append((channel, payload))
        await self.queue.put({"type": "pmessage", "channel": channel, "data": payload})
        return self._receivers

    def pipeline(self, transaction: bool = True) -> FakePipeline:
        return FakePipeline(self)

    def pubsub(self) -> _FakePubSub:
        pubsub = _FakePubSub(self.queue)
        self.pubsubs.append(pubsub)
        return pubsub


class _Manager:
    def __init__(self, run_id: str) -> None:
        self.run_id = run_id
        self.owner = None
        self.checkpoint = type("_Cp", (), {"status": "running", "tenant_id": None})()


async def _executor(run_id: str, ready: asyncio.Event) -> None:
    get_run_control().attach(_Manager(run_id))
    ready.set()
    await asyncio.Event().wait()


async def test_a_published_cancel_stops_the_run_registered_here() -> None:
    fake = _FakeRedis()
    bridge = RedisRunEventsBridge(publisher=fake, subscriber=fake)
    await bridge.start()
    try:
        ready = asyncio.Event()
        task = asyncio.ensure_future(_executor("run-1", ready))
        await ready.wait()

        assert await bridge.publish_cancel("run-1", "from another replica") is True
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=2)
    finally:
        await bridge.stop()

    channel, payload = fake.published[0]
    assert channel == f"{RUN_CONTROL_CHANNEL_PREFIX}run-1"
    message = json.loads(payload)
    ack = message.pop("ack")
    assert message == {"op": "cancel", "reason": "from another replica"}
    channel, payload = fake.published[1]
    assert channel == f"{RUN_ACK_CHANNEL_PREFIX}{ack}"
    assert json.loads(payload) == {"outcome": "signalled"}
    # One subscription carries every channel.
    assert set(fake.pubsubs[0].patterns) == {
        f"{RUN_EVENTS_CHANNEL_PREFIX}*",
        f"{RUN_CONTROL_CHANNEL_PREFIX}*",
        RUN_STOPS_CHANNEL,
        f"{RUN_ACK_CHANNEL_PREFIX}*",
    }


async def test_a_cancel_for_a_run_that_is_not_here_does_nothing() -> None:
    fake = _FakeRedis()
    bridge = RedisRunEventsBridge(publisher=fake, subscriber=fake)
    await bridge.start()
    try:
        ready = asyncio.Event()
        task = asyncio.ensure_future(_executor("run-here", ready))
        await ready.wait()

        # This process heard it, and hearing is not executing: no confirmation.
        assert await bridge.publish_cancel("run-elsewhere") is False
        assert not task.cancelled() and not task.done()
        assert get_run_control().cancel_requested("run-here") is False
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        await bridge.stop()


@pytest.mark.parametrize(
    "payload",
    ["not json", json.dumps(["list"]), json.dumps({"op": "restart"})],
    ids=["malformed", "wrong-shape", "unknown-op"],
)
async def test_a_malformed_or_foreign_message_is_ignored(payload: str) -> None:
    fake = _FakeRedis()
    bridge = RedisRunEventsBridge(publisher=fake, subscriber=fake)
    await bridge.start()
    try:
        ready = asyncio.Event()
        task = asyncio.ensure_future(_executor("run-2", ready))
        await ready.wait()

        await fake.queue.put(
            {
                "type": "pmessage",
                "channel": f"{RUN_CONTROL_CHANNEL_PREFIX}run-2",
                "data": payload,
            }
        )
        await asyncio.sleep(0.2)
        assert not task.done()
        # …and the listener survived it.
        await bridge.publish_cancel("run-2")
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=2)
    finally:
        await bridge.stop()


async def test_publish_reports_a_message_that_reached_nobody() -> None:
    assert (
        await RedisRunEventsBridge(
            publisher=_FakeRedis(receivers=0), subscriber=_FakeRedis()
        ).publish_cancel("r")
        is False
    )
    assert (
        await RedisRunEventsBridge(
            publisher=_FakeRedis(fail=True), subscriber=_FakeRedis()
        ).publish_cancel("r")
        is False
    )
    assert (
        await RedisRunEventsBridge(subscriber=_FakeRedis()).publish_cancel("r") is False
    )


async def test_a_run_that_had_already_ended_is_not_reported_as_cancelled() -> None:
    fake = _FakeRedis()
    bridge = RedisRunEventsBridge(publisher=fake, subscriber=fake)
    await bridge.start()
    manager = _Manager("run-3")
    manager.checkpoint.status = "completed"
    try:
        get_run_control().attach(manager)
        assert await bridge.publish_cancel("run-3") is False
    finally:
        await bridge.stop()


async def test_stopping_sends_what_was_still_queued() -> None:
    """A job's process leaves right after its run: the outcome must leave first."""

    class _Slow(_FakeRedis):
        async def publish(self, channel: str, payload: str) -> int:
            await asyncio.sleep(0.05)
            return await super().publish(channel, payload)

    fake = _Slow()
    bridge = RedisRunEventsBridge(publisher=fake, subscriber=fake)
    await bridge.start()
    publish_run_event("run-4", EventType.RESPONSE_FINAL, {"response": "done"})
    await bridge.stop(drain_timeout=1.0)
    assert [channel for channel, _ in fake.published] == [
        f"{RUN_EVENTS_CHANNEL_PREFIX}run-4"
    ]


async def test_the_active_bridge_is_discoverable_while_started() -> None:
    fake = _FakeRedis()
    bridge = RedisRunEventsBridge(publisher=fake, subscriber=fake)
    assert get_active_bridge() is None
    await bridge.start()
    assert get_active_bridge() is bridge
    await bridge.stop()
    assert get_active_bridge() is None
