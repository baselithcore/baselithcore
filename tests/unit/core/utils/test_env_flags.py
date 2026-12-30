"""The shared boolean env-flag parser."""

from __future__ import annotations

import logging
from collections.abc import Iterator

import pytest

from baselith.core.utils import env_flags
from baselith.core.utils.env_flags import env_bool

FLAG = "BASELITH_TEST_ENV_BOOL_FLAG"


@pytest.fixture(autouse=True)
def _fresh_warnings() -> Iterator[None]:
    env_flags._warned.clear()
    yield
    env_flags._warned.clear()


@pytest.mark.parametrize(
    "raw", ["1", "true", "TRUE", "True", "yes", "YES", "on", "On", " on ", "\ttrue\n"]
)
@pytest.mark.parametrize("default", [True, False])
def test_truthy_spellings(
    monkeypatch: pytest.MonkeyPatch, raw: str, default: bool
) -> None:
    monkeypatch.setenv(FLAG, raw)
    assert env_bool(FLAG, default) is True


@pytest.mark.parametrize(
    "raw", ["0", "false", "FALSE", "no", "No", "off", "OFF", " off ", "\nfalse "]
)
@pytest.mark.parametrize("default", [True, False])
def test_falsy_spellings(
    monkeypatch: pytest.MonkeyPatch, raw: str, default: bool
) -> None:
    monkeypatch.setenv(FLAG, raw)
    assert env_bool(FLAG, default) is False


@pytest.mark.parametrize("default", [True, False])
def test_unset_and_empty_mean_the_default_without_a_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, default: bool
) -> None:
    monkeypatch.delenv(FLAG, raising=False)
    caplog.set_level(logging.WARNING, logger=env_flags.__name__)
    assert env_bool(FLAG, default) is default
    for raw in ("", "   "):
        monkeypatch.setenv(FLAG, raw)
        assert env_bool(FLAG, default) is default
    assert not caplog.records


@pytest.mark.parametrize("default", [True, False])
def test_unknown_value_means_the_default_and_warns_once(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, default: bool
) -> None:
    monkeypatch.setenv(FLAG, "enabled")
    caplog.set_level(logging.WARNING, logger=env_flags.__name__)
    assert env_bool(FLAG, default) is default
    assert env_bool(FLAG, default) is default  # read on every request: no spam
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    message = warnings[0].getMessage()
    assert FLAG in message and "'enabled'" in message


def test_a_different_unknown_value_warns_again(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger=env_flags.__name__)
    for raw in ("enabled", "disabled"):
        monkeypatch.setenv(FLAG, raw)
        env_bool(FLAG, False)
    assert len(caplog.records) == 2


def test_a_long_value_is_truncated_in_the_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv(FLAG, "x" * 500)
    caplog.set_level(logging.WARNING, logger=env_flags.__name__)
    env_bool(FLAG, False)
    (record,) = caplog.records
    assert "x" * 41 not in record.getMessage()


def test_the_value_sets_are_disjoint() -> None:
    assert not env_flags.TRUE_VALUES & env_flags.FALSE_VALUES
