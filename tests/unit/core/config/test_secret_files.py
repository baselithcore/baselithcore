"""``<NAME>_FILE`` supplies the framework's own credentials.

``SECRETS_BACKEND=file`` only ever reached connector credentials: ``SecurityConfig``
bound ``SECRET_KEY`` and friends straight from ``os.environ``, so a deployment
that mounted its secrets as files had nothing to point the framework at. The
``_FILE`` indirection closes that, and every way it can go wrong must refuse to
start rather than quietly run on a different credential.
"""

from __future__ import annotations

import logging
import os
import stat
from pathlib import Path

import pytest
from pydantic import SecretStr

from baselith.core.config import override_config
from baselith.core.config._secret_files import (
    MAX_SECRET_FILE_BYTES,
    SecretFileError,
    file_secret_variables,
    read_secret_file,
)
from baselith.core.config.security import SecurityConfig
from baselith.core.config.storage import StorageConfig

_LOGGER = "baselith.core.config._secret_files"
_SECRET = "s3cr3t-" + "k" * 48
_REPO = Path(__file__).resolve().parents[4]


@pytest.fixture(autouse=True)
def _environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APP_ENV", "development")
    for name in file_secret_variables(SecurityConfig) + file_secret_variables(
        StorageConfig
    ):
        monkeypatch.delenv(name, raising=False)


def _write(path: Path, content: bytes | str, mode: int = 0o600) -> Path:
    path.write_bytes(content.encode() if isinstance(content, str) else content)
    path.chmod(mode)
    return path


def _security(**kwargs: str) -> SecurityConfig:
    return SecurityConfig(_env_file=None, **kwargs)


