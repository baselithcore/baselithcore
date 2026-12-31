"""A dead Redis costs a keyed request its connect timeout; not every request."""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest

from baselith.core.middleware import _idempotency_store, idempotency
from baselith.core.middleware._sliding_window import CIRCUIT_OPEN_SECONDS
from baselith.core.middleware.idempotency import IdempotencyMiddleware

pytestmark = pytest.mark.usefixtures("idem_verified_credentials")


class _Redis:
    def __init__(self) -> None:
        self.down = True
        self.asked = 0

    async def get(self, key: str) -> Any:
        self.asked += 1
        if self.down:
            raise ConnectionError("refused")
        return None

    async def set(self, *_a: Any, **_k: Any) -> bool:
        return True

    async def delete(self, *_a: Any) -> int:
        return 1

    async def expire(self, *_a: Any) -> bool:
        return True


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now


class _Harness:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.redis, self.clock, self.served = _Redis(), _Clock(), 0
        monkeypatch.setattr(_idempotency_store, "time", self.clock)

        async def app(_scope: Any, _receive: Any, send: Any) -> None:
            self.served += 1
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"{}"})

        with patch.object(idempotency, "create_redis_client", return_value=self.redis):
            self.middleware = IdempotencyMiddleware(app)

    async def request(self, times: int = 1) -> None:
        async def receive() -> dict[str, Any]:
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(_message: Any) -> None:
            return None

        for _ in range(times):
            scope = {
                "type": "http",
                "method": "POST",
                "path": "/echo",
                "root_path": "",
                "query_string": b"",
                "headers": [
                    (b"idempotency-key", b"k1"),
                    (b"authorization", b"Bearer client-a"),
                ],
                "route": object(),
            }
            await self.middleware(scope, receive, send)


@pytest.fixture
def harness(monkeypatch: pytest.MonkeyPatch) -> _Harness:
    return _Harness(monkeypatch)


async def test_after_three_failures_redis_is_left_alone(harness: _Harness) -> None:
    await harness.request(10)
    assert harness.served == 10  # fail-open: every request still ran
    assert harness.redis.asked == 3


async def test_one_request_asks_again_after_the_pause(harness: _Harness) -> None:
    await harness.request(3)
    harness.clock.now += CIRCUIT_OPEN_SECONDS
    await harness.request(5)
    assert harness.redis.asked == 4  # still down: the first one re-opened the pause


async def test_recovery_restores_the_protection(harness: _Harness) -> None:
    await harness.request(3)
    harness.redis.down = False
    harness.clock.now += CIRCUIT_OPEN_SECONDS
    await harness.request(5)
    assert harness.redis.asked == 3 + 5


async def test_a_single_failure_does_not_switch_it_off(harness: _Harness) -> None:
    """Skipping this layer can execute a duplicate: one blip must not do it."""
    await harness.request(2)
    harness.redis.down = False
    await harness.request(1)
    harness.redis.down = True
    await harness.request(2)  # the count started over
    assert harness.redis.asked == 5
    harness.redis.down = False
    await harness.request(1)
    assert harness.redis.asked == 6
