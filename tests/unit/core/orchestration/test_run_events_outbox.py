"""What waits for a slow Redis is bounded, and a client can tell what it lost."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from prometheus_client import REGISTRY

from baselith.core.api.events import AgentEvent, EventType
from baselith.core.orchestration.run_event_log import RunEventLog, RunReplay
from baselith.core.orchestration.run_events import (
    get_run_event_stream,
    publish_run_event,
    reset_run_event_stream,
    set_run_event_broadcaster,
)
from baselith.core.orchestration.run_events_bridge import RedisRunEventsBridge
from baselith.core.orchestration.run_events_outbox import OUTBOX_LIMIT, RunEventOutbox
from tests.unit.core.orchestration._fake_run_redis import FakePipeline, FakeRunRedis

pytestmark = [pytest.mark.unit]


@pytest.fixture(autouse=True)
def _clean():
    reset_run_event_stream()
    set_run_event_broadcaster(None)
    yield
    set_run_event_broadcaster(None)
    reset_run_event_stream()


class _BlockedPipeline(FakePipeline):
    async def execute(self, raise_on_error: bool = True) -> list[Any]:
        await self._redis.open.wait()
        return await super().execute(raise_on_error)


class _PausedRedis(FakeRunRedis):
    """Accepts a pipeline and answers it only once :attr:`open` is set."""

    def __init__(self) -> None:
        super().__init__()
        self.open = asyncio.Event()

    def pipeline(self, transaction: bool = True) -> FakePipeline:
        return _BlockedPipeline(self)


def _metric(name: str, **labels: str) -> float:
    return REGISTRY.get_sample_value(f"baselith_run_events_bridge_{name}", labels) or 0


def _dropped(reason: str) -> float:
    return _metric("dropped_total", reason=reason)


def _step(n: int = 0) -> AgentEvent:
    return AgentEvent(type=EventType.TOOL_CALL, data={"cursor": n})


def _end(kind: EventType = EventType.RESPONSE_FINAL) -> AgentEvent:
    return AgentEvent(type=kind, data={"response": "done"})


def _brief(batch: list[tuple[str, AgentEvent]]) -> list[tuple[Any, ...]]:
    return [
        (
            run,
            event.data.get("cursor", event.type.value),
            event.data.get("missed_events"),
        )
        for run, event in batch
    ]


# -- the outbox ------------------------------------------------------------


def test_the_oldest_progress_goes_first_and_the_next_event_says_so() -> None:
    before = _dropped("outbox_full")
    outbox = RunEventOutbox(limit=3)
    outbox.add("a", _step(0))
    outbox.add("a", _step(1))
    outbox.add("b", _step(0))
    for n in (2, 3):
        assert outbox.add("a", _step(n)) is None

    assert len(outbox) == 3
    assert _dropped("outbox_full") == before + 2
    # "b" lost nothing, and "a" is told once, at the place of the gap.
    assert _brief(outbox.take(10)) == [("b", 0, None), ("a", 2, 2), ("a", 3, None)]


@pytest.mark.parametrize(
    "kind", [EventType.RESPONSE_FINAL, EventType.ERROR, EventType.HUMAN_REQUEST]
)
def test_an_outcome_outlives_the_progress_behind_it(kind) -> None:
    outbox = RunEventOutbox(limit=2)
    outbox.add("a", _end(kind))
    for n in range(5):
        outbox.add("b", _step(n))
    assert _brief(outbox.take(10)) == [("a", kind.value, None), ("b", 4, 4)]


def test_with_only_outcomes_left_progress_is_refused_and_an_outcome_handed_back() -> (
    None
):
    before = _dropped("outcome_displaced")
    outbox = RunEventOutbox(limit=2)
    outbox.add("a", _end())
    outbox.add("b", _end())

    assert outbox.add("c", _step()) is None
    displaced = outbox.add("c", _end())

    assert displaced is not None and displaced[0] == "a"
    assert _dropped("outcome_displaced") == before + 1
    assert _brief(outbox.take(10)) == [("b", "final", None), ("c", "final", 1)]


def test_what_was_lost_is_not_remembered_without_end() -> None:
    outbox = RunEventOutbox(limit=4)
    for n in range(100):
        outbox.add(f"run-{n}", _step())
    assert len(outbox) == 4
    assert len(outbox._missed) <= 4


def test_events_left_at_the_end_are_counted() -> None:
    before = _dropped("shutdown")
    outbox = RunEventOutbox(limit=4)
    outbox.add("a", _step())
    outbox.add("a", _end())
    assert _metric("outbox_events") == 2
    outbox.close()
    assert _dropped("shutdown") == before + 2
    assert _metric("outbox_events") == 0


# -- the bridge in front of a Redis that does not answer ---------------------


async def test_a_blocked_redis_does_not_grow_the_outbox() -> None:
    redis = _PausedRedis()
    bridge = RedisRunEventsBridge(redis, redis, log_ttl_seconds=60)
    await bridge.start()
    published = OUTBOX_LIMIT * 2
    try:
        async with get_run_event_stream().subscribe("r", max_queue=10_000) as feed:
            for n in range(published):
                publish_run_event("r", EventType.TOOL_CALL, {"cursor": n})
                if n == 0:
                    await asyncio.sleep(0.01)  # the sender is now waiting on Redis
            publish_run_event("r", EventType.RESPONSE_FINAL, {"response": "done"})
            assert len(bridge._outbox) == OUTBOX_LIMIT
            assert _metric("outbox_events") == OUTBOX_LIMIT

            redis.open.set()
            received = []
            while not received or received[-1].type is not EventType.RESPONSE_FINAL:
                received.append(await asyncio.wait_for(feed.__anext__(), 5))
    finally:
        await bridge.stop()

    steps = [event.data["cursor"] for event in received[:-1]]
    gaps = [e.data["missed_events"] for e in received if "missed_events" in e.data]
    assert steps == sorted(steps)
    # One gap, and its size accounts for everything that did not arrive.
    assert len(gaps) == 1
    assert len(steps) + gaps[0] == published


async def test_a_displaced_outcome_reaches_the_followers_of_this_process() -> None:
    redis = _PausedRedis()
    bridge = RedisRunEventsBridge(redis, redis)
    bridge._outbox = RunEventOutbox(limit=1)
    await bridge.start()
    try:
        async with get_run_event_stream().subscribe("a") as feed:
            publish_run_event("a", EventType.RESPONSE_FINAL, {"response": "x"})
            publish_run_event("b", EventType.RESPONSE_FINAL, {"response": "y"})
            event = await asyncio.wait_for(feed.__anext__(), 2)
        assert event.data["response"] == "x"
    finally:
        await bridge.stop()


async def test_the_connection_state_follows_the_sends() -> None:
    redis = FakeRunRedis()
    bridge = RedisRunEventsBridge(redis, redis)
    redis.refuse["publish"] = ConnectionError("down")
    assert await bridge._send([("r", _step())])
    assert _metric("connected", direction="publish") == 0
    redis.refuse.clear()
    assert await bridge._send([("r", _step())]) == []
    assert _metric("connected", direction="publish") == 1


# -- the log ----------------------------------------------------------------


async def test_a_late_client_learns_of_the_loss_from_the_log() -> None:
    """The outcome is rebuilt from the checkpoint, which knows of no loss."""
    redis = FakeRunRedis()
    log = RunEventLog(redis, 60)
    lost = _end().model_copy(
        update={"data": {"run_id": "r", "response": "SECRET", "missed_events": 7}}
    )
    async with redis.pipeline(transaction=False) as pipe:
        log.append(pipe, "r", lost)
        await pipe.execute()
    replay = RunReplay(log, "r")
    await replay.missed()

    rebuilt = AgentEvent(type=EventType.RESPONSE_FINAL, data={"response": "done"})
    shown = replay.identified(rebuilt)

    assert "SECRET" not in str(redis.streams)
    assert shown.id == lost.id
    assert shown.data == {"response": "done", "missed_events": 7}
