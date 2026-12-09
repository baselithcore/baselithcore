"""Local revocation of federated (OIDC) tokens.

A federated token could not be revoked: ``AuthManager.revoke_token`` logged
"Token revoked" while the verifier never looked at any deny-list, and
``revoke_user_tokens`` bumped an epoch the IdP's tokens do not carry.
"""

import time
from unittest.mock import MagicMock, patch

import jwt as pyjwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from oidc_test_utils import (
    AUDIENCE,
    ISSUER,
    PREFIX,
    BrokenStore,
    EpochStore,
    make_config,
    make_token,
)

from baselith.core.auth._oidc_revocation import (
    OIDCRevocationLedger,
    RevocationStoreError,
    _MemoryStore,
)
from baselith.core.auth.oidc import OIDCVerifier
from baselith.core.auth.types import InvalidTokenError


@pytest.fixture(scope="module")
def rsa_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def store():
    return _MemoryStore()


@pytest.fixture
def ledger(store):
    return OIDCRevocationLedger(store=store, cache_prefix=PREFIX)


def _verifier(rsa_key, ledger, **config) -> OIDCVerifier:
    return OIDCVerifier(config=make_config(**config), ledger=ledger)


@pytest.fixture
def verifier(rsa_key, ledger):
    v = _verifier(rsa_key, ledger)
    with patch.object(
        OIDCVerifier, "_resolve_signing_key", return_value=rsa_key.public_key()
    ):
        yield v


# --------------------------------------------------------------------------- #
# (d) Local revocation
# --------------------------------------------------------------------------- #


async def test_a_revoked_token_stops_verifying(verifier, rsa_key):
    token = make_token(rsa_key)
    assert (await verifier.verify(token)).user_id == "okta|123"

    assert await verifier.revoke_token(token) is True
    with pytest.raises(InvalidTokenError, match="revoked"):
        await verifier.verify(token)


async def test_revoking_one_token_leaves_the_users_others(verifier, rsa_key):
    revoked, other = make_token(rsa_key), make_token(rsa_key)
    await verifier.revoke_token(revoked)
    assert (await verifier.verify(other)).user_id == "okta|123"


async def test_a_token_without_a_jti_is_revoked_by_its_digest(verifier, rsa_key):
    token = make_token(rsa_key, drop=("jti",))
    await verifier.revoke_token(token)
    with pytest.raises(InvalidTokenError, match="revoked"):
        await verifier.verify(token)
    # A different token (RS256 is deterministic: same claims, same string).
    other = make_token(rsa_key, drop=("jti",), exp=int(time.time()) + 7200)
    assert (await verifier.verify(other)).user_id


async def test_the_deny_list_cannot_be_used_to_blacklist_someone_elses_jti(
    verifier, rsa_key
):
    """Revocation needs a *valid* token: a forged one naming a victim's jti is
    refused rather than recorded."""
    victim = make_token(rsa_key, jti="victim-jti")
    forged = pyjwt.encode(
        {
            "sub": "attacker",
            "iss": ISSUER,
            "aud": AUDIENCE,
            "exp": int(time.time()) + 600,
            "jti": "victim-jti",
        },
        "k" * 32,
        algorithm="HS256",
        headers={"kid": "k1"},
    )
    with patch.object(
        OIDCVerifier,
        "_resolve_signing_key",
        return_value=rsa_key.public_key(),
    ):
        assert await verifier.revoke_token(forged) is False
    assert (await verifier.verify(victim)).user_id == "okta|123"


async def test_revoking_an_expired_token_is_a_no_op_that_succeeds(verifier, rsa_key):
    now = int(time.time())
    expired = make_token(rsa_key, iat=now - 100, exp=now - 10)
    # Not a valid token any more: nothing to deny, nothing to report as done.
    assert await verifier.revoke_token(expired) is False


async def test_the_deny_entry_lives_until_the_token_would_have_expired(
    verifier, rsa_key, store
):
    recorded = {}
    original = store.set

    async def spy(key, value, ex=None):
        recorded[key] = ex
        return await original(key, value, ex=ex)

    store.set = spy
    await verifier.revoke_token(make_token(rsa_key, exp=int(time.time()) + 900))
    (ttl,) = recorded.values()
    assert 890 <= ttl <= 900


async def test_revoke_user_refuses_tokens_issued_before_it(verifier, rsa_key, store):
    now = int(time.time())
    older = make_token(rsa_key, iat=now - 120)
    assert await verifier.revoke_user("okta|123") is True
    # The stamp has second resolution: a token issued in the same second is
    # refused too, which is the safe side.
    with pytest.raises(InvalidTokenError, match="revoked"):
        await verifier.verify(older)


