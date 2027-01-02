"""The state of the queue on a scrape: one read, never a failed scrape.

The read itself, on a real Redis with RQ's own keys, is in
``tests/integration/test_worker_metrics_redis.py``.
"""

from __future__ import annotations

import socket
import time
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from prometheus_client import CollectorRegistry, generate_latest
from redis.exceptions import ConnectionError as RedisDown

import baselith.core.task_queue as task_queue
from baselith.core.config.task_queue import TaskQueueConfig
from baselith.core.task_queue import queue_stats

pytestmark = [pytest.mark.unit]

SECRET = "hunter2"


class _Redis:
    """Answers the script with what a test put in it, and counts the reads."""

    def __init__(self) -> None:
        self.reads = 0
        self.down = False
        self.rows: list[list[Any]] = [[0, b"", 0], [0, b"", 0]]
        self.dead = 0
        self.args: tuple[Any, ...] = ()

    def eval(self, _script: str, _keys: int, *args: Any) -> list[Any]:
        self.reads += 1
        self.args = args
        if self.down:
            raise RedisDown(f"redis://:{SECRET}@queue:6379 refused")
        return [self.rows, self.dead]


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch) -> _Redis:
    """A queue on ``default`` and ``slow``, with an empty cache."""
    fake = _Redis()
    config = TaskQueueConfig(
        redis_url=f"redis://:{SECRET}@queue:6379/0", queues=["default", "slow"]
    )
    monkeypatch.setattr("baselith.core.config.get_task_queue_config", lambda: config)
    monkeypatch.setattr(queue_stats, "_cache", queue_stats._Cache(connection=fake))
    return fake


@pytest.fixture
def log(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    lines: list[str] = []
    monkeypatch.setattr(
        queue_stats.logger,
        "warning",
        lambda event, **fields: lines.append(f"{event} {fields}"),
    )
    return lines


def _scrape() -> dict[str, float]:
    registry = CollectorRegistry()
    registry.register(queue_stats.QueueStatsCollector())
    return {
        line.rpartition(" ")[0]: float(line.rpartition(" ")[2])
        for line in generate_latest(registry).decode().splitlines()
        if not line.startswith("#")
    }


def _expire() -> None:
    assert queue_stats._cache.snapshot is not None
    queue_stats._cache.snapshot.taken_at -= queue_stats.CACHE_SECONDS


def test_every_queue_is_reported(redis: _Redis) -> None:
    since = datetime.now(UTC) - timedelta(seconds=90)
    redis.rows = [[4, since.isoformat().encode(), 0], [0, b"", 2]]
    redis.dead = 3

    series = _scrape()

    assert series["baselith_queue_stats_up"] == 1
    assert series['baselith_queue_depth{queue="default"}'] == 4
    assert series['baselith_queue_oldest_job_age_seconds{queue="default"}'] == (
        pytest.approx(90, abs=5)
    )
    assert series['baselith_queue_workers{queue="default"}'] == 0
    assert series['baselith_queue_depth{queue="slow"}'] == 0
    assert series['baselith_queue_oldest_job_age_seconds{queue="slow"}'] == 0
    assert series['baselith_queue_workers{queue="slow"}'] == 2
    assert series["baselith_queue_dead_letter_jobs"] == 3


def test_scrapes_close_together_share_one_read(redis: _Redis) -> None:
    for _ in range(4):
        _scrape()
    assert redis.reads == 1

    _expire()
    _scrape()
    assert redis.reads == 2


def test_a_redis_that_is_away_is_visible_and_costs_only_its_own_series(
    redis: _Redis, log: list[str]
) -> None:
    """The last values are not repeated: they would read as a healthy queue."""
    _scrape()
    redis.down = True
    _expire()

    assert _scrape() == {"baselith_queue_stats_up": 0}
    _expire()
    _scrape()
    # Once for the whole outage, and without the URL the error quotes.
    assert len(log) == 1 and log[0].startswith("queue_stats_unavailable")
    assert SECRET not in log[0]

    redis.down = False
    _expire()
    assert _scrape()["baselith_queue_stats_up"] == 1


def test_an_outage_is_cached_too(redis: _Redis, log: list[str]) -> None:
    """Every read that fails can cost two seconds."""
    redis.down = True
    for _ in range(4):
        _scrape()
    assert redis.reads == 1


def test_an_answer_that_makes_no_sense_does_not_break_the_scrape(
    redis: _Redis, log: list[str]
) -> None:
    redis.rows = [[1, b"yesterday", 0], [0, b"", 0]]
    assert _scrape() == {"baselith_queue_stats_up": 0}


def test_a_deployment_without_a_queue_has_no_such_series(
    redis: _Redis, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Else every one of them would be told that its queue cannot be read."""
    monkeypatch.setattr(
        "baselith.core.config.get_task_queue_config",
        lambda: TaskQueueConfig(
            redis_url=None, queue_redis_url=None, queues=["default", "slow"]
        ),
    )
    monkeypatch.setattr(task_queue, "_redis_conn", None)
    assert _scrape() == {}
    assert redis.reads == 0

    # It did enqueue, on the default URL: then there is one.
    monkeypatch.setattr(task_queue, "_redis_conn", object())
    assert _scrape()["baselith_queue_stats_up"] == 1


def test_dead_letters_past_their_retention_are_not_counted(redis: _Redis) -> None:
    queue_stats.read_queue_stats(redis, ["default", "slow"], retention_seconds=60)
    assert float(redis.args[1]) == pytest.approx(time.time() - 60, abs=5)
    queue_stats.read_queue_stats(redis, ["default", "slow"])
    assert redis.args[1] == "-inf"


def test_a_redis_that_does_not_answer_costs_a_bounded_time(
    redis: _Redis, log: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """It takes the connection and says nothing, like one that is paused."""
    silent = socket.create_server(("127.0.0.1", 0))
    config = TaskQueueConfig(
        redis_url=f"redis://127.0.0.1:{silent.getsockname()[1]}/0", queues=["default"]
    )
    monkeypatch.setattr("baselith.core.config.get_task_queue_config", lambda: config)
    monkeypatch.setattr(queue_stats, "_cache", queue_stats._Cache())
    begun = time.monotonic()
    try:
        assert _scrape() == {"baselith_queue_stats_up": 0}
    finally:
        silent.close()
    assert time.monotonic() - begun < 5
