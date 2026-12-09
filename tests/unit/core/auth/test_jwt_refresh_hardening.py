"""Refresh-token rotation: epoch binding, atomic consumption, absolute lifetime.

Three holes in rotation, each pinned here:

* a refresh token carried no epoch, so "sign out everywhere" never reached it and
  every access token a rotation minted was immune to later bumps;
* consuming a token was read-then-write, so two concurrent rotations of one
  token both succeeded and reuse detection never fired;
* every rotation granted a fresh lifetime with no ceiling, so a stolen token
  that was used before it expired never died.
"""

import asyncio
import time
from unittest.mock import patch

import jwt as pyjwt
import pytest

from baselith.core.auth.jwt import JWTHandler
from baselith.core.auth.types import AuthRole, InvalidTokenError, TokenExpiredError
from baselith.core.config.token_lifecycle import (
    TokenLifecycleConfig,
    get_token_lifecycle_config,
)

SECRET = "refresh-hardening-secret-with-at-least-thirty-two-chars"
DAY = 86_400


class FakeRedis:
    """Async Redis stand-in: get/set(NX, EX)/setex/incr over a dict.

    ``get`` yields to the event loop so concurrent callers genuinely interleave
    between a read and the write that follows it - the race under test.
    """

    def __init__(self) -> None:
        self.store: dict[str, bytes] = {}
        self.fail_set = False

    async def get(self, key):
        await asyncio.sleep(0)
        return self.store.get(key)

    async def mget(self, keys):
        await asyncio.sleep(0)
        return [self.store.get(key) for key in keys]

    async def setex(self, key, ttl, value):
        self.store[key] = value

    async def set(self, key, value, nx=False, ex=None):
        if self.fail_set:
            raise ConnectionError("redis down")
        await asyncio.sleep(0)
        if nx and key in self.store:
            return None
        self.store[key] = value if isinstance(value, bytes) else str(value).encode()
        return True

    async def incr(self, key):
        value = int(self.store.get(key, b"0")) + 1
        self.store[key] = str(value).encode()
        return value


@pytest.fixture
def redis():
    return FakeRedis()


def _handler(redis, **lifecycle) -> JWTHandler:
    config = TokenLifecycleConfig(**lifecycle)
    with patch("baselith.core.auth.jwt.create_redis_client", return_value=redis):
        return JWTHandler(secret_key=SECRET, lifecycle=config)


@pytest.fixture
def handler(redis):
    return _handler(redis)


def _claims(token: str) -> dict:
    return pyjwt.decode(token, SECRET, algorithms=["HS256"])


def _legacy_refresh(*, iat: int, family: str | None = "fam-1", **extra) -> str:
    """A refresh token as minted before epochs and family origins existed."""
    claims = {
        "sub": "u1",
        "iat": iat,
        "exp": iat + 7 * DAY,
        "jti": f"jti-{iat}",
        "type": "refresh",
        **extra,
    }
    if family:
        claims["family"] = family
    return pyjwt.encode(claims, SECRET, algorithm="HS256")


# --------------------------------------------------------------------------- #
# (a) Epoch binding
# --------------------------------------------------------------------------- #


async def test_issued_refresh_token_carries_the_current_epoch(handler):
    await handler.bump_user_epoch("u1")
    token = await handler.issue_refresh_token("u1")
    assert _claims(token)["tv"] == 1


async def test_refresh_token_records_when_its_lineage_began(handler):
    before = int(time.time())
    claims = _claims(await handler.issue_refresh_token("u1"))
    assert before <= claims["family_iat"] <= int(time.time())


async def test_sign_out_everywhere_stops_a_stolen_refresh_token(handler):
    """The reported hole: the bump never reached refresh tokens."""
    stolen = await handler.issue_refresh_token("u1")
    await handler.bump_user_epoch("u1")
    with pytest.raises(InvalidTokenError, match="invalidated"):
        await handler.rotate_refresh_token(stolen)


async def test_rotation_is_not_answered_from_the_verify_cache(handler):
    """A cached verification skips the epoch read; rotation must not trust it."""
    token = await handler.issue_refresh_token("u1")
    await handler.verify_token(token, expected_type="refresh")  # warms the cache
    await handler.bump_user_epoch("u1")
    with pytest.raises(InvalidTokenError):
        await handler.rotate_refresh_token(token)


async def test_tokens_minted_by_rotation_carry_the_epoch(handler):
    await handler.bump_user_epoch("u1")
    access, refresh = await handler.rotate_refresh_token(
        await handler.issue_refresh_token("u1")
    )
    assert _claims(access)["tv"] == 1
    assert _claims(refresh)["tv"] == 1


