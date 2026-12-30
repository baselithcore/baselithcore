"""The run-event log: what is kept, for how long, and what a feed gets back."""

from __future__ import annotations

import asyncio
import json
import logging

import pytest

from baselith.core.api.events import AgentEvent, EventType
from baselith.core.orchestration.run_event_log import (
    DEFAULT_LOG_TTL_SECONDS,
    MAX_LOGGED_EVENTS,
    RUN_EVENT_LOG_PREFIX,
    RunEventLog,
    RunReplay,
    configured_log_ttl,
)
from baselith.core.orchestration.run_events import (
    get_run_event_stream,
    publish_run_event,
    reset_run_event_stream,
    set_run_event_broadcaster,
)
from baselith.core.orchestration.run_events_bridge import (
    RedisRunEventsBridge,
    get_run_event_log,
)
from tests.unit.core.orchestration._fake_run_redis import FakeRunRedis

pytestmark = [pytest.mark.unit]

KEY = f"{RUN_EVENT_LOG_PREFIX}r"


@pytest.fixture(autouse=True)
def _clean():
    reset_run_event_stream()
    set_run_event_broadcaster(None)
    yield
    set_run_event_broadcaster(None)
    reset_run_event_stream()


@pytest.fixture
def redis() -> FakeRunRedis:
    return FakeRunRedis()


@pytest.fixture
async def bridge(redis):
    bridge = RedisRunEventsBridge(redis, redis, log_ttl_seconds=60)
    await bridge.start()
    yield bridge
    await bridge.stop()


def _event(kind: EventType = EventType.TOOL_CALL, **fields) -> AgentEvent:
    return AgentEvent(type=kind, data={"run_id": "r"}, **fields)


async def _record(redis: FakeRunRedis, *events: AgentEvent) -> RunEventLog:
    log = RunEventLog(redis, 60)
    async with redis.pipeline(transaction=False) as pipe:
        for event in events:
            log.append(pipe, "r", event)
        await pipe.execute()
    return log


async def _published(redis: FakeRunRedis, count: int) -> None:
    for _ in range(1000):
        if len(redis.published) >= count:
            return
        await asyncio.sleep(0.001)
    raise AssertionError(f"{len(redis.published)} of {count} published")


def _ids(events: list[AgentEvent]) -> list[str]:
    return [event.id for event in events]


# -- what is kept ----------------------------------------------------------


async def test_an_event_is_logged_before_it_is_published(redis, bridge) -> None:
    publish_run_event("r", EventType.TOOL_CALL, {"tool_name": "search"})
    await _published(redis, 1)

    assert redis.commands == ["xadd", "expire", "publish"]
    assert redis.ttl == {KEY: 60}
    stored = json.loads(redis.streams[KEY][0][1]["event"])
    live = json.loads(redis.published[0][1])
    assert stored == live


@pytest.mark.parametrize(
    ("kind", "data"),
    [
        (EventType.RESPONSE_FINAL, {"intent": "i", "response": "SECRET"}),
        (EventType.ERROR, {"error": "SECRET"}),
        (EventType.HUMAN_REQUEST, {"tool_name": "SECRET"}),
    ],
)
async def test_an_outcome_leaves_a_marker_without_its_text(
    redis, bridge, kind, data
) -> None:
    publish_run_event("r", kind, data, content="SECRET")
    await _published(redis, 1)

    raw = redis.streams[KEY][0][1]["event"]
    assert "SECRET" not in raw
    assert json.loads(raw)["data"] == {"run_id": "r"}
    assert "SECRET" in redis.published[0][1]


async def test_streamed_text_is_never_logged(redis, bridge) -> None:
    publish_run_event("r", EventType.RESPONSE_CHUNK, content="part of the answer")
    await _published(redis, 1)
    assert redis.streams == {}


async def test_a_log_is_bounded(redis) -> None:
    await _record(redis, *(_event() for _ in range(MAX_LOGGED_EVENTS + 5)))
    assert len(redis.streams[KEY]) == MAX_LOGGED_EVENTS


async def test_no_ttl_means_no_log(redis) -> None:
    bridge = RedisRunEventsBridge(redis, redis)
    await bridge.start()
    try:
        assert get_run_event_log() is None
        publish_run_event("r", EventType.TOOL_CALL)
        await _published(redis, 1)
        assert redis.commands == ["publish"]
    finally:
        await bridge.stop()


