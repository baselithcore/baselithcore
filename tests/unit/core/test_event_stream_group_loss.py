"""A consumer group that vanishes under a running consumer.

A Redis that restarts without its data comes back with no consumer groups.
Every ``XREADGROUP`` and ``XAUTOCLAIM`` then fails with ``NOGROUP``, and a
consumer that only created its group at ``start()`` stays stuck on that error,
once a second, until someone restarts the process. The durable bridge must
re-create its group (idempotently) and resume, and say so: counted, logged once
per outage, and visible as a consumption failure while it lasts.

The ``NOGROUP`` messages below are the ones Redis 8.12 actually sent through
redis-py 5.3 (captured from a real server), so the match is pinned against what
arrives in production, not against a paraphrase.
"""

from __future__ import annotations

import asyncio
import logging
import time

import pytest
from redis.exceptions import ResponseError

from baselith.core.events.bus import EventBus
from baselith.core.events.durable import DurableEventBridge
from baselith.core.events.stream import InMemoryEventStream, StreamGroupMissingError
from baselith.core.events.stream_redis import RedisEventStream
from baselith.core.events.types import Event

#: Verbatim ``str(exc)`` of the redis-py ``ResponseError`` per command.
NOGROUP_XREADGROUP = (
    "NOGROUP No such key 'k' or consumer group 'g' in XREADGROUP with GROUP option"
)
NOGROUP_XAUTOCLAIM = "NOGROUP No such key 'k' or consumer group 'g'"