async def test_access_token_from_rotation_is_covered_by_a_later_bump(handler):
    """Before: it carried no ``tv`` and stayed valid forever."""
    access, _ = await handler.rotate_refresh_token(
        await handler.issue_refresh_token("u1")
    )
    assert (await handler.verify_token(access)).user_id == "u1"

    await handler.bump_user_epoch("u1")
    handler._verify_cache.clear()
    with pytest.raises(InvalidTokenError, match="invalidated"):
        await handler.verify_token(access)


async def test_refresh_token_from_rotation_is_covered_by_a_later_bump(handler):
    _, refresh = await handler.rotate_refresh_token(
        await handler.issue_refresh_token("u1")
    )
    await handler.bump_user_epoch("u1")
    with pytest.raises(InvalidTokenError, match="invalidated"):
        await handler.rotate_refresh_token(refresh)


async def test_bump_records_when_it_happened(handler, redis):
    await handler.bump_user_epoch("u1")
    assert int(redis.store[handler._revoked_at_prefix + "u1"]) <= int(time.time())


# --- tokens minted before this change carry no ``tv`` ----------------------- #


async def test_legacy_refresh_token_rotates_while_the_user_was_never_bumped(handler):
    legacy = _legacy_refresh(iat=int(time.time()) - 3600)
    access, refresh = await handler.rotate_refresh_token(legacy)
    # ...and what it mints is protected from then on.
    assert _claims(access)["tv"] == 0
    assert _claims(refresh)["tv"] == 0


async def test_legacy_refresh_token_is_refused_once_the_user_was_bumped(handler):
    legacy = _legacy_refresh(iat=int(time.time()) - 3600)
    await handler.bump_user_epoch("u1")
    with pytest.raises(InvalidTokenError, match="invalidated"):
        await handler.rotate_refresh_token(legacy)


async def test_legacy_refresh_token_is_refused_when_the_bump_cannot_be_dated(
    handler, redis
):
    """Counter moved but no timestamp on record: refuse rather than guess."""
    redis.store[handler._epoch_prefix + "u1"] = b"3"
    legacy = _legacy_refresh(iat=int(time.time()) - 3600)
    with pytest.raises(InvalidTokenError, match="invalidated"):
        await handler.rotate_refresh_token(legacy)


async def test_untagged_refresh_token_minted_after_the_bump_still_works(handler, redis):
    """A caller that does not stamp ``tv`` must not be locked out after a bump.

    Only a token that predates the invalidation is refused; one minted later
    cannot have been in the hands of whoever the bump was aimed at.
    """
    now = int(time.time())
    redis.store[handler._epoch_prefix + "u1"] = b"2"
    redis.store[handler._revoked_at_prefix + "u1"] = str(now - 100).encode()

    before = _legacy_refresh(iat=now - 200, family="fam-old")
    after = _legacy_refresh(iat=now - 50, family="fam-new")

    with pytest.raises(InvalidTokenError, match="invalidated"):
        await handler.rotate_refresh_token(before)
    access, _ = await handler.rotate_refresh_token(after)
    assert _claims(access)["tv"] == 2


async def test_untagged_access_tokens_are_unchanged(handler):
    """Only refresh tokens get the stricter legacy rule: no extra Redis read."""
    token = handler.create_token("u1", roles={AuthRole.USER})
    await handler.bump_user_epoch("u1")
    handler._verify_cache.clear()
    assert (await handler.verify_token(token)).user_id == "u1"


async def test_malformed_epoch_claim_is_a_refusal_not_a_crash(handler):
    token = _legacy_refresh(iat=int(time.time()) - 60, tv="not-a-number")
    with pytest.raises(InvalidTokenError):
        await handler.rotate_refresh_token(token)


# --------------------------------------------------------------------------- #
# (b) Atomic consumption
# --------------------------------------------------------------------------- #


async def test_concurrent_rotations_of_one_token_cannot_both_succeed(handler):
    """The race: both passed the blacklist read before either wrote."""
    token = await handler.issue_refresh_token("victim")

    results = await asyncio.gather(
        handler.rotate_refresh_token(token),
        handler.rotate_refresh_token(token),
        return_exceptions=True,
    )

    winners = [r for r in results if isinstance(r, tuple)]
    losers = [r for r in results if isinstance(r, InvalidTokenError)]
    assert len(winners) == 1
    assert len(losers) == 1


async def test_losing_the_race_revokes_the_whole_family(handler):
    token = await handler.issue_refresh_token("victim")
    results = await asyncio.gather(
        handler.rotate_refresh_token(token),
        handler.rotate_refresh_token(token),
        return_exceptions=True,
    )
    winner = next(r for r in results if isinstance(r, tuple))

    # The surviving descendant is dead too: whoever won, the lineage was
    # exposed to two holders.
    handler._verify_cache.clear()
    with pytest.raises(InvalidTokenError, match="family"):
        await handler.verify_token(winner[1], expected_type="refresh")


async def test_a_consumed_token_stays_consumed_for_its_whole_lifetime(handler, redis):
    token = await handler.issue_refresh_token("u1")
    jti = _claims(token)["jti"]
    await handler.rotate_refresh_token(token)
    assert handler._blacklist_prefix + jti in redis.store


