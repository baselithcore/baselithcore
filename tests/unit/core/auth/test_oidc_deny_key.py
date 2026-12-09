"""What a federated token is denied *as*.

A deny entry is only worth something if the holder cannot step around it. Every
token the verifier accepts has a signature segment the holder can rewrite
without breaking the signature (non-canonical base64url trailing bits, ``=``
padding, junk characters base64 decoding skips, ECDSA's ``(r, s)`` / ``(r, n-s)``
twin), so a key derived from the token *string* - or from the signature bytes -
lets a revoked token back in with one edited character. The key therefore comes
from what the signature covers: the provider's own identifier when it sends one
(``jti``, Entra's ``uti``), otherwise the signed header and payload.
"""

import time
from unittest.mock import patch

import jwt as pyjwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from jwt.utils import base64url_decode, base64url_encode
from oidc_test_utils import (
    AUDIENCE,
    ISSUER,
    PREFIX,
    make_config,
    make_token,
)

from baselith.core.auth._oidc_revocation import OIDCRevocationLedger, _MemoryStore
from baselith.core.auth.oidc import OIDCVerifier
from baselith.core.auth.types import InvalidTokenError

_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
# The order of the P-256 group: ``(r, s)`` and ``(r, N - s)`` both verify.
_P256_ORDER = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551


@pytest.fixture(scope="module")
def rsa_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture(scope="module")
def ec_key():
    return ec.generate_private_key(ec.SECP256R1())


@pytest.fixture
def store():
    return _MemoryStore()


@pytest.fixture
def ledger(store):
    return OIDCRevocationLedger(store=store, cache_prefix=PREFIX)


def _verifier(key, ledger, **config) -> OIDCVerifier:
    return OIDCVerifier(config=make_config(**config), ledger=ledger)


def _accepts(token, key, algorithm="RS256") -> bool:
    try:
        pyjwt.decode(
            token,
            key.public_key(),
            algorithms=[algorithm],
            audience=AUDIENCE,
            issuer=ISSUER,
        )
    except pyjwt.InvalidTokenError:
        return False
    return True


def _last_character_candidates(token) -> list[str]:
    """Every token that differs from ``token`` only in its last character.

    Whether the installed library still verifies them depends on its version
    (PyJWT 2.15 stopped accepting non-canonical trailing bits), so the deny key,
    which never asks the library, is checked against all of them.
    """
    return [token[:-1] + c for c in _ALPHABET if c != token[-1]]


def _last_character_variants(token, key) -> list[str]:
    """Every last-character edit that the installed library still verifies."""
    return [t for t in _last_character_candidates(token) if _accepts(t, key)]


def _signature_edits(token) -> list[str]:
    """Spellings of the signature segment a base64 decoder may skip over."""
    head, payload, signature = token.split(".")
    edits = (signature + "=", signature + "==", signature[:5] + "$$$$" + signature[5:])
    return [".".join([head, payload, edit]) for edit in edits]


def _other_spellings(token, key) -> list[str]:
    """Every other spelling of the token the installed library verifies.

    What a holder can still present depends on the library: older PyJWT accepts
    15 last-character edits, padding and junk; newer versions accept fewer. The
    tests that need a real spelling take it from here and skip, rather than
    pass vacuously, when the library accepts none.
    """
    candidates = [*_last_character_candidates(token), *_signature_edits(token)]
    return [t for t in candidates if t != token and _accepts(t, key)]


def _require_a_spelling(token, key) -> list[str]:
    spellings = _other_spellings(token, key)
    if not spellings:
        pytest.skip("the installed PyJWT verifies no other spelling of a signature")
    return spellings


def _key(ledger, token, *, jti=None, uti=None) -> str:
    return ledger._deny_key(ISSUER, jti, uti, token)


def _high_s_twin(token) -> str:
    """The same ES256 token with its signature's ``s`` replaced by ``N - s``."""
    head, payload, signature = token.split(".")
    raw = base64url_decode(signature)
    r, s = raw[:32], int.from_bytes(raw[32:], "big")
    twin = r + (_P256_ORDER - s).to_bytes(32, "big")
    return ".".join([head, payload, base64url_encode(twin).decode()])


# --------------------------------------------------------------------------- #
# A token without jti/uti: keyed on what the signature covers
# --------------------------------------------------------------------------- #


