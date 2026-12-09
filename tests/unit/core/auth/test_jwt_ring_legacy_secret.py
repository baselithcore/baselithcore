"""``SECRET_KEY`` must stop being a permanent verification key under a ring.

With ``JWT_KEYS`` configured, a token without a ``kid`` was still verified
against ``SECRET_KEY``. Rotating through the ring therefore replaced the key
that *signs* while the leaked one kept *verifying*: the rotation never retired
it. ``JWT_ACCEPT_LEGACY_SECRET_KEY=false`` closes that, and a ring entry has to
be a real secret to begin with.
"""

from unittest.mock import AsyncMock, patch

import jwt as pyjwt
import pytest

from baselith.core.auth import _jwt_keys
from baselith.core.auth._jwt_keys import (
    MIN_HMAC_RING_KEY_CHARS,
    JWTKeyRing,
    validate_hmac_ring,
)
from baselith.core.auth.jwt import JWTHandler
from baselith.core.auth.types import InvalidTokenError
from baselith.core.config.token_lifecycle import TokenLifecycleConfig

LEAKED = "leaked-deployment-secret-with-thirty-two-chars-xx"
KEY_NEW = "ring-key-new-with-at-least-thirty-two-characters"
KEY_OLD = "ring-key-old-with-at-least-thirty-two-characters"


def _ring(**kwargs) -> JWTKeyRing:
    return JWTKeyRing(
        secret_key=LEAKED, keys={"new": KEY_NEW}, active_kid="new", **kwargs
    )


def _forge(key: str, **headers) -> str:
    return pyjwt.encode(
        {"sub": "attacker"}, key, algorithm="HS256", headers=headers or None
    )


# --------------------------------------------------------------------------- #
# The legacy path
# --------------------------------------------------------------------------- #


def test_default_keeps_verifying_kidless_tokens_against_the_secret():
    """Today's behaviour is the default: nothing breaks on upgrade."""
    assert _ring().decode(_forge(LEAKED))["sub"] == "attacker"


def test_a_leaked_secret_stops_verifying_once_legacy_acceptance_is_off():
    ring = _ring(accept_legacy_secret_key=False)
    with pytest.raises(pyjwt.InvalidTokenError):
        ring.decode(_forge(LEAKED))


def test_off_refuses_every_kidless_token_even_one_signed_by_a_ring_key():
    """No ``kid`` means it predates the ring or came from the old config."""
    ring = _ring(accept_legacy_secret_key=False)
    with pytest.raises(pyjwt.InvalidTokenError, match="no key id"):
        ring.decode(_forge(KEY_NEW))


def test_off_still_verifies_tokens_labelled_with_a_ring_key():
    ring = _ring(accept_legacy_secret_key=False)
    token = ring.encode({"sub": "u-1"})
    assert ring.decode(token)["sub"] == "u-1"


def test_off_does_not_let_the_secret_sign_a_labelled_token():
    """Labelling a forged token with a known ``kid`` does not help either."""
    ring = _ring(accept_legacy_secret_key=False)
    with pytest.raises(pyjwt.InvalidTokenError):
        ring.decode(_forge(LEAKED, kid="new"))


def test_off_retires_the_secret_even_when_a_peer_still_mints_kidless_tokens():
    old = JWTKeyRing(secret_key=LEAKED)  # a peer on the pre-ring config
    ring = _ring(accept_legacy_secret_key=False)
    with pytest.raises(pyjwt.InvalidTokenError):
        ring.decode(old.encode({"sub": "u-1"}))


def test_flag_is_moot_without_a_ring():
    """Nothing to rotate to: the deployment secret is the only key there is."""
    ring = JWTKeyRing(secret_key=LEAKED, accept_legacy_secret_key=False)
    assert ring.decode(_forge(LEAKED))["sub"] == "attacker"


def test_candidates_are_empty_when_the_legacy_path_is_closed():
    assert _ring(accept_legacy_secret_key=False).candidate_keys() == []
    assert len(_ring().candidate_keys()) == 2  # ring key + deployment secret


async def test_the_handler_reads_the_flag_from_the_lifecycle_config():
    with patch("baselith.core.auth.jwt.create_redis_client") as factory:
        factory.return_value = AsyncMock(
            get=AsyncMock(return_value=None),
            mget=AsyncMock(side_effect=lambda keys: [None] * len(keys)),
        )
        handler = JWTHandler(
            secret_key=LEAKED,
            keys={"new": KEY_NEW},
            active_kid="new",
            lifecycle=TokenLifecycleConfig(JWT_ACCEPT_LEGACY_SECRET_KEY=False),
        )
    with pytest.raises(InvalidTokenError):
        await handler.verify_token(_forge(LEAKED))
    assert (await handler.verify_token(handler.create_token("u-1"))).user_id == "u-1"