async def test_the_log_is_gone_with_the_bridge(redis, bridge) -> None:
    assert get_run_event_log() is bridge.log is not None
    await bridge.stop()
    assert get_run_event_log() is None


@pytest.mark.parametrize(
    ("raw", "expected", "warns"),
    [
        (None, DEFAULT_LOG_TTL_SECONDS, False),
        ("  ", DEFAULT_LOG_TTL_SECONDS, False),
        ("0", 0, False),
        (" 3600 ", 3600, False),
        ("1d", DEFAULT_LOG_TTL_SECONDS, True),
        ("-5", DEFAULT_LOG_TTL_SECONDS, True),
    ],
)
def test_the_configured_ttl(monkeypatch, caplog, raw, expected, warns) -> None:
    name = "BASELITH_RUN_EVENTS_LOG_TTL_SECONDS"
    monkeypatch.delenv(name, raising=False)
    if raw is not None:
        monkeypatch.setenv(name, raw)
    logger = "baselith.core.orchestration.run_event_log"
    with caplog.at_level(logging.WARNING, logger=logger):
        assert configured_log_ttl() == expected
    assert (name in caplog.text) is warns


# -- the bridge's sender ---------------------------------------------------


async def test_events_keep_their_order_across_batches(redis, bridge) -> None:
    for n in range(150):
        publish_run_event("r", EventType.TOOL_CALL, {"cursor": n})
    await _published(redis, 150)

    sent = [json.loads(payload)["data"]["cursor"] for _, payload in redis.published]
    kept = [json.loads(row["event"])["data"]["cursor"] for _, row in redis.streams[KEY]]
    assert sent == kept == list(range(150))


async def test_a_refused_log_write_still_delivers_the_event(
    redis, bridge, caplog
) -> None:
    redis.refuse["xadd"] = RuntimeError("OOM command not allowed")
    async with get_run_event_stream().subscribe("r") as feed:
        publish_run_event("r", EventType.TOOL_CALL, {"tool_name": "a"})
        event = await asyncio.wait_for(anext(feed), 2)
    assert event.data["tool_name"] == "a"
    assert len(redis.published) == 1
    assert feed._queue.empty()  # once, not also re-injected locally
    assert "run_event_log_write_failed" in caplog.text


@pytest.mark.parametrize("error", [RuntimeError("NOPERM"), ConnectionError("down")])
async def test_a_refused_publish_is_delivered_here(redis, bridge, error) -> None:
    redis.refuse["publish"] = error
    async with get_run_event_stream().subscribe("r") as feed:
        publish_run_event("r", EventType.TOOL_CALL, {"cursor": 1})
        publish_run_event("r", EventType.TOOL_CALL, {"cursor": 2})
        got = [await asyncio.wait_for(anext(feed), 2) for _ in range(2)]
    assert [event.data["cursor"] for event in got] == [1, 2]


async def test_the_sender_wakes_up_again_after_it_went_idle(redis, bridge) -> None:
    for expected in (1, 2):
        publish_run_event("r", EventType.TOOL_CALL)
        await _published(redis, expected)
        await asyncio.sleep(0.01)
    assert len(redis.streams[KEY]) == 2


# -- what a feed gets back -------------------------------------------------


async def test_everything_is_missed_without_a_cursor(redis) -> None:
    a, b = _event(), _event()
    replay = RunReplay(await _record(redis, a, b), "r")
    assert _ids(await replay.missed()) == [a.id, b.id]
    assert await replay.missed() == []


async def test_a_cursor_resumes_after_the_event_it_names(redis) -> None:
    a, b, c = _event(), _event(), _event()
    replay = RunReplay(await _record(redis, a, b, c), "r", b.id)
    assert _ids(await replay.missed()) == [c.id]
    # What the client already held is not new when the live channel repeats it.
    assert [replay.fresh(event) for event in (a, b, c)] == [False] * 3


async def test_an_unknown_cursor_replays_everything(redis) -> None:
    a = _event()
    replay = RunReplay(await _record(redis, a), "r", "synthetic:r:awaiting_approval")
    assert _ids(await replay.missed()) == [a.id]


