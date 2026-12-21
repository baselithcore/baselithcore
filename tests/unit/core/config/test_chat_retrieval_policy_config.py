"""``CHAT_MIN_RELEVANCE_SCORE`` and ``CHAT_QUERY_CONDENSATION``: off by default, validated."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from baselith.core.config.chat import ChatConfig

_NAMES = (
    "CHAT_MIN_RELEVANCE_SCORE",
    "CHAT_QUERY_CONDENSATION",
    "CHAT_QUERY_CONDENSATION_MAX_WORDS",
    "CHAT_QUERY_CONDENSATION_MODEL",
    "CHAT_QUERY_CONDENSATION_TIMEOUT_SECONDS",
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _NAMES:
        monkeypatch.delenv(name, raising=False)


def test_both_are_off_by_default() -> None:
    config = ChatConfig()

    assert config.min_relevance_score == 0.0
    assert config.query_condensation == "off"
    assert config.query_condensation_max_words == 12
    assert config.query_condensation_model == ""
    assert config.query_condensation_timeout_seconds == 5.0


def test_the_environment_binds_them(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CHAT_MIN_RELEVANCE_SCORE", "0.35")
    monkeypatch.setenv("CHAT_QUERY_CONDENSATION", "concat")
    monkeypatch.setenv("CHAT_QUERY_CONDENSATION_MAX_WORDS", "6")

    config = ChatConfig()

    assert config.min_relevance_score == 0.35
    assert config.query_condensation == "concat"
    assert config.query_condensation_max_words == 6


@pytest.mark.parametrize("value", ["-0.1", "1.5"])
def test_the_floor_is_a_unit_interval_value(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("CHAT_MIN_RELEVANCE_SCORE", value)

    with pytest.raises(ValidationError):
        ChatConfig()


def test_the_llm_mode_and_its_settings_bind(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CHAT_QUERY_CONDENSATION", "llm")
    monkeypatch.setenv("CHAT_QUERY_CONDENSATION_MODEL", "small-model")
    monkeypatch.setenv("CHAT_QUERY_CONDENSATION_TIMEOUT_SECONDS", "2.5")

    config = ChatConfig()

    assert config.query_condensation == "llm"
    assert config.query_condensation_model == "small-model"
    assert config.query_condensation_timeout_seconds == 2.5


@pytest.mark.parametrize("value", ["0", "-1", "61"])
def test_the_rewrite_timeout_is_bounded(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    # A rewrite sits on the critical path of every follow-up: no zero (it would
    # fail every call) and no minute-long wait.
    monkeypatch.setenv("CHAT_QUERY_CONDENSATION_TIMEOUT_SECONDS", value)

    with pytest.raises(ValidationError):
        ChatConfig()


@pytest.mark.parametrize("mode", ["rewrite", "summary", ""])
def test_a_mode_that_is_not_implemented_fails_at_startup(
    monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    # Silently accepting an unknown mode would run as "off" while the operator
    # believes follow-ups are being rewritten.
    monkeypatch.setenv("CHAT_QUERY_CONDENSATION", mode)

    with pytest.raises(ValidationError):
        ChatConfig()


def test_the_word_limit_is_at_least_one(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CHAT_QUERY_CONDENSATION_MAX_WORDS", "0")

    with pytest.raises(ValidationError):
        ChatConfig()
