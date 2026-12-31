"""An in-memory Redis with the commands the run-events bridge uses."""

from __future__ import annotations

import asyncio
from typing import Any


class FakePubSub:
    """Pattern subscription polling a queue, idle windows included."""

    def __init__(self, queue: asyncio.Queue) -> None:
        self._queue = queue

    async def psubscribe(self, *patterns: str) -> None:
        return None

    async def get_message(self, *, ignore_subscribe_messages=False, timeout=0.0):
        try:
            return await asyncio.wait_for(self._queue.get(), timeout=timeout)
        except TimeoutError:
            return None

    async def aclose(self) -> None:
        return None


class FakePipeline:
    """Runs its commands in order, one result each, as a plain pipeline does."""

    def __init__(self, redis: Any) -> None:
        self._redis = redis
        self._commands: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    async def __aenter__(self) -> FakePipeline:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    def __len__(self) -> int:
        return len(self._commands)

    def __getattr__(self, name: str) -> Any:
        return lambda *args, **kw: self._commands.append((name, args, kw))

    async def execute(self, raise_on_error: bool = True) -> list[Any]:
        results: list[Any] = []
        for name, args, kw in self._commands:
            try:
                results.append(await getattr(self._redis, name)(*args, **kw))
            except ConnectionError:
                raise  # the connection is gone: no result for anybody
            except Exception as exc:
                if raise_on_error:
                    raise
                results.append(exc)
        return results


class FakeRunRedis:
    """Streams, expiry and pub/sub for one process."""

    def __init__(self) -> None:
        self.queue: asyncio.Queue = asyncio.Queue()
        self.streams: dict[str, list[tuple[str, dict[str, str]]]] = {}
        self.ttl: dict[str, int] = {}
        self.published: list[tuple[str, str]] = []
        self.commands: list[str] = []
        self.refuse: dict[str, Exception] = {}
        self.deaf = False  # publishes reach nobody, as during a reconnect
        self._next = 0

    def _run(self, name: str) -> None:
        self.commands.append(name)
        if name in self.refuse:
            raise self.refuse[name]

    async def xadd(self, key, fields, maxlen=None, approximate=True) -> str:
        self._run("xadd")
        self._next += 1
        rows = self.streams.setdefault(key, [])
        rows.append((f"{self._next}-0", dict(fields)))
        if maxlen is not None:
            del rows[:-maxlen]
        return rows[-1][0]

    async def expire(self, key: str, seconds: int) -> bool:
        self._run("expire")
        self.ttl[key] = seconds
        return True

    async def xrange(self, key: str, min: str = "-", max: str = "+") -> list[Any]:
        self._run("xrange")
        low = 0 if min == "-" else int(min.split("-")[0])
        return [
            row for row in self.streams.get(key, []) if int(row[0].split("-")[0]) >= low
        ]

    async def publish(self, channel: str, payload: str) -> int:
        self._run("publish")
        self.published.append((channel, payload))
        if not self.deaf:
            await self.queue.put(
                {"type": "pmessage", "channel": channel, "data": payload}
            )
        return 1

    def pipeline(self, transaction: bool = True) -> FakePipeline:
        assert transaction is False
        return FakePipeline(self)

    def pubsub(self) -> FakePubSub:
        return FakePubSub(self.queue)