class TestSecurityConfigReadsTheFile:
    def test_secret_key_comes_from_the_file_when_the_variable_is_unset(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.delenv("SECRET_KEY", raising=False)
        monkeypatch.setenv(
            "SECRET_KEY_FILE", str(_write(tmp_path / "k", _SECRET + "\n"))
        )
        config = _security()
        assert isinstance(config.secret_key, SecretStr)
        assert config.secret_key.get_secret_value() == _SECRET

    def test_without_the_file_the_key_is_still_required(self, monkeypatch):
        monkeypatch.delenv("SECRET_KEY", raising=False)
        with pytest.raises(ValueError, match="SECRET_KEY"):
            _security()

    def test_a_blank_variable_counts_as_unset(self, tmp_path, monkeypatch):
        # Compose and Helm render an absent value as ``SECRET_KEY=``.
        monkeypatch.setenv("SECRET_KEY", "   ")
        monkeypatch.setenv("SECRET_KEY_FILE", str(_write(tmp_path / "k", _SECRET)))
        assert _security().secret_key.get_secret_value() == _SECRET

    def test_the_variable_wins_and_the_clash_is_logged(
        self, tmp_path, monkeypatch, caplog
    ):
        monkeypatch.setenv("SECRET_KEY", "v" * 48)
        monkeypatch.setenv("SECRET_KEY_FILE", str(_write(tmp_path / "k", _SECRET)))
        with caplog.at_level(logging.WARNING, logger=_LOGGER):
            config = _security()
        assert config.secret_key.get_secret_value() == "v" * 48
        assert "SECRET_KEY and SECRET_KEY_FILE are both set" in caplog.text
        assert _SECRET not in caplog.text

    def test_a_constructor_argument_still_wins(self, tmp_path, monkeypatch):
        monkeypatch.delenv("SECRET_KEY", raising=False)
        monkeypatch.setenv("SECRET_KEY_FILE", str(_write(tmp_path / "k", _SECRET)))
        assert _security(SECRET_KEY="c" * 48).secret_key.get_secret_value() == "c" * 48

    @pytest.mark.parametrize(
        ("variable", "content", "read"),
        [
            ("ADMIN_PASS_FILE", "p" * 20, lambda c: c.admin_pass),
            ("ADMIN_PASS_HASHED_FILE", "h" * 20, lambda c: c.admin_pass_hashed),
            ("METRICS_PASSWORD_FILE", "m" * 20, lambda c: c.metrics_password),
            ("JWT_SIGNING_KEY_FILE", "j" * 20, lambda c: c.jwt_signing_key),
            ("JWT_KEYS_FILE", "kid1=" + "k" * 32, lambda c: c.jwt_keys),
        ],
    )
    def test_each_scalar_credential_binds(
        self, tmp_path, monkeypatch, variable, content, read
    ):
        monkeypatch.setenv(variable, str(_write(tmp_path / "f", content + "\n")))
        assert read(_security(SECRET_KEY=_SECRET)).get_secret_value() == content

    @pytest.mark.parametrize(
        ("variable", "attribute"),
        [
            ("API_KEYS_USER_FILE", "api_keys_user"),
            ("API_KEYS_ADMIN_FILE", "api_keys_admin"),
            ("API_KEYS_JOB_FILE", "api_keys_job"),
        ],
    )
    def test_api_key_sets_are_parsed_like_the_environment_form(
        self, tmp_path, monkeypatch, variable, attribute
    ):
        monkeypatch.setenv(
            variable, str(_write(tmp_path / "f", "a" * 40 + "," + "b" * 40))
        )
        keys = {
            s.get_secret_value()
            for s in getattr(_security(SECRET_KEY=_SECRET), attribute)
        }
        assert keys == {"a" * 40, "b" * 40}

    def test_scoped_keys_and_the_encryption_ring_are_parsed(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setenv(
            "API_KEYS_SCOPED_FILE",
            str(_write(tmp_path / "s", "k" * 40 + "=chat:read|chat:write")),
        )
        monkeypatch.setenv(
            "DATA_ENCRYPTION_KEYS_FILE",
            str(_write(tmp_path / "e", "v1:" + "e" * 40 + "\n")),
        )
        config = _security(SECRET_KEY=_SECRET)
        assert {k.get_secret_value(): v for k, v in config.api_keys_scoped.items()} == {
            "k" * 40: {"chat:read", "chat:write"}
        }
        assert list(config.data_encryption_keys) == ["v1"]

    def test_storage_reads_db_password_from_a_file(self, tmp_path, monkeypatch):
        monkeypatch.delenv("DB_PASSWORD", raising=False)
        monkeypatch.setenv(
            "DB_PASSWORD_FILE", str(_write(tmp_path / "p", "pw-from-file\n"))
        )
        assert (
            StorageConfig(_env_file=None).db_password.get_secret_value()
            == "pw-from-file"
        )

    def test_every_derived_variable_is_documented(self):
        page = (_REPO / "mkdocs-site/docs/advanced/security.md").read_text()
        missing = [
            name
            for name in file_secret_variables(SecurityConfig)
            + file_secret_variables(StorageConfig)
            if name not in page
        ]
        assert missing == []

    def test_two_configs_can_be_overridden_together(self):
        # The mixin is not a settings base, so it is not an override key.
        with override_config(
            _security(SECRET_KEY=_SECRET), StorageConfig(_env_file=None)
        ):
            pass


class TestReadSecretFile:
    def test_one_trailing_newline_is_removed_and_no_more(self, tmp_path):
        assert read_secret_file("X", str(_write(tmp_path / "a", "v\n"))) == "v"
        assert read_secret_file("X", str(_write(tmp_path / "b", "v\r\n"))) == "v"
        assert read_secret_file("X", str(_write(tmp_path / "c", "v\n\n"))) == "v\n"
        assert read_secret_file("X", str(_write(tmp_path / "d", " v "))) == " v "

    def test_a_multiline_value_survives(self, tmp_path):
        pem = "-----BEGIN KEY-----\nabc\n-----END KEY-----\n"
        assert read_secret_file("X", str(_write(tmp_path / "p", pem))) == pem[:-1]

    def test_symlinks_are_followed_like_a_kubernetes_mount(self, tmp_path):
        real = _write(tmp_path / "real", "v")
        hop = tmp_path / "hop"
        hop.symlink_to(real)
        link = tmp_path / "link"
        link.symlink_to(hop)
        assert read_secret_file("X", str(link)) == "v"

    def test_the_limit_is_inclusive(self, tmp_path):
        ok = _write(tmp_path / "ok", "a" * MAX_SECRET_FILE_BYTES)
        assert len(read_secret_file("X", str(ok))) == MAX_SECRET_FILE_BYTES

    @pytest.mark.parametrize(
        ("make", "reason"),
        [
            (lambda d: d / "missing", "cannot be opened"),
            (lambda d: d, "not a regular file"),
            (lambda d: _write(d / "w", "v", 0o666), "world-writable"),
            (
                lambda d: _write(d / "big", "a" * (MAX_SECRET_FILE_BYTES + 1)),
                "larger than",
            ),
            (lambda d: _write(d / "empty", ""), "empty"),
            (lambda d: _write(d / "nl", "\n"), "empty"),
            (lambda d: _write(d / "bin", b"\xff\xfe\x00"), "not valid UTF-8"),
        ],
    )
    def test_a_bad_file_is_refused_with_the_setting_and_path(
        self, tmp_path, make, reason
    ):
        target = make(tmp_path)
        with pytest.raises(SecretFileError, match=reason) as excinfo:
            read_secret_file("DB_PASSWORD", str(target))
        assert "DB_PASSWORD_FILE" in str(excinfo.value)
        assert str(target) in str(excinfo.value)

    def test_a_dangling_symlink_is_refused(self, tmp_path):
        link = tmp_path / "dangling"
        link.symlink_to(tmp_path / "nowhere")
        with pytest.raises(SecretFileError, match="cannot be opened"):
            read_secret_file("X", str(link))

    def test_the_content_never_appears_in_an_error(self, tmp_path):
        leaky = _write(tmp_path / "leaky", "TOP-SECRET-MARKER", 0o666)
        with pytest.raises(SecretFileError) as excinfo:
            read_secret_file("X", str(leaky))
        assert "TOP-SECRET-MARKER" not in str(excinfo.value)
        assert stat.S_IMODE(os.stat(leaky).st_mode) == 0o666  # untouched

    def test_an_unusable_file_stops_the_config_instead_of_falling_back(
        self, tmp_path, monkeypatch
    ):
        # The variable is unset and the file is bad: no silent fallback.
        monkeypatch.delenv("SECRET_KEY", raising=False)
        monkeypatch.setenv("SECRET_KEY_FILE", str(tmp_path / "missing"))
        with pytest.raises(SecretFileError, match="SECRET_KEY_FILE"):
            _security()


class TestAMisplacedSecretIsNotEchoed:
    """An operator who puts the secret itself in ``<NAME>_FILE`` must not see it
    (and ship it to the log aggregator) in the refusal."""

    def test_a_value_that_is_not_a_path_is_not_shown(self):
        with pytest.raises(SecretFileError) as excinfo:
            read_secret_file("ADMIN_PASS", "hunter2-actual-password")

        assert "hunter2-actual-password" not in str(excinfo.value)
        assert "ADMIN_PASS_FILE" in str(excinfo.value)

    def test_an_absolute_path_is_still_shown_to_help_the_operator(self, tmp_path):
        missing = tmp_path / "absent"

        with pytest.raises(SecretFileError) as excinfo:
            read_secret_file("ADMIN_PASS", str(missing))

        assert str(missing) in str(excinfo.value)

    def test_an_absolute_looking_secret_with_spaces_or_equals_is_not_shown(self):
        for value in ("/looks like a path but has spaces", "/abc=def"):
            with pytest.raises(SecretFileError) as excinfo:
                read_secret_file("ADMIN_PASS", value)
            assert value not in str(excinfo.value)
