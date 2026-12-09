"""Group commit: events that arrive together share a transaction, nothing else changes.

Before, ``write`` ran one SQLite transaction per event, so the trail was capped at
the disk's flush rate. The properties that make batching safe for *evidence* are
the ones asserted here: a caller is released only after the commit, the chain is
the one a transaction per event would have written, a bad event fails alone, a
full queue pushes back, and closing commits what was accepted.
"""

from __future__ import annotations

import asyncio
import sqlite3
import threading
import time
from itertools import pairwise
from typing import Any

import pytest

from baselith.core.observability.audit import AuditEvent, AuditEventType
from baselith.core.observability.audit_chain import (
    GENESIS_HASH,
    AuditQuery,
    SQLiteAuditSink,
)
from baselith.core.observability.audit_writer import GroupCommitWriter

pytestmark = [pytest.mark.unit]


def _event(action: str) -> AuditEvent:
    return AuditEvent(AuditEventType.CUSTOM, action=action)


@pytest.fixture
def make_sink(tmp_path, monkeypatch):
    sinks: list[SQLiteAuditSink] = []

    def _make(**settings: Any) -> SQLiteAuditSink:
        from baselith.core.config.audit_sink import AuditSinkConfig

        monkeypatch.setattr(
            "baselith.core.observability.audit_chain.get_audit_sink_config",
            lambda: AuditSinkConfig(**settings),
        )
        sink = SQLiteAuditSink(tmp_path / f"audit{len(sinks)}.db", hmac_key="k" * 40)
        sinks.append(sink)
        return sink

    yield _make
    for sink in sinks:
        sink.close()


# --------------------------------------------------------------------------- #
# The chain is the same chain
# --------------------------------------------------------------------------- #


async def test_concurrent_events_share_commits_and_the_chain_verifies(
    make_sink,
) -> None:
    sink = make_sink()

    await asyncio.gather(*(sink.write(_event(f"e{i}")) for i in range(200)))

    assert sink.count() == 200
    assert sink._writer.events == 200
    assert sink._writer.batches < 200  # events shared transactions
    verification = sink.verify_chain()
    assert verification.ok and verification.checked == 200
    rows = sink.query(AuditQuery(limit=500, ascending=True))
    assert rows[0]["prev_hash"] == GENESIS_HASH
    assert all(b["prev_hash"] == a["entry_hash"] for a, b in pairwise(rows))


async def test_events_are_stored_in_submission_order(make_sink) -> None:
    sink = make_sink()

    tasks = [asyncio.create_task(sink.write(_event(f"e{i:03d}"))) for i in range(60)]
    await asyncio.gather(*tasks)

    stored = [
        row["action"] for row in sink.query(AuditQuery(limit=500, ascending=True))
    ]
    assert stored == [f"e{i:03d}" for i in range(60)]


async def test_a_batch_writes_the_same_bytes_as_one_event_per_transaction(
    make_sink,
) -> None:
    """Same events through batch_size=1 and a big batch: identical chain content."""
    batched, single = make_sink(batch_size=64), make_sink(batch_size=1)
    events = [_event(f"e{i}") for i in range(40)]
    # The ids/timestamps are the event's, so both sinks hash identical payloads.
    await asyncio.gather(*(batched.write(e) for e in events))
    for e in events:
        await single.write(e)

    assert batched.head_hash() == single.head_hash()
    assert single._writer.batches == 40 and batched._writer.batches < 40


async def test_the_checkpoint_is_published_once_per_batch_and_stays_exact(
    make_sink,
) -> None:
    sink = make_sink()
    store = sink._checkpointer.store
    assert store is not None
    stored: list[Any] = []
    original = store.store
    store.store = lambda state: (stored.append(state), original(state))[1]  # type: ignore[method-assign]

    await asyncio.gather(*(sink.write(_event(f"e{i}")) for i in range(100)))

    assert len(stored) == sink._writer.batches < 100  # not one per event
    assert stored[-1].count == 100 and stored[-1].head_hash == sink.head_hash()
    assert sink.verify_chain().ok  # and no truncation is reported


async def test_removing_the_newest_records_is_still_detected(make_sink) -> None:
    sink = make_sink()
    await asyncio.gather(*(sink.write(_event(f"e{i}")) for i in range(30)))
    sink._conn.execute("DELETE FROM audit_log WHERE seq > 25")

    verification = sink.verify_chain()

    assert not verification.ok and verification.truncated


async def test_batch_size_bounds_a_transaction(make_sink) -> None:
    sink = make_sink(batch_size=10)
    sizes: list[int] = []
    original = sink._commit_batch

    def _spy(payloads):
        sizes.append(len(payloads))
        original(payloads)

    sink._writer._commit_batch = _spy  # type: ignore[assignment]

    await asyncio.gather(*(sink.write(_event(f"e{i}")) for i in range(95)))

    assert max(sizes) <= 10 and sum(sizes) == 95


# --------------------------------------------------------------------------- #
# What an acknowledgement means
# --------------------------------------------------------------------------- #


async def test_write_returns_only_after_the_commit_is_visible_to_another_connection(
    make_sink,
) -> None:
    sink = make_sink()

    await sink.write(_event("acknowledged"))

    other = sqlite3.connect(str(sink._path))
    try:
        (found,) = other.execute(
            "SELECT count(*) FROM audit_log WHERE action = 'acknowledged'"
        ).fetchone()
    finally:
        other.close()
    assert found == 1