def test_the_last_character_variants_are_really_accepted_by_the_library(rsa_key):
    """Guards the tests below against passing vacuously."""
    token = make_token(rsa_key, drop=("jti",))
    # 256 signature bytes end in a group of 2 base64 characters: 4 spare bits, so
    # a library that ignores them accepts 15 other spellings of the last
    # character, and one that checks them accepts none (PyJWT 2.15 and later).
    # Anything in between would be a decoder this module has no model of.
    assert len(_last_character_variants(token, rsa_key)) in (0, 15)


def test_every_last_character_variant_has_the_same_deny_key(rsa_key, ledger):
    token = make_token(rsa_key, drop=("jti",))
    candidates = _last_character_candidates(token)
    assert len(candidates) == len(_ALPHABET) - 1
    assert {_key(ledger, t) for t in [token, *candidates]} == {_key(ledger, token)}


@pytest.mark.parametrize(
    "edit",
    [
        pytest.param(lambda sig: sig + "=", id="padding"),
        pytest.param(lambda sig: sig + "==", id="double-padding"),
        pytest.param(lambda sig: sig[:5] + "$$$$" + sig[5:], id="junk-characters"),
    ],
)
def test_other_signature_edits_map_to_one_key(rsa_key, ledger, edit):
    """Whether or not the installed library still verifies the edit."""
    token = make_token(rsa_key, drop=("jti",))
    head, payload, signature = token.split(".")
    twin = ".".join([head, payload, edit(signature)])
    assert twin != token
    assert _key(ledger, twin) == _key(ledger, token)


def test_the_ecdsa_twin_signature_maps_to_the_same_deny_key(ec_key, ledger):
    """ECDSA is malleable: a different signature that verifies, no key needed."""
    now = int(time.time())
    token = pyjwt.encode(
        {"sub": "u", "iss": ISSUER, "aud": AUDIENCE, "iat": now, "exp": now + 600},
        ec_key,
        algorithm="ES256",
        headers={"kid": "e1"},
    )
    twin = _high_s_twin(token)
    assert twin != token and _accepts(twin, ec_key, "ES256")
    assert _key(ledger, twin) == _key(ledger, token)


def test_different_tokens_do_not_share_a_deny_key(rsa_key, ledger):
    a = make_token(rsa_key, drop=("jti",))
    b = make_token(rsa_key, drop=("jti",), exp=int(time.time()) + 7200)
    assert _key(ledger, a) != _key(ledger, b)


def test_the_key_depends_on_the_issuer(rsa_key, ledger):
    token = make_token(rsa_key, drop=("jti",))
    assert ledger._deny_key(ISSUER, None, None, token) != ledger._deny_key(
        "https://other.example", None, None, token
    )


def test_a_string_that_is_not_a_jwt_still_gets_a_key(ledger):
    """The ledger can be called directly; it must not raise on odd input."""
    assert _key(ledger, "not-a-jwt") != _key(ledger, "not-another")
    assert _key(ledger, "") != _key(ledger, "x")


async def test_a_revoked_token_without_a_jti_is_refused_in_every_variant(
    rsa_key, ledger
):
    v = _verifier(rsa_key, ledger)
    token = make_token(rsa_key, drop=("jti",))
    variants = _require_a_spelling(token, rsa_key)
    with patch.object(
        OIDCVerifier, "_resolve_signing_key", return_value=rsa_key.public_key()
    ):
        assert (await v.verify(token)).user_id == "okta|123"
        assert await v.revoke_token(token) is True
        for candidate in [token, *variants]:
            with pytest.raises(InvalidTokenError, match="revoked"):
                await v.verify(candidate)


async def test_revoking_a_variant_revokes_the_original_too(rsa_key, ledger):
    """The holder may present either spelling to ``revoke_token``."""
    v = _verifier(rsa_key, ledger)
    token = make_token(rsa_key, drop=("jti",))
    (variant, *_) = _require_a_spelling(token, rsa_key)
    with patch.object(
        OIDCVerifier, "_resolve_signing_key", return_value=rsa_key.public_key()
    ):
        assert await v.revoke_token(variant) is True
        with pytest.raises(InvalidTokenError, match="revoked"):
            await v.verify(token)


