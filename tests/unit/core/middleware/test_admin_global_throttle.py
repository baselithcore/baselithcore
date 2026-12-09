"""A global soft ceiling on admin Basic-auth failures.

The per-source lockout gives every address a fresh budget, so a guesser with many
addresses gets ``budget x addresses`` tries a minute forever. The ceiling bounds
the total: failures, and only failures, are charged to one window, and once it is
over, sources that have not signed in as admin recently get the lockout's own 429
before their credential is looked at. The operator's own sources, and any correct
credential presented before the ceiling is reached, carry on.
"""

from __future__ import annotations

import importlib
import time
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException

from baselith.core.middleware import _admin_auth, _admin_throttle
from baselith.core.middleware._admin_auth import authenticate_admin_basic
from baselith.core.middleware._admin_lockout import LOCKED_DETAIL
from baselith.core.middleware._admin_throttle import (
    GLOBAL_FAILURE_FACTOR,
    KNOWN_SOURCE_TTL_SECONDS,
    KNOWN_SOURCES_MAX,
    AdminGlobalThrottle,
)
from baselith.core.middleware._security_metrics import SECURITY_EVENTS
from baselith.core.middleware.security import SecurityManager


def _manager(config: MagicMock, redis: object | None = None) -> SecurityManager:
    config.admin_user = "admin"
    with patch("baselith.core.middleware.rate_limiter.create_redis_client") as factory:
        factory.return_value = None
        manager = SecurityManager(config)
    manager.rate_limiter._redis = redis
    return manager