async def test_a_token_issued_after_the_revocation_is_accepted(
    verifier, rsa_key, store
):
    now = int(time.time())
    await store.set(f"{PREFIX}:jwt_user_revoked_at:okta|123", str(now - 100))
    assert (await verifier.verify(make_token(rsa_key, iat=now - 50))).user_id
    with pytest.raises(InvalidTokenError):
        await verifier.verify(make_token(rsa_key, iat=now - 150))


async def test_revocation_is_scoped_to_one_user(verifier, rsa_key):
    await verifier.revoke_user("someone-else")
    assert (await verifier.verify(make_token(rsa_key))).user_id == "okta|123"


async def test_a_token_that_cannot_say_when_it_was_issued_is_refused(
    verifier, rsa_key, store
):
    await store.set(f"{PREFIX}:jwt_user_revoked_at:okta|123", str(int(time.time())))
    with pytest.raises(InvalidTokenError):
        await verifier.verify(make_token(rsa_key, drop=("iat",)))


async def test_an_unreadable_stamp_is_not_read_as_never_revoked(
    verifier, rsa_key, store
):
    await store.set(f"{PREFIX}:jwt_user_revoked_at:okta|123", "garbage")
    with pytest.raises(InvalidTokenError):
        await verifier.verify(make_token(rsa_key))


async def test_the_shared_epoch_bump_reaches_federated_tokens(rsa_key):
    """``revoke_user_tokens`` writes the stamp the verifier reads: no second call."""
    from baselith.core.auth.jwt import JWTHandler

    shared = _MemoryStore()
    with patch("baselith.core.auth.jwt.create_redis_client", return_value=shared):
        handler = JWTHandler(secret_key="s" * 40)
    handler._redis = EpochStore(shared)
    ledger = OIDCRevocationLedger(
        store=shared, cache_prefix=handler._epoch_prefix.split(":jwt_user_epoch:")[0]
    )
    v = _verifier(rsa_key, ledger)
    token = make_token(rsa_key, iat=int(time.time()) - 60)
    with patch.object(
        OIDCVerifier, "_resolve_signing_key", return_value=rsa_key.public_key()
    ):
        assert (await v.verify(token)).user_id == "okta|123"
        assert await handler.bump_user_epoch("okta|123") == 1
        # The bump is another worker's write here, so this verifier sees it once
        # its short verify window has elapsed (see test_oidc_verify_cache.py).
        v.invalidate_cache()
        with pytest.raises(InvalidTokenError, match="revoked"):
            await v.verify(token)


async def test_an_unreachable_store_refuses_themake_token(rsa_key):
    v = _verifier(rsa_key, OIDCRevocationLedger(store=BrokenStore(), cache_prefix="t"))
    with patch.object(
        OIDCVerifier, "_resolve_signing_key", return_value=rsa_key.public_key()
    ):
        with pytest.raises(InvalidTokenError, match="Unable to verify"):
            await v.verify(make_token(rsa_key))


async def test_an_unreachable_store_reports_a_failed_revocation(rsa_key):
    v = _verifier(rsa_key, OIDCRevocationLedger(store=BrokenStore(), cache_prefix="t"))
    with patch.object(
        OIDCVerifier, "_resolve_signing_key", return_value=rsa_key.public_key()
    ):
        assert await v.revoke_token(make_token(rsa_key)) is False
    assert await v.revoke_user("okta|123") is False


def test_a_full_memory_store_refuses_new_revocations_instead_of_forgetting(
    monkeypatch,
):
    import asyncio

    from baselith.core.auth import _oidc_revocation

    monkeypatch.setattr(_oidc_revocation, "_MEMORY_MAX_ENTRIES", 2)
    memory = _MemoryStore()

    async def fill():
        await memory.set("a", b"1", ex=1000)
        await memory.set("b", b"1", ex=1000)
        with pytest.raises(RevocationStoreError):
            await memory.set("c", b"1", ex=1000)
        assert await memory.get("a") == b"1"

    asyncio.run(fill())


def test_without_a_redis_backend_the_ledger_is_per_process(monkeypatch):
    from baselith.core.auth import _oidc_revocation

    monkeypatch.setattr(
        _oidc_revocation, "get_storage_config", lambda: MagicMock(cache_backend="local")
    )
    assert isinstance(OIDCRevocationLedger()._client(), _MemoryStore)


async def test_a_redis_backend_that_cannot_be_built_is_an_error_not_a_fallback(
    monkeypatch,
):
    from baselith.core.auth import _oidc_revocation

    monkeypatch.setattr(
        _oidc_revocation, "get_storage_config", lambda: MagicMock(cache_backend="redis")
    )
    monkeypatch.setattr(
        _oidc_revocation,
        "create_redis_client",
        MagicMock(side_effect=RuntimeError("redis package is not installed.")),
    )
    ledger = OIDCRevocationLedger()
    with pytest.raises(RevocationStoreError):
        await ledger.is_revoked(
            issuer=ISSUER, jti="j", token="t", user_id="u", issued_at=1
        )
