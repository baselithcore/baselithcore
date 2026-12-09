"""An unedited ``.env.example`` must not boot a production deployment.

``cp .env.example .env`` leaves ``SECRET_KEY`` at a 47-character placeholder
(past the length floor) and the API keys / admin password at ``__CHANGE_ME__``.
Production refuses those; other environments are allowed to run on them, loudly,
so the quickstart keeps working.
"""

from __future__ import annotations

import logging

import pytest

from baselith.core.config._security_posture import is_template_placeholder
from baselith.core.config.security import SecurityConfig

_REAL_SECRET = "k" * 48
_PLACEHOLDER = "__CHANGE_ME__"
_TEMPLATE_SECRET_KEY = "__CHANGE_ME_GENERATE_WITH_openssl_rand_hex_32__"


def _build(**env: str) -> SecurityConfig:
    values = {"SECRET_KEY": _REAL_SECRET}
    values.update(env)
    return SecurityConfig(_env_file=None, **values)


class TestPredicate:
    @pytest.mark.parametrize(
        "value",
        [
            "__CHANGE_ME__",
            "__change_me__",
            "  __Change_Me__  ",
            _TEMPLATE_SECRET_KEY,
            "changeme",
            "CHANGE_ME",
            "todo",
            "dummy",
        ],
    )
    def test_template_values_are_placeholders(self, value):
        assert is_template_placeholder(value)

    @pytest.mark.parametrize(
        "value",
        ["", "   ", None, _REAL_SECRET, "my-changeme-team-key-0123456789abcdef"],
    )
    def test_real_or_unset_values_are_not(self, value):
        assert not is_template_placeholder(value)


class TestProduction:
    @pytest.fixture(autouse=True)
    def _production(self, monkeypatch):
        monkeypatch.setenv("APP_ENV", "production")

    def test_the_template_secret_key_is_refused(self):
        with pytest.raises(ValueError, match="SECRET_KEY"):
            _build(SECRET_KEY=_TEMPLATE_SECRET_KEY)

    @pytest.mark.parametrize(
        ("setting", "value"),
        [
            ("API_KEYS_USER", _PLACEHOLDER),
            ("API_KEYS_ADMIN", _PLACEHOLDER),
            ("API_KEYS_JOB", _PLACEHOLDER),
            ("API_KEYS_SCOPED", f"{_PLACEHOLDER}=chat:write"),
            ("ADMIN_PASS", _PLACEHOLDER),
            ("METRICS_PASSWORD", _PLACEHOLDER),
        ],
    )
    def test_every_credential_class_is_checked(self, setting, value):
        with pytest.raises(ValueError, match=setting):
            _build(**{setting: value})

    def test_one_placeholder_among_real_keys_is_still_refused(self):
        with pytest.raises(ValueError, match="API_KEYS_ADMIN"):
            _build(API_KEYS_ADMIN=f"{_REAL_SECRET},{_PLACEHOLDER}")

    def test_the_refusal_names_the_setting_never_the_value(self):
        with pytest.raises(ValueError) as caught:
            _build(API_KEYS_ADMIN=_PLACEHOLDER)

        assert _PLACEHOLDER not in str(caught.value)

    def test_real_credentials_boot(self):
        config = _build(
            API_KEYS_ADMIN=_REAL_SECRET, ADMIN_PASS="a-real-passphrase-0123"
        )

        assert config.secret_key is not None

    def test_an_unrecognised_environment_is_production(self, monkeypatch):
        """The framework's rule: what it cannot classify gets the hardened posture."""
        monkeypatch.setenv("APP_ENV", "docker")

        with pytest.raises(ValueError, match="API_KEYS_USER"):
            _build(API_KEYS_USER=_PLACEHOLDER)


class TestOutsideProduction:
    @pytest.fixture(autouse=True)
    def _development(self, monkeypatch):
        monkeypatch.setenv("APP_ENV", "development")

    def test_the_quickstart_runs_but_says_so(self, caplog):
        with caplog.at_level(logging.WARNING):
            config = _build(
                SECRET_KEY=_TEMPLATE_SECRET_KEY,
                API_KEYS_ADMIN=_PLACEHOLDER,
                ADMIN_PASS=_PLACEHOLDER,
            )

        assert config.secret_key is not None
        text = " ".join(record.getMessage() for record in caplog.records)
        assert "SECRET_KEY" in text
        assert "API_KEYS_ADMIN" in text
        assert _PLACEHOLDER not in text


class TestRefusalLeaksNothing:
    def test_a_real_credential_next_to_a_bad_one_is_not_echoed(self, monkeypatch):
        """Pydantic prints the input dict of a failed validation; not for credentials."""
        monkeypatch.setenv("APP_ENV", "production")
        real_hash = "a-real-admin-hash-value-0001"

        with pytest.raises(ValueError) as caught:
            _build(API_KEYS_ADMIN=_PLACEHOLDER, ADMIN_PASS_HASHED=real_hash)

        assert real_hash not in str(caught.value)
        assert _REAL_SECRET not in str(caught.value)