@pytest.fixture(autouse=True)
def _frozen_window(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin the limiter's window so a test cannot straddle a minute boundary."""
    limiter_module = importlib.import_module("baselith.core.middleware.rate_limiter")
    monkeypatch.setattr(limiter_module, "_window_position", lambda window: (1000, 5.0))
    _admin_auth._kdf_slot = None


@pytest.fixture
def manager(mock_security_config: MagicMock):
    m = _manager(mock_security_config)
    m.verify_admin_password = MagicMock(side_effect=lambda pw: pw == "right")
    with patch(
        "baselith.core.middleware.security.get_security_manager", return_value=m
    ):
        yield m


def _ip(n: int) -> str:
    return f"203.0.{n // 250}.{n % 250 + 1}"


async def _guess(manager: SecurityManager, n: int, password: str = "wrong") -> bool:
    return await authenticate_admin_basic(_ip(n), "admin", password)


async def _trip(manager: SecurityManager) -> None:
    """A distributed guesser: one wrong guess from each of many addresses."""
    ceiling = manager._global_throttle().ceiling
    for n in range(ceiling + 1):
        assert await _guess(manager, n) is False
    assert await manager._global_throttle().tripped(manager.rate_limiter)


def test_the_ceiling_is_derived_from_the_per_source_threshold(manager) -> None:
    assert GLOBAL_FAILURE_FACTOR == 10
    throttle = manager._global_throttle()
    assert throttle.ceiling == manager._LOCKOUT_MAX_FAILURES * 10 == 50
    assert throttle.window_seconds == manager._LOCKOUT_WINDOW_SECONDS


class TestBelowTheCeiling:
    async def test_no_per_source_budget_is_spent_by_other_sources(
        self, manager
    ) -> None:
        for n in range(manager._global_throttle().ceiling):
            assert await _guess(manager, n) is False
        assert not await manager._global_throttle().tripped(manager.rate_limiter)

    async def test_correct_credentials_never_move_the_counter(self, manager) -> None:
        for n in range(200):
            assert await _guess(manager, n, "right") is True
        assert not await manager._global_throttle().tripped(manager.rate_limiter)
        # Nothing was charged: a full ceiling of failures is still available.
        for n in range(manager._global_throttle().ceiling):
            await _guess(manager, 1000 + n)
        assert not await manager._global_throttle().tripped(manager.rate_limiter)

    async def test_a_correct_credential_from_an_unknown_source_succeeds(
        self, manager
    ) -> None:
        for n in range(20):
            await _guess(manager, n)
        assert await _guess(manager, 999, "right") is True


class TestOverTheCeiling:
    async def test_a_distributed_guesser_is_stopped_at_the_ceiling(
        self, manager
    ) -> None:
        await _trip(manager)
        verified = manager.verify_admin_password.call_count
        for n in range(500, 700):
            with pytest.raises(HTTPException) as refused:
                await _guess(manager, n)
            assert refused.value.status_code == 429
        # None of those 200 guesses was compared: a refusal costs nothing and
        # confirms nothing.
        assert manager.verify_admin_password.call_count == verified

    async def test_the_refusal_is_the_lockouts_own_429(self, manager) -> None:
        await _trip(manager)
        with pytest.raises(HTTPException) as refused:
            await _guess(manager, 600)
        assert refused.value.detail == LOCKED_DETAIL
        assert "ceiling" not in str(refused.value.detail).lower()

    async def test_the_right_password_gets_no_better_answer_than_a_wrong_one(
        self, manager
    ) -> None:
        """No oracle: the refusal does not look at the credential at all."""
        await _trip(manager)
        for password in ("right", "wrong"):
            with pytest.raises(HTTPException) as refused:
                await _guess(manager, 601, password)
            assert refused.value.status_code == 429

    async def test_a_known_source_with_the_right_password_still_succeeds(
        self, manager
    ) -> None:
        assert await _guess(manager, 77, "right") is True  # the operator signs in
        await _trip(manager)
        for _ in range(5):
            assert await _guess(manager, 77, "right") is True

    async def test_a_flood_does_not_deny_the_known_operator(self, manager) -> None:
        assert await _guess(manager, 77, "right") is True
        await _trip(manager)
        for n in range(500, 800):
            with pytest.raises(HTTPException):
                await _guess(manager, n)
            if n % 50 == 0:
                assert await _guess(manager, 77, "right") is True
        assert await _guess(manager, 77, "right") is True

    async def test_a_known_source_is_still_checked_and_can_fail(self, manager) -> None:
        assert await _guess(manager, 77, "right") is True
        await _trip(manager)
        assert await _guess(manager, 77, "wrong") is False  # verified, refused as 401

    async def test_a_known_source_keeps_its_own_per_source_lock(self, manager) -> None:
        assert await _guess(manager, 77, "right") is True
        await _trip(manager)
        for _ in range(manager._LOCKOUT_MAX_FAILURES):
            assert await _guess(manager, 77, "wrong") is False
        with pytest.raises(HTTPException) as locked:
            await _guess(manager, 77, "right")
        assert locked.value.status_code == 429

    async def test_the_check_alone_refuses_an_unknown_source(self, manager) -> None:
        """The scrape endpoint calls the check before comparing its own secret."""
        await _trip(manager)
        with pytest.raises(HTTPException) as refused:
            await manager.check_admin_lockout("198.51.100.77")
        assert refused.value.status_code == 429
        await manager.remember_admin_source("198.51.100.77")
        await manager.check_admin_lockout("198.51.100.77")

    async def test_ipv6_sources_are_known_by_their_slash_64(self, manager) -> None:
        operator = "2001:db8:1:2:aaaa::1"
        assert await authenticate_admin_basic(operator, "admin", "right") is True
        await _trip(manager)
        same_net = "2001:db8:1:2:ffff::9"
        assert await authenticate_admin_basic(same_net, "admin", "right") is True

    async def test_the_throttle_ends_with_its_window(
        self, manager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await _trip(manager)
        with pytest.raises(HTTPException):
            await _guess(manager, 700)
        manager._global_throttle()._tripped_until = time.monotonic() - 1
        manager.rate_limiter._fallback.clear()  # the limiter's own window rolled
        assert await _guess(manager, 700, "right") is True

    async def test_trip_and_refusal_are_metered(self, manager) -> None:
        trips = SECURITY_EVENTS.labels(reason="admin_global_ceiling")
        refusals = SECURITY_EVENTS.labels(reason="admin_global_throttle")
        trips_before, refusals_before = trips._value.get(), refusals._value.get()
        await _trip(manager)
        assert trips._value.get() == trips_before + 1
        for n in range(900, 903):
            with pytest.raises(HTTPException):
                await _guess(manager, n)
        assert refusals._value.get() == refusals_before + 3
        assert trips._value.get() == trips_before + 1  # one trip, not one per refusal

    async def test_the_trip_is_logged_once_as_an_error(self, manager) -> None:
        with patch.object(_admin_throttle, "logger") as log:
            await _trip(manager)
            for n in range(900, 905):
                with pytest.raises(HTTPException):
                    await _guess(manager, n)
        log.error.assert_called_once()
        assert "distributed" in log.error.call_args.args[0].lower()


class FakeRedis:
    """The calls the throttle makes of Redis, kept in a dict."""

    def __init__(self) -> None:
        self.data: dict[str, str] = {}
        self.down = False

    async def exists(self, key: str) -> int:
        if self.down:
            raise ConnectionError("redis down")
        return int(key in self.data)

    async def set(self, key: str, value: str, ex: int | None = None, nx: bool = False):
        if self.down:
            raise ConnectionError("redis down")
        if nx and key in self.data:
            return None
        self.data[key] = value
        return True

    # The lockout's own reads and writes, answered as an empty store.
    async def get(self, key: str) -> None:
        return None

    async def mget(self, keys: list[str]) -> list[str | None]:
        if self.down:
            raise ConnectionError("redis down")
        # The per-source counters are never set here; the throttle key may be.
        return [self.data.get(key) for key in keys]

    async def delete(self, *keys: str) -> int:
        return 0

    def register_script(self, _source: str):
        async def _script(*, keys: list[str], args: list[int]) -> int:
            return 1

        return _script


class TestSharedAcrossReplicas:
    async def test_a_trip_on_one_replica_holds_on_another(
        self, mock_security_config: MagicMock
    ) -> None:
        redis = FakeRedis()
        a, b = (
            _manager(mock_security_config, redis),
            _manager(mock_security_config, redis),
        )
        a.verify_admin_password = MagicMock(return_value=False)
        for n in range(a._global_throttle().ceiling + 1):
            await a.record_admin_failure(_ip(n))
        assert any(k.endswith("admin_global_throttle") for k in redis.data)
        with pytest.raises(HTTPException) as refused:
            await b.check_admin_lockout("198.51.100.5")
        assert refused.value.status_code == 429

    async def test_a_source_known_to_one_replica_is_known_to_all(
        self, mock_security_config: MagicMock
    ) -> None:
        redis = FakeRedis()
        a, b = (
            _manager(mock_security_config, redis),
            _manager(mock_security_config, redis),
        )
        await a.remember_admin_source("198.51.100.5")
        assert await b._global_throttle().is_known(b.rate_limiter, "198.51.100.5")
        assert not await b._global_throttle().is_known(b.rate_limiter, "198.51.100.6")

    async def test_an_unreadable_store_is_survived_not_raised(
        self, mock_security_config: MagicMock
    ) -> None:
        redis = FakeRedis()
        redis.down = True
        m = _manager(mock_security_config, redis)
        throttle = m._global_throttle()
        assert await throttle.tripped(m.rate_limiter) is False
        assert await throttle.is_known(m.rate_limiter, "198.51.100.5") is False
        await throttle.remember(m.rate_limiter, "198.51.100.5")
        # The process's own memory still knows it.
        assert await throttle.is_known(m.rate_limiter, "198.51.100.5") is True

    async def test_a_mock_redis_is_not_mistaken_for_a_trip(
        self, mock_security_config: MagicMock
    ) -> None:
        m = _manager(mock_security_config, MagicMock())
        assert await m._global_throttle().tripped(m.rate_limiter) is False


class TestKnownSources:
    async def test_the_memory_is_bounded(self, manager) -> None:
        throttle = manager._global_throttle()
        for n in range(KNOWN_SOURCES_MAX + 50):
            await throttle.remember(manager.rate_limiter, f"src-{n}")
        assert len(throttle._known) == KNOWN_SOURCES_MAX
        assert not await throttle.is_known(manager.rate_limiter, "src-0")
        assert await throttle.is_known(
            manager.rate_limiter, f"src-{KNOWN_SOURCES_MAX + 49}"
        )

    async def test_a_source_is_forgotten_after_its_ttl(self, manager) -> None:
        throttle = manager._global_throttle()
        await throttle.remember(manager.rate_limiter, "198.51.100.5")
        throttle._known["198.51.100.5"] = time.monotonic() - 1
        assert not await throttle.is_known(manager.rate_limiter, "198.51.100.5")
        assert KNOWN_SOURCE_TTL_SECONDS == 12 * 3600

    async def test_a_fresh_source_is_not_rewritten_on_every_request(
        self, mock_security_config: MagicMock
    ) -> None:
        redis = FakeRedis()
        writes: list[str] = []
        original = redis.set

        async def counting_set(key: str, *args: object, **kwargs: object):
            writes.append(key)
            return await original(key, *args, **kwargs)  # type: ignore[arg-type]

        redis.set = counting_set  # type: ignore[method-assign]
        m = _manager(mock_security_config, redis)
        for _ in range(20):
            await m.remember_admin_source("198.51.100.5")
        assert len(writes) == 1


def test_the_throttle_is_a_plain_value_object() -> None:
    throttle = AdminGlobalThrottle(ceiling=3, window_seconds=60)
    assert (throttle.ceiling, throttle.window_seconds) == (3, 60)
