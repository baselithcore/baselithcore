"""What a stream can say about one consumer group, and the real delivery count.

``group_info`` is what a status page reads to tell an operator whether a peer
is keeping up: how long the log is, how much is claimed and unacknowledged, and
how much nobody has been handed yet. The delivery count matters for another
reason: the durable bridge drops a record after ``POISON_DELIVERY_THRESHOLD``
deliveries, which can only happen if the backend reports the real count.
"""

from unittest.mock import AsyncMock

from baselith.core.events.stream import InMemoryEventStream
from baselith.core.events.stream_redis import RedisEventStream
from baselith.core.events.types import Event


async def test_in_memory_group_info_counts_lag_and_pending():
    stream = InMemoryEventStream()
    await stream.ensure_group("g")
    for i in range(3):
        await stream.append(Event(name="t", data={"i": i}))
    await stream.read("g", "c", count=2, block_ms=0)
    info = await stream.group_info("g")
    assert info["length"] == 3 and info["pending"] == 2 and info["lag"] == 1
    assert info["last_delivered_id"].endswith("-2")


async def test_in_memory_group_info_after_ack_and_before_any_read():
    stream = InMemoryEventStream()
    await stream.ensure_group("g")
    assert await stream.group_info("g") == {
        "length": 0,
        "pending": 0,
        "lag": 0,
        "last_delivered_id": None,
    }

    await stream.append(Event(name="t", data={}))
    [record] = await stream.read("g", "c", block_ms=0)
    await stream.ack("g", record.id)

    info = await stream.group_info("g")
    assert info == {
        "length": 1,
        "pending": 0,
        "lag": 0,
        "last_delivered_id": record.id,
    }


async def test_in_memory_group_info_for_an_unknown_group():
    stream = InMemoryEventStream()
    await stream.append(Event(name="t", data={}))
    assert await stream.group_info("nobody") == {
        "length": 1,
        "pending": 0,
        "lag": None,
        "last_delivered_id": None,
    }


async def test_redis_reclaim_reports_the_real_delivery_count():
    client = AsyncMock()
    client.xautoclaim.return_value = ("0-0", [("5-1", {"name": "t", "data": "{}"})], [])
    client.xpending_range.return_value = [{"message_id": "5-1", "times_delivered": 7}]
    records = await RedisEventStream(client, key="k").reclaim("g", "c")
    assert records[0].delivery_count == 7
    client.xpending_range.assert_awaited_once_with(
        "k", "g", min="5-1", max="5-1", count=100, consumername="c"
    )


async def test_redis_reclaim_asks_once_per_batch_with_its_id_range():
    client = AsyncMock()
    client.xautoclaim.return_value = (
        "0-0",
        [
            (b"5-1", {b"name": b"t", b"data": b"{}"}),
            (b"5-2", {b"name": b"t", b"data": b"{}"}),
        ],
        [],
    )
    client.xpending_range.return_value = [
        {"message_id": b"5-1", "times_delivered": 3},
        {"message_id": b"5-2", "times_delivered": 9},
    ]
    records = await RedisEventStream(client, key="k").reclaim("g", "c")
    assert [r.delivery_count for r in records] == [3, 9]
    client.xpending_range.assert_awaited_once_with(
        "k", "g", min="5-1", max="5-2", count=100, consumername="c"
    )


class _PendingByConsumer:
    """An ``XPENDING`` stub that honours ``count`` and ``consumername``."""

    def __init__(self, entries):
        self.entries = entries

    async def __call__(self, key, group, *, min, max, count, consumername=None):
        rows = [e for e in self.entries if consumername in (None, e["consumer"])]
        return rows[:count]


async def test_redis_reclaim_counts_are_not_crowded_out_by_another_consumer():
    """Entries in the id range still held by a live member must not hide ours."""
    client = AsyncMock()
    client.xautoclaim.return_value = (
        "0-0",
        [
            ("5-1", {"name": "t", "data": "{}"}),
            ("5-9", {"name": "t", "data": "{}"}),
        ],
        [],
    )
    others = [
        {"message_id": f"5-{n}", "consumer": "live", "times_delivered": 1}
        for n in range(2, 9)
    ]
    client.xpending_range = _PendingByConsumer(
        [{"message_id": "5-1", "consumer": "c", "times_delivered": 6}]
        + others
        + [{"message_id": "5-9", "consumer": "c", "times_delivered": 8}]
    )
    records = await RedisEventStream(client, key="k").reclaim("g", "c")
    assert [r.delivery_count for r in records] == [6, 8]


async def test_redis_reclaim_falls_back_to_two_when_xpending_fails():
    client = AsyncMock()
    client.xautoclaim.return_value = ("0-0", [("5-1", {"name": "t", "data": "{}"})], [])
    client.xpending_range.side_effect = ConnectionError("redis went away")
    records = await RedisEventStream(client, key="k").reclaim("g", "c")
    assert [r.id for r in records] == ["5-1"]
    assert records[0].delivery_count == 2


async def test_redis_reclaim_with_nothing_to_take_skips_xpending():
    client = AsyncMock()
    client.xautoclaim.return_value = ("0-0", [], [])
    assert await RedisEventStream(client, key="k").reclaim("g", "c") == []
    client.xpending_range.assert_not_awaited()


async def test_redis_group_info_maps_xinfo_groups_with_bytes_fields():
    client = AsyncMock()
    client.xlen.return_value = 42
    client.xinfo_groups.return_value = [
        {
            b"name": b"other",
            b"pending": 9,
            b"lag": 9,
            b"last-delivered-id": b"1-1",
        },
        {
            b"name": b"g",
            b"pending": 2,
            b"lag": 5,
            b"last-delivered-id": b"7-3",
        },
    ]
    info = await RedisEventStream(client, key="k").group_info("g")
    assert info == {"length": 42, "pending": 2, "lag": 5, "last_delivered_id": "7-3"}
    client.xinfo_groups.assert_awaited_once_with("k")
    client.xlen.assert_awaited_once_with("k")


async def test_redis_group_info_maps_str_fields_and_a_null_lag():
    client = AsyncMock()
    client.xlen.return_value = 3
    client.xinfo_groups.return_value = [
        {"name": "g", "pending": 1, "lag": None, "last-delivered-id": "0-0"}
    ]
    info = await RedisEventStream(client, key="k").group_info("g")
    assert info == {"length": 3, "pending": 1, "lag": None, "last_delivered_id": "0-0"}


async def test_redis_group_info_for_an_unknown_group():
    client = AsyncMock()
    client.xlen.return_value = 3
    client.xinfo_groups.return_value = []
    info = await RedisEventStream(client, key="k").group_info("g")
    assert info == {"length": 3, "pending": 0, "lag": None, "last_delivered_id": None}


async def test_redis_trim_is_approximate_to_maxlen():
    client = AsyncMock()
    client.xtrim.return_value = 17
    assert await RedisEventStream(client, key="k", maxlen=500).trim() == 17
    client.xtrim.assert_awaited_once_with("k", maxlen=500, approximate=True)
