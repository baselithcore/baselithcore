"""Shared replay-ledger primitives (Redis ``SET NX EX`` and the selection rule)."""

from unittest.mock import MagicMock

import pytest

from baselith.core.security import replay_ledger
from baselith.core.security.replay_ledger import (
    DegradeNotice,
    RedisClaimLedger,
    ReplayLedgerUnavailableError,
    key_for,
    shared_redis_client,
)


class TestKeys:
    def test_parts_are_hashed_and_namespaced(self):
        key = key_for("totp-used", "alice@example.com", "42")
        assert key.startswith("baselith:replay:totp-used:")
        assert "alice" not in key

    def test_the_same_parts_give_the_same_key(self):
        assert key_for("n", "a", "b") == key_for("n", "a", "b")

    def test_parts_are_not_ambiguous(self):
        assert key_for("n", "a:b", "c") != key_for("n", "a", "b:c")

    def test_namespaces_do_not_collide(self):
        assert key_for("one", "x") != key_for("two", "x")


class TestClaim:
    def test_first_use_wins_and_a_second_is_refused(self, fake_sync_redis):
        ledger = RedisClaimLedger(fake_sync_redis, "ns")
        assert ledger.claim("sig", 60) is True
        assert ledger.claim("sig", 60) is False

    def test_the_claim_expires(self, fake_sync_redis):
        ledger = RedisClaimLedger(fake_sync_redis, "ns")
        ledger.claim("sig", 60)
        fake_sync_redis.now += 61
        assert ledger.claim("sig", 60) is True

    def test_a_non_positive_ttl_is_clamped_not_sent_as_forever(self, fake_sync_redis):
        RedisClaimLedger(fake_sync_redis, "ns").claim("sig", 0)
        (key,) = fake_sync_redis.keys()
        assert fake_sync_redis.ttl(key) == 1

    def test_an_unreachable_store_raises_with_the_type_name_only(self, fake_sync_redis):
        fake_sync_redis.fail = True
        with pytest.raises(ReplayLedgerUnavailableError) as exc:
            RedisClaimLedger(fake_sync_redis, "ns").claim("sig", 60)
        assert str(exc.value) == "ConnectionError"


class TestSelection:
    @staticmethod
    def _storage(monkeypatch, **fields):
        import baselith.core.config as config

        monkeypatch.setattr(config, "get_storage_config", lambda: MagicMock(**fields))

    def test_a_local_cache_backend_is_not_redis(self, monkeypatch):
        self._storage(
            monkeypatch,
            cache_backend="local",
            cache_redis_url="redis://localhost:6379/1",
        )
        assert shared_redis_client() is None

    def test_the_default_url_alone_is_not_a_signal(self, monkeypatch):
        self._storage(monkeypatch, cache_backend="", cache_redis_url="redis://x")
        assert shared_redis_client() is None

    def test_a_redis_backend_without_a_url_is_not_usable(self, monkeypatch):
        self._storage(monkeypatch, cache_backend="redis", cache_redis_url="")
        assert shared_redis_client() is None

    def test_a_redis_backend_yields_the_shared_pool_client(self, monkeypatch):
        sentinel = object()
        self._storage(
            monkeypatch, cache_backend="redis", cache_redis_url="redis://cache:6379/1"
        )
        import baselith.core.cache.redis_sync as redis_sync

        seen: list[str] = []
        monkeypatch.setattr(
            redis_sync,
            "create_sync_redis_client",
            lambda url, **kw: seen.append(url) or sentinel,
        )
        assert shared_redis_client() is sentinel
        assert seen == ["redis://cache:6379/1"]

    def test_a_client_that_cannot_be_built_falls_back_without_leaking_the_url(
        self, monkeypatch
    ):
        self._storage(
            monkeypatch,
            cache_backend="redis",
            cache_redis_url="redis://:hunter2@cache:6379/1",
        )
        import baselith.core.cache.redis_sync as redis_sync

        def boom(url, **kw):
            raise RuntimeError(f"cannot connect to {url}")

        monkeypatch.setattr(redis_sync, "create_sync_redis_client", boom)
        logged: list[str] = []

        class _Log:
            def warning(self, message, *args, **kwargs):
                logged.append(message % args)

        monkeypatch.setattr(replay_ledger, "logger", _Log())
        assert shared_redis_client() is None
        assert logged and "hunter2" not in " ".join(logged)
        assert "RuntimeError" in logged[0]


class TestDegradeNotice:
    def test_is_rate_limited(self, monkeypatch):
        logged: list[str] = []

        class _Log:
            def warning(self, message, *args, **kwargs):
                logged.append(message % args)

        monkeypatch.setattr(replay_ledger, "logger", _Log())
        clock = [1_000.0]
        monkeypatch.setattr(replay_ledger.time, "monotonic", lambda: clock[0])
        notice = DegradeNotice("Some guard")
        notice(ConnectionError("x"))
        notice(ConnectionError("x"))
        assert len(logged) == 1
        clock[0] += 61
        notice(ConnectionError("x"))
        assert len(logged) == 2
        assert "Some guard" in logged[0]