def test_the_flag_binds_the_documented_environment_variable(monkeypatch):
    monkeypatch.setenv("JWT_ACCEPT_LEGACY_SECRET_KEY", "false")
    assert TokenLifecycleConfig().jwt_accept_legacy_secret_key is False
    monkeypatch.delenv("JWT_ACCEPT_LEGACY_SECRET_KEY")
    assert TokenLifecycleConfig().jwt_accept_legacy_secret_key is True


# --------------------------------------------------------------------------- #
# Ring entries are secrets
# --------------------------------------------------------------------------- #


def test_a_short_hmac_ring_entry_is_refused_at_construction():
    with pytest.raises(ValueError, match="shorter than 32"):
        JWTKeyRing(secret_key=LEAKED, keys={"weak": "short"}, active_kid="weak")


def test_the_error_names_the_entry_but_never_its_material():
    secret = "twelve-chars"
    with pytest.raises(ValueError) as exc:
        JWTKeyRing(secret_key=LEAKED, keys={"weak": secret})
    assert "weak" in str(exc.value)
    assert secret not in str(exc.value)


def test_every_short_entry_is_named_in_one_error():
    with pytest.raises(ValueError, match=r"\['a', 'b'\]"):
        JWTKeyRing(
            secret_key=LEAKED,
            keys={"a": "x", "b": "y", "ok": KEY_NEW},
            active_kid="ok",
        )


def test_the_floor_is_exactly_thirty_two_characters():
    validate_hmac_ring({"k": "x" * MIN_HMAC_RING_KEY_CHARS}, "HS256")
    with pytest.raises(ValueError):
        validate_hmac_ring({"k": "x" * (MIN_HMAC_RING_KEY_CHARS - 1)}, "HS256")


def test_the_floor_applies_to_every_hmac_algorithm():
    with pytest.raises(ValueError):
        validate_hmac_ring({"k": "short"}, "HS512")


def test_asymmetric_rings_hold_public_keys_and_have_no_such_floor():
    validate_hmac_ring({"k": "pem"}, "EdDSA")  # no raise


# --------------------------------------------------------------------------- #
# The startup warning
# --------------------------------------------------------------------------- #


class _Recorder:
    def __init__(self) -> None:
        self.warnings: list[str] = []

    def warning(self, message, *args, **kwargs):
        self.warnings.append(message % args if args else message)

    def __getattr__(self, _name):
        return lambda *a, **k: None


def _build(monkeypatch, *, production: bool, **kwargs) -> list[str]:
    recorder = _Recorder()
    monkeypatch.setattr(_jwt_keys, "logger", recorder)
    monkeypatch.setattr(_jwt_keys, "is_production_env", lambda: production)
    keys = kwargs.pop("keys", {"new": KEY_NEW})
    JWTKeyRing(
        secret_key=LEAKED,
        keys=keys,
        active_kid="new" if keys else None,
        **kwargs,
    )
    return recorder.warnings


def test_production_warns_when_a_ring_still_accepts_the_legacy_secret(monkeypatch):
    warnings = _build(monkeypatch, production=True)
    assert len(warnings) == 1
    assert "JWT_ACCEPT_LEGACY_SECRET_KEY=false" in warnings[0]


def test_no_warning_once_the_legacy_path_is_closed(monkeypatch):
    assert _build(monkeypatch, production=True, accept_legacy_secret_key=False) == []


def test_no_warning_outside_production(monkeypatch):
    assert _build(monkeypatch, production=False) == []


def test_no_warning_without_a_ring(monkeypatch):
    assert _build(monkeypatch, production=True, keys={}) == []


def test_warning_never_contains_key_material(monkeypatch):
    text = " ".join(_build(monkeypatch, production=True))
    assert LEAKED not in text
    assert KEY_NEW not in text


def test_a_full_rotation_retires_the_old_key():
    """The documented procedure, end to end: old -> ring -> new -> flag off."""
    # Step 0: a single-secret deployment mints a kid-less token.
    before = JWTKeyRing(secret_key=KEY_OLD).encode({"sub": "u-1"})

    # Step 1: the ring arrives, keeping the old value as an entry.
    transitional = JWTKeyRing(
        secret_key=KEY_OLD,
        keys={"old": KEY_OLD, "new": KEY_NEW},
        active_kid="new",
    )
    assert transitional.decode(before)["sub"] == "u-1"

    # Step 2: tokens minted before the ring have expired; legacy path closed
    # and the old entry dropped.
    final = JWTKeyRing(
        secret_key=KEY_OLD,
        keys={"new": KEY_NEW},
        active_kid="new",
        accept_legacy_secret_key=False,
    )
    with pytest.raises(pyjwt.InvalidTokenError):
        final.decode(before)
    with pytest.raises(pyjwt.InvalidTokenError):
        final.decode(_forge(KEY_OLD, kid="old"))