async def test_a_revoked_ecdsa_token_stays_revoked_under_its_twin(ec_key, ledger):
    v = _verifier(ec_key, ledger, OIDC_ALGORITHMS="ES256")
    now = int(time.time())
    token = pyjwt.encode(
        {"sub": "u", "iss": ISSUER, "aud": AUDIENCE, "iat": now, "exp": now + 600},
        ec_key,
        algorithm="ES256",
        headers={"kid": "e1"},
    )
    with patch.object(
        OIDCVerifier, "_resolve_signing_key", return_value=ec_key.public_key()
    ):
        assert (await v.verify(token)).user_id == "u"
        assert await v.revoke_token(token) is True
        with pytest.raises(InvalidTokenError, match="revoked"):
            await v.verify(_high_s_twin(token))


# --------------------------------------------------------------------------- #
# jti, then uti, when the provider sends one
# --------------------------------------------------------------------------- #


def test_a_jti_keys_the_entry_whatever_the_token_looks_like(ledger):
    assert _key(ledger, "one", jti="abc") == _key(ledger, "two", jti="abc")
    assert _key(ledger, "one", jti="abc") != _key(ledger, "one", jti="abd")


def test_a_uti_keys_the_entry_when_there_is_no_jti(ledger):
    assert _key(ledger, "one", uti="u-1") == _key(ledger, "two", uti="u-1")
    assert _key(ledger, "one", uti="u-1") != _key(ledger, "one", uti="u-2")
    assert _key(ledger, "one", uti="u-1") != _key(ledger, "one")


def test_the_jti_wins_over_the_uti(ledger):
    assert _key(ledger, "t", jti="j", uti="u") == _key(ledger, "t", jti="j")
    assert _key(ledger, "t", jti="j", uti="u") == _key(ledger, "x", jti="j", uti="v")


def test_a_jti_and_a_uti_with_the_same_text_are_different_entries(ledger):
    assert _key(ledger, "t", jti="same") != _key(ledger, "t", uti="same")


async def test_a_token_with_a_uti_is_revoked_by_it(rsa_key, ledger):
    """Entra access tokens carry ``uti``, not ``jti``."""
    v = _verifier(rsa_key, ledger)
    token = make_token(rsa_key, drop=("jti",), uti="entra-unique-id")
    variants = _require_a_spelling(token, rsa_key)
    other = make_token(rsa_key, drop=("jti",), uti="a-different-token")
    with patch.object(
        OIDCVerifier, "_resolve_signing_key", return_value=rsa_key.public_key()
    ):
        assert await v.revoke_token(token) is True
        for candidate in [token, *variants]:
            with pytest.raises(InvalidTokenError, match="revoked"):
                await v.verify(candidate)
        assert (await v.verify(other)).user_id == "okta|123"


async def test_the_stored_entry_for_a_uti_token_is_the_uti_key(rsa_key, ledger, store):
    v = _verifier(rsa_key, ledger)
    token = make_token(rsa_key, drop=("jti",), uti="entra-unique-id")
    with patch.object(
        OIDCVerifier, "_resolve_signing_key", return_value=rsa_key.public_key()
    ):
        await v.revoke_token(token)
    assert await store.get(_key(ledger, "ignored", uti="entra-unique-id")) == b"1"


# --------------------------------------------------------------------------- #
# The per-user stamp is untouched
# --------------------------------------------------------------------------- #


async def test_the_user_stamp_still_refuses_a_token_without_any_identifier(
    rsa_key, ledger, store
):
    v = _verifier(rsa_key, ledger)
    now = int(time.time())
    await store.set(f"{PREFIX}:jwt_user_revoked_at:okta|123", str(now - 100))
    older = make_token(rsa_key, drop=("jti",), iat=now - 150)
    (variant, *_) = _require_a_spelling(older, rsa_key)
    newer = make_token(rsa_key, drop=("jti",), iat=now - 50)
    with patch.object(
        OIDCVerifier, "_resolve_signing_key", return_value=rsa_key.public_key()
    ):
        for candidate in (older, variant):
            with pytest.raises(InvalidTokenError, match="revoked"):
                await v.verify(candidate)
        # Issued after the stamp: admitted, as before.
        assert (await v.verify(newer)).user_id == "okta|123"
