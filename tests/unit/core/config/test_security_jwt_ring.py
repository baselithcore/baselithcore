"""A too-short HMAC ring entry fails when the config is built, not at first use.

Every entry of a ``JWT_KEYS`` ring can sign tokens the deployment accepts, so a
short one is a short secret. The ring is checked when ``JWTHandler`` is built
too; checking it here makes ``baselith doctor`` and a plain config load refuse
it as well.
"""

from __future__ import annotations

import pytest

from baselith.core.config.security import SecurityConfig

_GOOD = "y" * 48


def _build(ring: str) -> SecurityConfig:
    return SecurityConfig(
        _env_file=None,
        SECRET_KEY="x" * 40,
        JWT_KEYS=ring,
        JWT_ACTIVE_KID="k2",
    )


def test_a_short_entry_is_refused_and_named_by_its_kid_only():
    with pytest.raises(ValueError) as caught:
        _build(f"k1=short-secret,k2={_GOOD}")

    assert "k1" in str(caught.value)
    assert "short-secret" not in str(caught.value)


def test_a_ring_of_long_entries_builds():
    assert _build(f"k1={_GOOD},k2={_GOOD}").jwt_keys is not None


def test_no_ring_means_nothing_to_check():
    config = SecurityConfig(_env_file=None, SECRET_KEY="x" * 40)

    assert config.jwt_keys is None
