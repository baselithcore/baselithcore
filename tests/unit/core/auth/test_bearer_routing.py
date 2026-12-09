"""A bearer that cannot be a local token goes straight to the identity provider.

With OIDC on, every federated request used to try the local verifier first: a
header parse, a doomed signature check and a ``jwt_verification_failed``
WARNING per request, before the provider's key was even looked at. The token's
own (unverified) header settles the question for free: a different ``alg``, or a
``kid`` the local key ring does not hold, cannot verify locally.
"""

import logging
from unittest.mock import AsyncMock, patch

import jwt as pyjwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from oidc_test_utils import make_config, make_token

from baselith.core.auth._jwt_keys import JWTKeyRing
from baselith.core.auth.manager import AuthManager
from baselith.core.auth.oidc import OIDCVerifier
from baselith.core.auth.types import AuthRole


@pytest.fixture(scope="module")
def rsa_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def manager():
    with patch("baselith.core.auth.jwt.create_redis_client") as factory:
        redis = AsyncMock()
        redis.get.return_value = None
        redis.mget.side_effect = lambda keys: [None] * len(keys)
        factory.return_value = redis
        yield AuthManager(config=make_config())


@pytest.fixture
def idp(rsa_key):
    with patch.object(
        OIDCVerifier, "_resolve_signing_key", return_value=rsa_key.public_key()
    ) as resolve:
        yield resolve


async def test_a_federated_token_never_touches_the_local_verifier(
    manager, rsa_key, idp, caplog
):
    token = make_token(rsa_key)
    with (
        patch.object(manager.jwt, "verify_token", AsyncMock()) as local,
        caplog.at_level(logging.DEBUG),
    ):
        user = await manager.authenticate(f"Bearer {token}")

    assert user.user_id == "okta|123"
    local.assert_not_awaited()
    assert "jwt_verification_failed" not in caplog.text


async def test_a_local_token_still_verifies_locally(manager, idp):
    token = await manager.create_token("local-user", roles={AuthRole.USER})

    with patch.object(manager.oidc, "verify", AsyncMock()) as federated:
        user = await manager.authenticate(f"Bearer {token}")

    assert user.user_id == "local-user"
    federated.assert_not_awaited()


async def test_a_forged_local_looking_token_is_still_judged_locally_first(
    manager, rsa_key, idp
):
    good = await manager.create_token("local-user", roles={AuthRole.USER})
    tampered = good[:-4] + "AAAA"  # HS256 header: could be ours, so it is checked

    with patch.object(
        manager.jwt, "verify_token", AsyncMock(side_effect=ValueError("bad"))
    ) as local:
        user = await manager.authenticate(f"Bearer {tampered}")

    local.assert_awaited_once()
    assert not user.is_authenticated


async def test_a_malformed_bearer_is_left_to_the_local_verifier(manager):
    with patch.object(
        manager.jwt, "verify_token", AsyncMock(side_effect=ValueError("bad"))
    ) as local:
        user = await manager.authenticate("Bearer not-a-jwt")

    local.assert_awaited_once()
    assert not user.is_authenticated


async def test_a_success_is_not_logged_at_info(manager, rsa_key, idp, caplog):
    token = make_token(rsa_key)
    with caplog.at_level(logging.INFO):
        await manager.authenticate(f"Bearer {token}")

    assert "OIDC Authentication successful" not in caplog.text


def test_the_key_ring_names_what_it_could_have_issued(rsa_key):
    ring = JWTKeyRing(secret_key="s" * 40, algorithm="HS256")
    hs = pyjwt.encode({"sub": "a"}, "s" * 40, algorithm="HS256")
    rs = pyjwt.encode({"sub": "a"}, rsa_key, algorithm="RS256")
    assert ring.could_have_issued(hs) is True
    assert ring.could_have_issued(rs) is False  # wrong algorithm
    assert ring.could_have_issued("garbage") is True  # let the real decode say why


def test_a_kid_outside_a_configured_ring_cannot_be_local():
    ring = JWTKeyRing(
        secret_key="s" * 40,
        algorithm="HS256",
        keys={"k1": "a" * 40, "k2": "b" * 40},
        active_kid="k1",
    )
    known = pyjwt.encode(
        {"sub": "a"}, "a" * 40, algorithm="HS256", headers={"kid": "k1"}
    )
    unknown = pyjwt.encode(
        {"sub": "a"}, "z" * 40, algorithm="HS256", headers={"kid": "zz"}
    )
    assert ring.could_have_issued(known) is True
    assert ring.could_have_issued(unknown) is False


async def test_revoking_a_users_tokens_evicts_the_local_and_federated_caches(
    manager, rsa_key, idp
):
    local = await manager.create_token("local-user", roles={AuthRole.USER})
    federated = make_token(rsa_key)
    await manager.authenticate(f"Bearer {local}")
    await manager.authenticate(f"Bearer {federated}")
    assert len(manager.jwt._verify_cache) == 1
    assert len(manager.oidc._cache) == 1

    with patch.object(manager.jwt, "bump_user_epoch", AsyncMock(return_value=2)):
        await manager.revoke_user_tokens("local-user")

    assert len(manager.jwt._verify_cache) == 0
    assert len(manager.oidc._cache) == 0
