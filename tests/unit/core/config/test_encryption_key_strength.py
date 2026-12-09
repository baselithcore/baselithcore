"""A weak ``DATA_ENCRYPTION_KEYS`` entry is reported, never refused or re-derived.

A short passphrase derives a valid AES key, and existing ciphertext depends on
that derivation, so the configuration may only say so — naming the key id and
never the value — and must keep building.
"""

from __future__ import annotations

import base64
import logging

import pytest

from baselith.core.config.security import SecurityConfig
from baselith.core.security.encryption import FieldEncryptor

_LOGGER = "baselith.core.config._encryption_keys"
_SECRET = "k" * 48
_STRONG = base64.urlsafe_b64encode(bytes(range(32))).decode()
_LONG_PASSPHRASE = "a-sufficiently-long-passphrase-for-testing"


def _build(keys: str, **extra: str) -> SecurityConfig:
    return SecurityConfig(
        _env_file=None, SECRET_KEY=_SECRET, DATA_ENCRYPTION_KEYS=keys, **extra
    )


def _records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == _LOGGER]


class TestReporting:
    def test_a_short_passphrase_warns_outside_production(self, caplog, monkeypatch):
        monkeypatch.setenv("APP_ENV", "development")
        with caplog.at_level(logging.WARNING, logger=_LOGGER):
            _build("weak:hunter2")
        records = _records(caplog)
        assert [r.levelno for r in records] == [logging.WARNING]
        assert "'weak'" in records[0].getMessage()

    def test_a_short_passphrase_is_an_error_in_production(self, caplog, monkeypatch):
        monkeypatch.setenv("APP_ENV", "production")
        with caplog.at_level(logging.WARNING, logger=_LOGGER):
            _build("weak:hunter2")
        assert [r.levelno for r in _records(caplog)] == [logging.ERROR]

    def test_the_value_never_reaches_the_log(self, caplog, monkeypatch):
        monkeypatch.setenv("APP_ENV", "production")
        with caplog.at_level(logging.DEBUG, logger=_LOGGER):
            _build("weak:hunter2-distinctive-marker")
        assert "distinctive-marker" not in caplog.text
        assert "hunter2" not in caplog.text

    def test_each_weak_key_is_named(self, caplog, monkeypatch):
        monkeypatch.setenv("APP_ENV", "development")
        with caplog.at_level(logging.WARNING, logger=_LOGGER):
            _build(f"a:short1,b:{_STRONG},c:short2,d:{_LONG_PASSPHRASE}")
        named = {r.args[0] for r in _records(caplog)}
        assert named == {"a", "c"}

    def test_a_bare_value_is_reported_under_the_default_id(self, caplog, monkeypatch):
        monkeypatch.setenv("APP_ENV", "development")
        with caplog.at_level(logging.WARNING, logger=_LOGGER):
            _build("hunter2")
        assert [r.args[0] for r in _records(caplog)] == ["default"]

    @pytest.mark.parametrize(
        "keys",
        [f"k1:{_STRONG}", f"k1:{_LONG_PASSPHRASE}", "k1:" + "x" * 32, ""],
    )
    def test_strong_or_absent_keys_are_silent(self, caplog, monkeypatch, keys):
        monkeypatch.setenv("APP_ENV", "production")
        with caplog.at_level(logging.DEBUG, logger=_LOGGER):
            _build(keys)
        assert _records(caplog) == []

    def test_a_standard_base64_key_is_not_weak(self, caplog, monkeypatch):
        monkeypatch.setenv("APP_ENV", "production")
        standard = base64.b64encode(bytes([251, 255] * 16)).decode()
        with caplog.at_level(logging.DEBUG, logger=_LOGGER):
            _build(f"k1:{standard}")
        assert _records(caplog) == []


class TestDerivationIsUntouched:
    def test_a_reported_key_still_decrypts_old_ciphertext(self):
        # Token written by the pre-hardening encryptor under the weak key.
        legacy = (
            "enc:v1:weak:dJHSEGsaJypX8WjBu9vw7XJjTKlUORA7-KuJ6O0qZ3HsEtSEZDOxFoSzKJ5s"
            "JqST-b0="
        )
        cfg = _build("weak:hunter2")
        encryptor = FieldEncryptor.from_keys(dict(cfg.data_encryption_keys))
        assert encryptor.decrypt(legacy) == "legacy-short-key-value"

    def test_the_active_key_check_still_refuses_an_unknown_id(self):
        with pytest.raises(ValueError, match="DATA_ENCRYPTION_ACTIVE_KEY_ID"):
            _build(f"k1:{_STRONG}", DATA_ENCRYPTION_ACTIVE_KEY_ID="ghost")

    def test_the_config_still_builds_with_only_weak_keys(self):
        assert list(_build("weak:hunter2").data_encryption_keys) == ["weak"]
