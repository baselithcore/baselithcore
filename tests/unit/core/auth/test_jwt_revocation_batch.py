"""A verify-cache miss reads its whole revocation state in one Redis round trip.

The jti blacklist, the refresh-family blacklist and the user epoch used to be
three reads fanned out as three tasks. They are now one ``MGET``. The verdict
and its failure mode must be exactly what they were: any blacklist hit refuses
the token, a stale epoch refuses it, and a read that fails refuses it (nothing
is cached from a failure).
"""

from unittest.mock import patch

import pytest

from baselith.core.auth.jwt import JWTHandler
from baselith.core.auth.types import InvalidTokenError

SECRET = "batch-test-secret-with-at-least-thirty-two-chars"


class CountingRedis:
    """Dict-backed client that counts round trips per command."""

    def __init__(self) -> None:
        self.store: dict[str, bytes] = {}
        self.calls: list[tuple[str, tuple]] = []
        self.fail = False

    async def mget(self, keys):
        self.calls.append(("mget", tuple(keys)))
        if self.fail:
            raise ConnectionError("redis down")
        return [self.store.get(key) for key in keys]

    async def get(self, key):
        self.calls.append(("get", (key,)))
        if self.fail:
            raise ConnectionError("redis down")
        return self.store.get(key)

    async def incr(self, key):
        value = int(self.store.get(key, b"0")) + 1
        self.store[key] = str(value).encode()
        return value

    async def set(self, key, value, nx=False, ex=None):
        self.store[key] = value if isinstance(value, bytes) else str(value).encode()
        return True

    async def setex(self, key, ttl, value):
        self.store[key] = value


@pytest.fixture
def redis():
    return CountingRedis()


@pytest.fixture
def handler(redis):
    with patch("baselith.core.auth.jwt.create_redis_client", return_value=redis):
        return JWTHandler(secret_key=SECRET)


async def _access(handler, user="u-1"):
    return handler.create_token(
        user, token_epoch=await handler.current_user_epoch(user)
    )


async def test_an_access_token_costs_one_round_trip(handler, redis):
    token = await _access(handler)
    redis.calls.clear()

    await handler.verify_token(token)

    assert [name for name, _ in redis.calls] == ["mget"]
    (_, keys) = redis.calls[0]
    assert len(keys) == 2  # jti blacklist + user epoch
    assert keys[0].startswith(handler._blacklist_prefix)
    assert keys[1] == handler._epoch_prefix + "u-1"


async def test_a_refresh_token_adds_its_family_to_the_same_round_trip(handler, redis):
    token = await handler.issue_refresh_token("u-1")
    redis.calls.clear()

    await handler.verify_token(token, expected_type="refresh")

    assert [name for name, _ in redis.calls] == ["mget"]
    (_, keys) = redis.calls[0]
    assert len(keys) == 3  # jti + family + user epoch
    assert any(k.startswith(handler._family_blacklist_prefix) for k in keys)


async def test_a_blacklisted_jti_is_refused(handler, redis):
    token = await _access(handler)
    await handler.revoke_token(token)
    handler._verify_cache.clear()

    with pytest.raises(InvalidTokenError, match="revoked"):
        await handler.verify_token(token)


async def test_a_stale_epoch_is_refused(handler, redis):
    token = await _access(handler)
    await handler.bump_user_epoch("u-1")
    handler._verify_cache.clear()

    with pytest.raises(InvalidTokenError, match="invalidated"):
        await handler.verify_token(token)


async def test_a_failed_read_refuses_the_token_and_caches_nothing(handler, redis):
    token = await _access(handler)
    redis.fail = True

    with pytest.raises(ConnectionError):
        await handler.verify_token(token)
    assert handler._verify_cache == {}

    redis.fail = False  # Redis recovers: the token verifies again, from a clean slate
    assert (await handler.verify_token(token)).user_id == "u-1"


async def test_the_verify_cache_still_skips_redis_within_the_window(handler, redis):
    token = await _access(handler)
    await handler.verify_token(token)
    redis.calls.clear()

    await handler.verify_token(token)

    assert redis.calls == []


async def test_zero_disables_the_verify_cache(redis):
    from baselith.core.config.token_lifecycle import TokenLifecycleConfig

    with patch("baselith.core.auth.jwt.create_redis_client", return_value=redis):
        handler = JWTHandler(
            secret_key=SECRET,
            lifecycle=TokenLifecycleConfig(AUTH_REVOCATION_CACHE_SECONDS="0"),
        )
    token = await _access(handler)
    await handler.verify_token(token)
    redis.calls.clear()

    await handler.verify_token(token)

    assert [name for name, _ in redis.calls] == ["mget"]