async def test_a_pause_is_a_place_to_resume_from_but_not_replayed(redis) -> None:
    before, pause, after = _event(), _event(EventType.HUMAN_REQUEST), _event()
    log = await _record(redis, before, pause, after)
    assert _ids(await RunReplay(log, "r").missed()) == [before.id, after.id]
    assert _ids(await RunReplay(log, "r", pause.id).missed()) == [after.id]


async def test_a_later_read_returns_only_what_was_not_sent_live(redis) -> None:
    a, live, lost = _event(), _event(), _event()
    replay = RunReplay(await _record(redis, a), "r")
    await replay.missed()
    assert replay.fresh(live)
    await _record(redis, live, lost)
    assert _ids(await replay.missed()) == [lost.id]


async def test_an_outcome_takes_the_id_of_its_last_marker(redis) -> None:
    first, second = _event(EventType.HUMAN_REQUEST), _event(EventType.HUMAN_REQUEST)
    replay = RunReplay(await _record(redis, first, second, _event()), "r")
    await replay.missed()
    paused = _event(EventType.HUMAN_REQUEST, id="synthetic:r:awaiting_approval")
    failed = _event(EventType.ERROR, id="synthetic:r:failed")
    assert replay.identified(paused).id == second.id
    assert replay.identified(failed) is failed


async def test_a_log_that_cannot_be_read_keeps_the_cursor_for_later(redis) -> None:
    a, b = _event(), _event()
    replay = RunReplay(await _record(redis, a, b), "r", a.id)
    redis.refuse["xrange"] = ConnectionError("down")
    assert await replay.missed() == []
    del redis.refuse["xrange"]
    assert _ids(await replay.missed()) == [b.id]


async def test_a_read_starts_after_the_position_it_is_given(redis) -> None:
    a, b = _event(), _event()
    log = await _record(redis, a, b)
    first, second = await log.read("r")
    assert [entry.event.id for entry in (first, second)] == [a.id, b.id]
    assert await log.read("r", first.position) == [second]
    assert await log.read("r", second.position) == []


async def test_a_malformed_entry_is_skipped(redis) -> None:
    a = _event()
    log = await _record(redis, a)
    await redis.xadd(KEY, {"event": "{not json"})
    await redis.xadd(KEY, {"other": "x"})
    b = _event()
    await _record(redis, b)
    assert _ids(await RunReplay(log, "r").missed()) == [a.id, b.id]


async def test_without_a_log_every_event_is_new() -> None:
    replay, event = RunReplay(None, "r", "x"), _event()
    assert await replay.missed() == []
    assert replay.fresh(event) and replay.fresh(event)


class TestAppendReusesTheSerializedEvent:
    """An event logged as it is published is serialized once."""

    class _Pipe:
        def __init__(self) -> None:
            self.fields: list[str] = []

        def xadd(self, _key, fields, **_kwargs) -> None:
            self.fields.extend(fields.values())

        def expire(self, *_args) -> None:
            pass

    def _event(self, event_type):
        from baselith.core.api.events import AgentEvent

        return AgentEvent(
            type=event_type, content="words", data={"run_id": "r", "tool_name": "t"}
        )

    def test_a_progress_event_is_stored_as_given(self):
        from baselith.core.api.events import EventType
        from baselith.core.orchestration.run_event_log import RunEventLog

        pipe = self._Pipe()
        event = self._event(EventType.TOOL_CALL)
        RunEventLog(client=None, ttl_seconds=60).append(
            pipe, "r", event, wire="ALREADY-SERIALIZED"
        )
        assert pipe.fields == ["ALREADY-SERIALIZED"]

    def test_a_terminal_event_is_still_stored_as_a_bare_marker(self):
        import json

        from baselith.core.orchestration.run_event_log import RunEventLog
        from baselith.core.orchestration.run_events import TERMINAL_EVENT_TYPES

        pipe = self._Pipe()
        event = self._event(next(iter(TERMINAL_EVENT_TYPES)))
        RunEventLog(client=None, ttl_seconds=60).append(
            pipe, "r", event, wire=event.model_dump_json()
        )
        stored = json.loads(pipe.fields[0])
        # The words of the answer are not kept in the log, whatever was sent.
        assert stored["content"] is None
        assert stored["data"] == {"run_id": "r"}
