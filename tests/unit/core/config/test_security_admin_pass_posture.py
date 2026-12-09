"""Production does not run on a short plaintext ``ADMIN_PASS``.

``ADMIN_PASS`` is compared as plaintext, with no KDF. A short one is
brute-forceable from a single leaked comparison oracle or config dump, so in
production it is refused unless ``ADMIN_PASS_HASHED`` (Argon2id / PBKDF2) is
set, which then governs. A longer plaintext password still works but is called
out, because it sits in the environment in the clear.
"""

from __future__ import annotations

import logging

import pytest

from baselith.core.config._security_posture import MIN_PLAINTEXT_ADMIN_PASS_CHARS
from baselith.core.config.security import SecurityConfig

_SECRET = "k" * 48
_SHORT = "Tr0ub4dor&3xyz!"  # 15 characters
_LONG = "correct-horse-battery-staple"
_HASHED = "$argon2id$v=19$m=19456,t=2,p=1$c29tZXNhbHQ$ZGlnZXN0ZGlnZXN0ZGlnZXN0"


def _build(**env: str) -> SecurityConfig:
    values = {"SECRET_KEY": _SECRET}
    values.update(env)
    return SecurityConfig(_env_file=None, **values)


def test_the_floor_is_sixteen_characters() -> None:
    assert MIN_PLAINTEXT_ADMIN_PASS_CHARS == 16
    assert len(_SHORT) == 15


class TestProduction:
    @pytest.fixture(autouse=True)
    def _production(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("APP_ENV", "production")

    def test_a_short_plaintext_password_refuses_to_start(self) -> None:
        with pytest.raises(ValueError, match="ADMIN_PASS_HASHED"):
            _build(ADMIN_PASS=_SHORT)

    def test_the_refusal_never_echoes_the_password(self) -> None:
        with pytest.raises(ValueError) as refused:
            _build(ADMIN_PASS=_SHORT)
        assert _SHORT not in str(refused.value)

    def test_exactly_sixteen_characters_is_accepted(self) -> None:
        _build(ADMIN_PASS="a1" * 8)

    def test_a_short_password_is_accepted_when_a_hash_governs(self) -> None:
        config = _build(ADMIN_PASS=_SHORT, ADMIN_PASS_HASHED=_HASHED)
        assert config.admin_pass_hashed is not None

    def test_a_hash_alone_is_accepted(self) -> None:
        _build(ADMIN_PASS_HASHED=_HASHED)

    def test_no_admin_credential_at_all_is_accepted(self) -> None:
        _build()

    def test_a_long_plaintext_password_logs_an_error_but_starts(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.ERROR):
            _build(ADMIN_PASS=_LONG)
        errors = [r for r in caplog.records if r.levelno == logging.ERROR]
        assert len(errors) == 1
        assert "ADMIN_PASS_HASHED" in errors[0].getMessage()
        assert _LONG not in errors[0].getMessage()

    def test_a_hash_that_governs_logs_no_error(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.ERROR):
            _build(ADMIN_PASS=_LONG, ADMIN_PASS_HASHED=_HASHED)
        assert [r for r in caplog.records if r.levelno == logging.ERROR] == []


class TestOutsideProduction:
    @pytest.fixture(autouse=True)
    def _development(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("APP_ENV", "development")

    def test_a_short_plaintext_password_still_works(self) -> None:
        assert _build(ADMIN_PASS=_SHORT).admin_pass is not None

    def test_nothing_is_logged(self, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level(logging.WARNING):
            _build(ADMIN_PASS=_LONG)
        assert "ADMIN_PASS_HASHED" not in caplog.text
