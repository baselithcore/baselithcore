"""A federated token that just verified is not re-verified for a few seconds.

Same contract as the local JWT verify cache and the API-key denylist cache:
bounded by ``AUTH_REVOCATION_CACHE_SECONDS`` and by the token's own ``exp``, a
local revocation evicts at once, a failure is never remembered. The revocation
state (deny-list entry + per-user stamp) is read in one round trip.
"""

import asyncio
import time
from unittest.mock import patch

import jwt as pyjwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from oidc_test_utils import PREFIX, BrokenStore, EpochStore, make_config, make_token

from baselith.core.auth._oidc_revocation import OIDCRevocationLedger, _MemoryStore
from baselith.core.auth._verify_cache import VerifiedTokenCache
from baselith.core.auth.oidc import OIDCVerifier
from baselith.core.auth.types import InvalidTokenError
from baselith.core.config.token_lifecycle import TokenLifecycleConfig


@pytest.fixture(scope="module")
def rsa_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


class CountingStore:
    """Memory store that counts the reads a verification makes."""

    def __init__(self) -> None:
        self.inner = _MemoryStore()
        self.reads: list[tuple[str, int]] = []

    async def get(self, key):
        self.reads.append(("get", 1))
        return await self.inner.get(key)

    async def mget(self, keys):
        self.reads.append(("mget", len(keys)))
        return await self.inner.mget(keys)

    async def set(self, key, value, **kwargs):
        return await self.inner.set(key, value, **kwargs)


def _verifier(store, *, seconds: float = 5.0) -> OIDCVerifier:
    ledger = OIDCRevocationLedger(store=store, cache_prefix=PREFIX)
    lifecycle = TokenLifecycleConfig(AUTH_REVOCATION_CACHE_SECONDS=str(seconds))
    return OIDCVerifier(config=make_config(), lifecycle=lifecycle, ledger=ledger)


@pytest.fixture
def signing(rsa_key):
    with patch.object(
        OIDCVerifier, "_resolve_signing_key", return_value=rsa_key.public_key()
    ) as resolve:
        yield resolve


async def test_a_repeat_request_skips_the_whole_verification(rsa_key, signing):
    store = CountingStore()
    verifier = _verifier(store)
    token = make_token(rsa_key)

    first = await verifier.verify(token)
    second = await verifier.verify(token)

    assert second is first
    assert signing.call_count == 1
    assert len(store.reads) == 1


async def test_the_miss_reads_deny_list_and_stamp_in_one_round_trip(rsa_key, signing):
    store = CountingStore()
    verifier = _verifier(store)

    await verifier.verify(make_token(rsa_key))

    assert store.reads == [("mget", 2)]


class Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


async def test_an_expired_window_verifies_again(rsa_key, signing):
    clock = Clock()
    verifier = _verifier(CountingStore())
    verifier._cache = VerifiedTokenCache(5.0, clock=clock)
    token = make_token(rsa_key)

    await verifier.verify(token)
    clock.now += 4.9
    await verifier.verify(token)
    assert signing.call_count == 1

    clock.now += 0.2
    await verifier.verify(token)
    assert signing.call_count == 2


async def test_it_never_outlives_the_token(rsa_key, signing):
    store = CountingStore()
    verifier = _verifier(store)
    token = make_token(rsa_key, exp=int(time.time()) + 1)

    await verifier.verify(token)
    (deadline,) = [d for _, d in verifier._cache._entries.values()]

    assert deadline - time.monotonic() <= 1.0 + 0.05


async def test_zero_disables_the_cache(rsa_key, signing):
    store = CountingStore()
    verifier = _verifier(store, seconds=0)
    token = make_token(rsa_key)

    await verifier.verify(token)
    await verifier.verify(token)

    assert signing.call_count == 2
    assert len(verifier._cache) == 0


async def test_a_local_revoke_token_evicts_immediately(rsa_key, signing):
    verifier = _verifier(CountingStore())
    token = make_token(rsa_key)
    await verifier.verify(token)

    assert await verifier.revoke_token(token) is True

    with pytest.raises(InvalidTokenError, match="revoked"):
        await verifier.verify(token)


async def test_a_local_revoke_user_evicts_immediately(rsa_key, signing):
    verifier = _verifier(CountingStore())
    token = make_token(rsa_key)
    await verifier.verify(token)
    await asyncio.sleep(1.1)  # the stamp is whole seconds: the token must predate it

    assert await verifier.revoke_user("okta|123") is True

    with pytest.raises(InvalidTokenError, match="revoked"):
        await verifier.verify(token)


async def test_a_revocation_during_an_inflight_verification_is_not_overwritten(
    rsa_key, signing
):
    gate = asyncio.Event()
    store = CountingStore()
    real_mget = store.mget

    async def slow_mget(keys):
        values = await real_mget(keys)  # read taken before the revocation
        await gate.wait()
        return values

    store.mget = slow_mget
    verifier = _verifier(store)
    token = make_token(rsa_key)

    inflight = asyncio.create_task(verifier.verify(token))
    await asyncio.sleep(0.05)
    verifier.invalidate_cache()  # a local revocation lands meanwhile
    gate.set()
    await inflight

    assert len(verifier._cache) == 0  # the stale verdict was not stored


async def test_an_unreadable_store_is_not_remembered(rsa_key, signing):
    verifier = _verifier(BrokenStore())
    token = make_token(rsa_key)

    with pytest.raises(InvalidTokenError):
        await verifier.verify(token)
    assert len(verifier._cache) == 0

    verifier._ledger = OIDCRevocationLedger(store=_MemoryStore(), cache_prefix=PREFIX)
    assert (await verifier.verify(token)).user_id == "okta|123"


async def test_a_rejected_token_is_not_remembered(rsa_key, signing):
    verifier = _verifier(CountingStore())
    token = make_token(rsa_key)
    await verifier.revoke_token(token)

    for _ in range(2):
        with pytest.raises(InvalidTokenError):
            await verifier.verify(token)
    assert len(verifier._cache) == 0


async def test_a_revocation_elsewhere_is_seen_after_the_window(rsa_key, signing):
    clock = Clock()
    store = CountingStore()
    verifier = _verifier(store)
    verifier._cache = VerifiedTokenCache(5.0, clock=clock)
    token = make_token(rsa_key)
    claims = pyjwt.decode(token, options={"verify_signature": False})
    await verifier.verify(token)

    # Another worker denied the token directly in the shared store.
    await OIDCRevocationLedger(store=store.inner, cache_prefix=PREFIX).deny_token(
        issuer=claims["iss"],
        jti=claims["jti"],
        token=token,
        ttl_seconds=60,  # gitleaks:allow (fake fixture)
    )

    assert (await verifier.verify(token)).user_id == "okta|123"  # inside the bound
    clock.now += 5.0
    with pytest.raises(InvalidTokenError, match="revoked"):
        await verifier.verify(token)


def test_the_cache_is_bounded():
    cache = VerifiedTokenCache(5.0, max_entries=3)
    began = cache.begin()
    user = object()
    for i in range(10):
        cache.put(f"t{i}", user, time.time() + 60, began)  # type: ignore[arg-type]
    assert len(cache) == 3
    assert cache.get("t9") is user
    assert cache.get("t0") is None


def test_epoch_store_helper_still_exposes_mget():
    # oidc_test_utils stores are the ledger's collaborators: they must offer mget.
    assert hasattr(EpochStore(_MemoryStore()), "mget")
