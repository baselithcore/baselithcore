"""OIDC claim handling: ID tokens are not bearer credentials, tenant fails closed."""

import time
from unittest.mock import patch

import jwt as pyjwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from oidc_test_utils import (
    AUDIENCE,
    ISSUER,
    PREFIX,
    Recorder,
    make_config,
    make_token,
)

from baselith.core.auth._oidc_revocation import OIDCRevocationLedger, _MemoryStore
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
# (e) ID tokens
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "overrides",
    [{"at_hash": "abc"}, {"c_hash": "abc"}, {"typ": "ID"}, {"typ": "id"}],
)
async def test_a_token_that_says_it_is_an_id_token_is_refused(
    verifier, rsa_key, overrides
):
    with pytest.raises(InvalidTokenError, match="Invalid OIDC token"):
        await verifier.verify(make_token(rsa_key, **overrides))


@pytest.mark.parametrize("typ", ["id_token", "ID_TOKEN+JWT", "application/id+jwt"])
async def test_an_id_token_typ_header_is_refused(verifier, rsa_key, typ):
    with pytest.raises(InvalidTokenError):
        await verifier.verify(make_token(rsa_key, headers={"typ": typ}))


@pytest.mark.parametrize("typ", ["at+jwt", "application/at+jwt", "JWT"])
async def test_access_token_typ_headers_are_accepted(verifier, rsa_key, typ):
    assert (await verifier.verify(make_token(rsa_key, headers={"typ": typ}))).user_id


async def test_a_token_without_a_typ_is_accepted(verifier, rsa_key):
    """No marker means no verdict: tokens lacking ``typ`` keep working."""
    now = int(time.time())
    token = pyjwt.encode(
        {"sub": "u", "iss": ISSUER, "aud": AUDIENCE, "iat": now, "exp": now + 60},
        rsa_key,
        algorithm="RS256",
        headers={"typ": None},
    )
    assert "typ" not in pyjwt.get_unverified_header(token)
    assert (await verifier.verify(token)).user_id == "u"


async def test_a_keycloak_access_token_is_accepted(verifier, rsa_key):
    assert (await verifier.verify(make_token(rsa_key, typ="Bearer"))).user_id


# --------------------------------------------------------------------------- #
# (2.2b) Tenant claim
# --------------------------------------------------------------------------- #


@pytest.fixture
def tenant_verifier(rsa_key, ledger):
    v = _verifier(rsa_key, ledger, OIDC_TENANT_CLAIM="tenant")
    with patch.object(
        OIDCVerifier, "_resolve_signing_key", return_value=rsa_key.public_key()
    ):
        yield v


async def test_a_token_carrying_the_tenant_claim_lands_in_that_tenant(
    tenant_verifier, rsa_key
):
    assert (
        await tenant_verifier.verify(make_token(rsa_key, tenant="acme"))
    ).tenant_id == ("acme")


async def test_a_missing_tenant_claim_is_refused_not_defaulted(
    tenant_verifier, rsa_key, monkeypatch
):
    """Before: the identity landed in ``default``, the operator's own tenant."""
    recorder = Recorder()
    monkeypatch.setattr(
        "baselith.core.auth._oidc_claims.logger", recorder, raising=True
    )
    with pytest.raises(InvalidTokenError) as exc:
        await tenant_verifier.verify(make_token(rsa_key))
    # Generic text for the caller; the reason and the claim name for the log.
    assert str(exc.value) == "Invalid OIDC token"
    assert "tenant" not in str(exc.value)
    assert "oidc_tenant_claim_missing" in recorder.text()
    assert "'claim': 'tenant'" in recorder.text()


@pytest.mark.parametrize("value", ["", "   ", None, [], ["acme"], {"id": "acme"}, True])
async def test_an_unusable_tenant_claim_is_refused(tenant_verifier, rsa_key, value):
    with pytest.raises(InvalidTokenError, match="Invalid OIDC token"):
        await tenant_verifier.verify(make_token(rsa_key, tenant=value))


async def test_a_numeric_tenant_claim_is_accepted_as_text(tenant_verifier, rsa_key):
    assert (
        await tenant_verifier.verify(make_token(rsa_key, tenant=42))
    ).tenant_id == "42"


async def test_without_a_configured_tenant_claim_nothing_changes(verifier, rsa_key):
    """A single-tenant deployment never set the claim and is unaffected."""
    assert (await verifier.verify(make_token(rsa_key))).tenant_id == "default"
    assert (await verifier.verify(make_token(rsa_key, tenant="ignored"))).tenant_id == (
        "default"
    )