async def test_a_caller_is_not_released_before_its_batch_commits() -> None:
    gate = threading.Event()
    committed: list[int] = []

    def _commit(payloads):
        gate.wait(timeout=5)
        committed.append(len(payloads))

    writer = GroupCommitWriter(_commit, lambda p: _commit([p]))
    task = asyncio.create_task(writer.submit({"event_id": "x"}))
    await asyncio.sleep(0.05)
    assert not task.done()  # the commit has not happened: nobody is told "stored"

    gate.set()
    await asyncio.wait_for(task, timeout=2)
    assert committed == [1]
    writer.close()


async def test_a_commit_that_fails_is_raised_to_the_caller_not_swallowed() -> None:
    def _boom(payloads):
        raise sqlite3.OperationalError("disk I/O error")

    writer = GroupCommitWriter(_boom, lambda p: _boom([p]))

    with pytest.raises(sqlite3.OperationalError, match="disk I/O"):
        await writer.submit({"event_id": "x"})
    writer.close()


async def test_a_cancelled_caller_does_not_lose_its_event(make_sink) -> None:
    sink = make_sink()
    gate = threading.Event()
    original = sink._commit_batch

    def _slow(payloads):
        gate.wait(timeout=5)
        original(payloads)

    sink._writer._commit_batch = _slow  # type: ignore[assignment]
    task = asyncio.create_task(sink.write(_event("kept")))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    gate.set()
    sink._writer.close()  # drains

    assert [r["action"] for r in sink.query(None)] == ["kept"]


# --------------------------------------------------------------------------- #
# Failure isolation
# --------------------------------------------------------------------------- #


async def test_one_bad_event_fails_alone_and_its_neighbours_are_stored(
    make_sink,
) -> None:
    sink = make_sink()
    good_a, good_b = _event("a"), _event("b")
    duplicate = _event("dup")
    duplicate.event_id = good_a.event_id  # violates UNIQUE(event_id) inside the batch

    results = await asyncio.gather(
        sink.write(good_a),
        sink.write(duplicate),
        sink.write(good_b),
        return_exceptions=True,
    )

    assert isinstance(results[1], sqlite3.IntegrityError)
    assert results[0] is None and results[2] is None
    assert sorted(r["action"] for r in sink.query(None)) == ["a", "b"]
    assert sink.verify_chain().ok  # the rolled-back batch left no hole


# --------------------------------------------------------------------------- #
# Single writer, back-pressure, shutdown
# --------------------------------------------------------------------------- #


async def test_only_one_thread_ever_commits_at_a_time() -> None:
    inside = 0
    peak = 0
    threads: set[int] = set()
    lock = threading.Lock()

    def _commit(payloads):
        nonlocal inside, peak
        with lock:
            inside += 1
            peak = max(peak, inside)
            threads.add(threading.get_ident())
        time.sleep(0.002)
        with lock:
            inside -= 1

    writer = GroupCommitWriter(_commit, lambda p: _commit([p]), batch_size=8)
    await asyncio.gather(*(writer.submit({"i": i}) for i in range(100)))
    writer.close()

    assert peak == 1 and len(threads) == 1


async def test_a_full_queue_pushes_back_instead_of_dropping() -> None:
    gate = threading.Event()
    committed: list[int] = []

    def _commit(payloads):
        gate.wait(timeout=5)
        committed.extend(p["i"] for p in payloads)

    writer = GroupCommitWriter(
        _commit, lambda p: _commit([p]), batch_size=1, queue_size=2
    )
    tasks = [asyncio.create_task(writer.submit({"i": i})) for i in range(8)]
    await asyncio.sleep(0.1)
    # The writer holds one, the queue two: the rest are waiting for room.
    assert sum(t.done() for t in tasks) == 0
    assert writer._queue.qsize() <= 2

    gate.set()
    await asyncio.wait_for(asyncio.gather(*tasks), timeout=5)
    writer.close()
    assert sorted(committed) == list(range(8))  # nothing was dropped


async def test_close_commits_what_was_accepted_and_refuses_more() -> None:
    gate = threading.Event()
    committed: list[int] = []

    def _commit(payloads):
        gate.wait(timeout=5)
        committed.extend(p["i"] for p in payloads)

    writer = GroupCommitWriter(_commit, lambda p: _commit([p]), batch_size=4)
    tasks = [asyncio.create_task(writer.submit({"i": i})) for i in range(12)]
    await asyncio.sleep(0.05)

    loop = asyncio.get_running_loop()
    closing = loop.run_in_executor(None, writer.close)
    await asyncio.sleep(0.05)
    gate.set()
    await closing
    await asyncio.gather(*tasks)

    assert sorted(committed) == list(range(12))
    with pytest.raises(RuntimeError, match="closed"):
        await writer.submit({"i": 99})


async def test_closing_an_idle_writer_is_harmless_and_repeatable() -> None:
    writer = GroupCommitWriter(lambda p: None, lambda p: None)
    writer.close()
    writer.close()


async def test_the_linger_lets_a_batch_fill() -> None:
    sizes: list[int] = []

    def _commit(payloads):
        sizes.append(len(payloads))

    writer = GroupCommitWriter(
        _commit, lambda p: _commit([p]), batch_size=50, linger_s=0.05
    )
    await asyncio.gather(*(writer.submit({"i": i}) for i in range(20)))
    writer.close()

    assert sum(sizes) == 20 and len(sizes) <= 3


def test_the_defaults_never_delay_an_event() -> None:
    from baselith.core.config.audit_sink import AuditSinkConfig

    config = AuditSinkConfig()
    assert config.batch_linger_ms == 0.0
    assert config.batch_size >= 1 and config.queue_size >= config.batch_size


async def test_a_sink_closed_while_idle_closes_cleanly(make_sink) -> None:
    sink = make_sink()
    await sink.write(_event("x"))
    sink.close()
    sink.close()  # idempotent
    with pytest.raises(RuntimeError, match="closed"):
        await sink.write(_event("late"))