async def _until(predicate, timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("condition not reached in time")
        await asyncio.sleep(0.005)


# -- the in-memory reference can lose a group too ---------------------------


class TestInMemoryDropGroup:
    async def test_a_dropped_group_fails_like_a_missing_redis_group(self):
        stream = InMemoryEventStream()
        await stream.ensure_group("g")
        await stream.drop_group("g")

        with pytest.raises(StreamGroupMissingError, match="^NOGROUP "):
            await stream.read("g", "c", block_ms=0)
        with pytest.raises(StreamGroupMissingError):
            await stream.reclaim("g", "c", min_idle_ms=0)
        # Redis answers XACK on a missing group with 0, not an error.
        assert await stream.ack("g", "1-1") == 0
        assert (await stream.group_info("g"))["lag"] is None

    async def test_ensure_group_restores_it_at_the_end_of_the_log(self):
        stream = InMemoryEventStream()
        await stream.ensure_group("g")
        await stream.drop_group("g")
        await stream.append(Event(name="during.the.gap", data={}))

        await stream.ensure_group("g")
        assert await stream.read("g", "c", block_ms=0) == []  # like XGROUP ... $
        await stream.append(Event(name="after", data={}))
        [record] = await stream.read("g", "c", block_ms=0)
        assert record.event.name == "after"

    async def test_a_group_never_created_is_still_created_by_read(self):
        stream = InMemoryEventStream()
        assert await stream.read("fresh", "c", block_ms=0) == []


# -- the Redis backend maps NOGROUP, and only NOGROUP ------------------------


class _Client:
    """Async client stub: each command raises from its queue, then answers."""

    def __init__(self) -> None:
        self.raises: dict[str, list[BaseException]] = {}
        self.group_creates = 0

    def _maybe_raise(self, name: str) -> None:
        queue = self.raises.get(name)
        if queue:
            raise queue.pop(0)

    async def xgroup_create(self, *args, **kwargs):
        self.group_creates += 1
        self._maybe_raise("xgroup_create")

    async def xautoclaim(self, *args, **kwargs):
        self._maybe_raise("xautoclaim")
        return (b"0-0", [], [])

    async def xreadgroup(self, *args, **kwargs):
        self._maybe_raise("xreadgroup")
        await asyncio.sleep(0.005)
        return []

    async def xack(self, *args, **kwargs):
        self._maybe_raise("xack")
        return len(args) - 2


class TestRedisMapping:
    @pytest.mark.parametrize(
        ("command", "message"),
        [("xreadgroup", NOGROUP_XREADGROUP), ("xautoclaim", NOGROUP_XAUTOCLAIM)],
    )
    async def test_nogroup_becomes_a_missing_group(self, command, message):
        client = _Client()
        client.raises[command] = [ResponseError(message)]
        stream = RedisEventStream(client, key="k")
        call = (
            stream.read("g", "c")
            if command == "xreadgroup"
            else stream.reclaim("g", "c")
        )
        with pytest.raises(StreamGroupMissingError) as caught:
            await call
        # Still a ResponseError, so a caller that caught that keeps working.
        assert isinstance(caught.value, ResponseError)
        assert str(caught.value) == message

    async def test_nogroup_on_ack_becomes_a_missing_group(self):
        client = _Client()
        client.raises["xack"] = [ResponseError(NOGROUP_XAUTOCLAIM)]
        with pytest.raises(StreamGroupMissingError):
            await RedisEventStream(client, key="k").ack("g", "1-1")

    @pytest.mark.parametrize(
        "error",
        [
            ResponseError("NOPERM User reader has no permissions to run 'xreadgroup'"),
            ResponseError("ERR the key 'NOGROUP' is not a stream"),
            ResponseError("WRONGTYPE Operation against a key holding the wrong kind"),
            ConnectionError("NOGROUP looks alike but is not a Redis reply"),
        ],
    )
    async def test_anything_else_propagates_unchanged(self, error):
        client = _Client()
        client.raises["xreadgroup"] = [error]
        with pytest.raises(type(error)) as caught:
            await RedisEventStream(client, key="k").read("g", "c")
        assert not isinstance(caught.value, StreamGroupMissingError)
        assert caught.value is error


# -- the durable bridge re-creates its group ---------------------------------


def _bridge(stream, **kwargs) -> DurableEventBridge:
    return DurableEventBridge(
        stream, bus=EventBus(), group="g", consumer="c", block_ms=20, **kwargs
    )


def _durable_warnings(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [
        r
        for r in caplog.records
        if r.name == "baselith.core.events.durable" and r.levelno == logging.WARNING
    ]


async def _run_until(bridge: DurableEventBridge, predicate) -> None:
    await bridge.start()
    try:
        await _until(predicate)
    finally:
        await bridge.stop(timeout=2)


class TestDurableBridgeOverRedis:
    async def test_nogroup_re_creates_the_group_and_reading_resumes(self, caplog):
        client = _Client()
        client.raises["xautoclaim"] = [ResponseError(NOGROUP_XAUTOCLAIM)]
        bridge = _bridge(RedisEventStream(client, key="k"))

        with caplog.at_level(logging.DEBUG, logger="baselith.core.events.durable"):
            await _run_until(
                bridge,
                lambda: (
                    bridge.stats.extra.get("group_recreated") == 1
                    and not bridge.consume_failing
                ),
            )

        assert client.group_creates == 2  # start(), then the recovery
        assert bridge.stats.failed == 1
        assert bridge.stats.extra["last_error"] == "RedisGroupMissingError"
        warnings = _durable_warnings(caplog)
        assert len(warnings) == 1
        assert "'g'" in warnings[0].message

    async def test_a_lasting_outage_warns_once_and_retries_every_iteration(
        self, caplog
    ):
        client = _Client()
        # The group cannot be re-created for a while (the server is back, the
        # permission it needs is not yet): five failed attempts, then it works.
        client.raises["xautoclaim"] = [
            ResponseError(NOGROUP_XAUTOCLAIM) for _ in range(6)
        ]
        bridge = _bridge(RedisEventStream(client, key="k"))
        # start() meets an existing group (success); the recoveries do not.
        client.raises["xgroup_create"] = [
            ResponseError("BUSYGROUP Consumer Group name already exists")
        ] + [ResponseError("NOPERM no xgroup|create") for _ in range(5)]

        with caplog.at_level(logging.DEBUG, logger="baselith.core.events.durable"):
            await _run_until(
                bridge,
                lambda: (
                    bridge.stats.extra.get("group_recreated") == 1
                    and not bridge.consume_failing
                ),
            )

        assert bridge.stats.failed == 6
        warnings = _durable_warnings(caplog)
        # One for the lost group, one for the first failed re-creation (with
        # its cause); the four further failures stay at debug.
        assert len(warnings) == 2, [r.message for r in warnings]
        assert "missing from the stream" in warnings[0].message
        assert "ResponseError" in warnings[1].message

    async def test_a_failed_re_creation_warns_once_per_outage_with_its_cause(
        self, caplog
    ):
        client = _Client()
        client.raises["xautoclaim"] = [ResponseError(NOGROUP_XAUTOCLAIM)] * 3
        bridge = _bridge(RedisEventStream(client, key="k"))
        client.raises["xgroup_create"] = [
            ResponseError("BUSYGROUP Consumer Group name already exists"),
            ResponseError("NOPERM this user has no permissions to run 'xgroup|create'"),
            ResponseError("NOPERM this user has no permissions to run 'xgroup|create'"),
        ]

        with caplog.at_level(logging.DEBUG, logger="baselith.core.events.durable"):
            await bridge.start()
            try:
                await _until(
                    lambda: (
                        bridge.stats.extra.get("group_recreated") == 1
                        and not bridge.consume_failing
                    )
                )
                first = _durable_warnings(caplog)
                assert (
                    "re-creating consumer group 'g' failed (ResponseError); "
                    "retrying on the next iteration"
                ) in first[1].message
                assert len(first) == 2
                debug_failures = [
                    r
                    for r in caplog.records
                    if r.levelno == logging.DEBUG and "failed:" in r.message
                ]
                assert len(debug_failures) == 1  # the second attempt, quiet

                # Recovery cleared the state: a new outage warns again.
                caplog.clear()
                client.raises["xautoclaim"] = [ResponseError(NOGROUP_XAUTOCLAIM)] * 2
                client.raises["xgroup_create"] = [
                    ResponseError("NOPERM this user has no permissions")
                ]
                await _until(lambda: bridge.stats.extra.get("group_recreated") == 2)
                second = _durable_warnings(caplog)
                assert len(second) == 2
                assert "missing from the stream" in second[0].message
                assert "failed (ResponseError)" in second[1].message
            finally:
                await bridge.stop(timeout=2)

    async def test_a_non_nogroup_error_never_creates_a_group(self):
        client = _Client()
        client.raises["xautoclaim"] = [
            ResponseError("NOPERM no permission") for _ in range(3)
        ]
        bridge = _bridge(RedisEventStream(client, key="k"))

        await _run_until(
            bridge, lambda: bridge.stats.failed == 3 and not bridge.consume_failing
        )

        assert client.group_creates == 1  # start() only
        assert "group_recreated" not in bridge.stats.extra
        assert bridge.stats.extra["last_error"] == "ResponseError"


class TestDurableBridgeConsumeFailing:
    async def test_a_failed_read_is_visible_until_the_next_good_read(self):
        stream = InMemoryEventStream()
        bridge = _bridge(stream)
        observed: list[bool] = []
        await bridge.start()
        try:
            await _until(lambda: not bridge.consume_failing)
            await stream.drop_group("g")
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                observed.append(bridge.consume_failing)
                if True in observed and not bridge.consume_failing:
                    break
                await asyncio.sleep(0.001)
        finally:
            await bridge.stop(timeout=2)

        assert True in observed
        assert observed[-1] is False
        assert bridge.stats.extra["group_recreated"] == 1
        assert bridge.stats.extra["last_error"] == "StreamGroupMissingError"

    async def test_an_ack_failure_marks_consumption_failing(self):
        class _AckFails(InMemoryEventStream):
            async def ack(self, group, *record_ids):
                raise ConnectionError("redis went away")

        stream = _AckFails()
        bridge = _bridge(stream)
        await stream.ensure_group("g")
        await stream.append(Event(name="e", data={}))
        [record] = await stream.read("g", "c", block_ms=0)

        await bridge._dispatch(record)
        assert bridge.consume_failing is True
