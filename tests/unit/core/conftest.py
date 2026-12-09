"""Fixtures shared by the ``tests/unit/core`` packages."""

import asyncio
import functools
import threading
import time

import pytest


def _atomic(command):
    """Run a command under the instance lock, as a Redis server would."""

    @functools.wraps(command)
    def locked(self, *args, **kwargs):
        with self._lock:
            return command(self, *args, **kwargs)

    return locked


class FakeSyncRedis:
    """Synchronous Redis stand-in with real ``NX``/``EX`` semantics.

    One instance shared by two guards models two workers pointed at one Redis.
    ``now`` is a plain attribute so a test can move the clock past a TTL, and
    ``fail`` makes every command raise, as an unreachable server does.
    """

    def __init__(self) -> None:
        self.now = 1_000.0
        self.fail = False
        self.commands: list[str] = []
        self._data: dict[str, tuple[bytes, float | None]] = {}
        # Every Redis command is atomic; the lock gives the fake the same
        # property under threads.
        self._lock = threading.RLock()

    def _check(self, command: str) -> None:
        self.commands.append(command)
        if self.fail:
            raise ConnectionError("redis down")

    def _live(self, key: str) -> bytes | None:
        entry = self._data.get(key)
        if entry is None:
            return None
        value, expires_at = entry
        if expires_at is not None and expires_at <= self.now:
            del self._data[key]
            return None
        return value

    @staticmethod
    def _encode(value) -> bytes:
        return value if isinstance(value, bytes) else str(value).encode()

    @_atomic
    def set(self, key, value, nx=False, ex=None):
        self._check("set")
        if ex is not None and not isinstance(ex, int):
            raise TypeError("ex must be an integer")
        if nx and self._live(key) is not None:
            return None
        self._data[key] = (
            self._encode(value),
            None if ex is None else self.now + ex,
        )
        return True

    @_atomic
    def get(self, key):
        self._check("get")
        return self._live(key)

    @_atomic
    def incr(self, key):
        self._check("incr")
        current = int(self._live(key) or 0) + 1
        expires_at = self._data[key][1] if key in self._data else None
        self._data[key] = (str(current).encode(), expires_at)
        return current

    @_atomic
    def expire(self, key, seconds):
        self._check("expire")
        if self._live(key) is None:
            return False
        self._data[key] = (self._data[key][0], self.now + seconds)
        return True

    @_atomic
    def delete(self, *keys):
        self._check("delete")
        return sum(self._data.pop(key, None) is not None for key in keys)

    def ttl(self, key):
        entry = self._data.get(key)
        if entry is None or entry[1] is None:
            return -1
        return int(entry[1] - self.now)

    def keys(self):
        return [k for k in list(self._data) if self._live(k) is not None]


@pytest.fixture
def fake_sync_redis() -> FakeSyncRedis:
    return FakeSyncRedis()


class SlowSyncRedis(FakeSyncRedis):
    """A ``FakeSyncRedis`` whose every command blocks for ``delay`` seconds.

    A sync client on the event loop freezes it for that long; a test that runs
    a guard against this and watches the loop tick proves the call left it.
    """

    def __init__(self, delay: float = 0.08) -> None:
        super().__init__()
        self.delay = delay

    def _check(self, command: str) -> None:
        time.sleep(self.delay)
        super()._check(command)


@pytest.fixture
def slow_sync_redis() -> SlowSyncRedis:
    return SlowSyncRedis()


async def _loop_stall_during(awaitable) -> tuple[object, float]:
    """Await ``awaitable`` and report the longest gap the event loop went dark.

    Returns:
        ``(result, longest_gap_seconds)``. A guard that calls a sync client on
        the loop shows a gap close to the client's latency; one that offloads it
        keeps the gap near the 5 ms tick.
    """
    longest = 0.0
    running = True

    async def ticker() -> None:
        nonlocal longest
        last = time.perf_counter()
        while running:
            await asyncio.sleep(0.005)
            now = time.perf_counter()
            longest = max(longest, now - last)
            last = now

    task = asyncio.create_task(ticker())
    await asyncio.sleep(0.02)
    try:
        result = await awaitable
    finally:
        running = False
        await task
    return result, longest


@pytest.fixture
def loop_stall():
    """``await loop_stall(coro)`` -> ``(result, longest event-loop gap in s)``."""
    return _loop_stall_during