async def test_rotation_fails_closed_when_the_consume_cannot_be_written(handler, redis):
    """No tokens rather than tokens whose single use was never recorded."""
    token = await handler.issue_refresh_token("u1")
    redis.fail_set = True
    with pytest.raises(ConnectionError):
        await handler.rotate_refresh_token(token)


async def test_token_without_a_jti_cannot_be_made_single_use(handler):
    now = int(time.time())
    token = pyjwt.encode(
        {"sub": "u1", "iat": now, "exp": now + 3600, "type": "refresh"},
        SECRET,
        algorithm="HS256",
    )
    with pytest.raises(InvalidTokenError, match="cannot be rotated"):
        await handler.rotate_refresh_token(token)


# --------------------------------------------------------------------------- #
# (c) Absolute lifetime
# --------------------------------------------------------------------------- #


def test_absolute_lifetime_defaults_to_thirty_days(redis):
    assert get_token_lifecycle_config().jwt_refresh_absolute_lifetime_days == 30
    with patch("baselith.core.auth.jwt.create_redis_client", return_value=redis):
        assert JWTHandler(secret_key=SECRET)._refresh_absolute_lifetime == 30 * DAY


async def test_rotation_keeps_the_original_login_time(redis):
    handler = _handler(redis, JWT_REFRESH_ABSOLUTE_LIFETIME_DAYS=10)
    first = await handler.issue_refresh_token("u1")
    origin = _claims(first)["family_iat"]
    _, second = await handler.rotate_refresh_token(first)
    assert _claims(second)["family_iat"] == origin


async def test_a_token_never_claims_more_than_its_lineage_may_have(redis):
    handler = _handler(redis, JWT_REFRESH_ABSOLUTE_LIFETIME_DAYS=2)
    claims = _claims(await handler.issue_refresh_token("u1"))
    # Default refresh lifetime is 7 days; the cap wins.
    assert claims["exp"] - claims["family_iat"] <= 2 * DAY
    assert claims["exp"] == claims["family_iat"] + 2 * DAY


async def test_rotation_past_the_absolute_lifetime_is_refused(redis):
    now = int(time.time())
    # Minted by a deployment with no cap: exp is still in the future.
    uncapped = _handler(redis, JWT_REFRESH_ABSOLUTE_LIFETIME_DAYS=0)
    old = uncapped.create_refresh_token("u1", family_started_at=now - 3 * DAY)
    assert _claims(old)["exp"] > now

    capped = _handler(redis, JWT_REFRESH_ABSOLUTE_LIFETIME_DAYS=2)
    with pytest.raises(TokenExpiredError, match="maximum lifetime"):
        await capped.rotate_refresh_token(old)


async def test_a_refused_rotation_does_not_consume_the_token(redis):
    now = int(time.time())
    uncapped = _handler(redis, JWT_REFRESH_ABSOLUTE_LIFETIME_DAYS=0)
    old = uncapped.create_refresh_token("u1", family_started_at=now - 3 * DAY)
    jti = _claims(old)["jti"]
    capped = _handler(redis, JWT_REFRESH_ABSOLUTE_LIFETIME_DAYS=2)
    with pytest.raises(TokenExpiredError):
        await capped.rotate_refresh_token(old)
    assert capped._blacklist_prefix + jti not in redis.store


async def test_zero_disables_the_absolute_lifetime(redis):
    handler = _handler(redis, JWT_REFRESH_ABSOLUTE_LIFETIME_DAYS=0)
    old = handler.create_refresh_token(
        "u1", family_started_at=int(time.time()) - 400 * DAY
    )
    _, new = await handler.rotate_refresh_token(old)
    assert new


async def test_legacy_token_without_a_family_origin_is_measured_from_its_iat(redis):
    handler = _handler(redis, JWT_REFRESH_ABSOLUTE_LIFETIME_DAYS=30)
    iat = int(time.time()) - 3600
    _, new = await handler.rotate_refresh_token(_legacy_refresh(iat=iat))
    assert _claims(new)["family_iat"] == iat


def test_family_origin_cannot_be_forged_through_extra_claims(handler):
    token = handler.create_refresh_token("u1", extra_claims={"family_iat": 1, "tv": 99})
    claims = _claims(token)
    assert claims["family_iat"] == claims["iat"]
    assert "tv" not in claims


async def test_new_settings_reach_the_handler_through_the_override_scope(redis):
    from baselith.core.config import override_config

    with override_config(TokenLifecycleConfig(JWT_REFRESH_ABSOLUTE_LIFETIME_DAYS=3)):
        with patch("baselith.core.auth.jwt.create_redis_client", return_value=redis):
            handler = JWTHandler(secret_key=SECRET)
    assert handler._refresh_absolute_lifetime == 3 * DAY
