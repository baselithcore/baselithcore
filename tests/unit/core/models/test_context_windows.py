"""Published context windows; unknown is an answer."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from baselith.core.models.context_windows import CONTEXT_WINDOWS, known_context_window
from baselith.core.models.pricing import is_priced
from baselith.core.orchestration.limits import (
    DEFAULT_CONTEXT_WINDOW_TOKENS,
    LoopBudget,
    LoopLimits,
)

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("model", "window"),
    [
        ("claude-opus-5-6", 1_000_000),
        ("claude-haiku-4-5", 200_000),
        ("claude-haiku-4-5-20251001", 200_000),
        ("us.anthropic.claude-opus-5-v1:0", 1_000_000),
        ("gpt-4o-mini", 128_000),
        ("gpt-5.4-mini", 400_000),
        ("models/gemini-3.8-flash", 1_048_576),
    ],
)
def test_a_published_window_is_found_by_any_spelling(model: str, window: int) -> None:
    assert known_context_window(model) == window


@pytest.mark.parametrize(
    "model", ["", "llama3.2", "ollama/llama3.2", "claude-sonnet-5-9", "gpt-4o-next"]
)
def test_a_model_not_in_the_table_is_unknown(model: str) -> None:
    assert known_context_window(model) is None


def test_a_listed_model_that_is_priced_as_text_is_not_a_typo() -> None:
    unpriced = {model for model in CONTEXT_WINDOWS if not is_priced(model)}
    assert unpriced == {
        "claude-opus-4-5",
        "claude-sonnet-4-5",
        "gpt-4o-audio-preview",
    }


class TestTokenPressure:
    """With no token cap the pressure is measured on the model's window."""

    def _pressure(
        self, monkeypatch: pytest.MonkeyPatch, model: str, **setting: int
    ) -> float:
        from baselith.core.config.orchestration import OrchestrationConfig

        for name, value in setting.items():
            monkeypatch.setenv(f"ORCHESTRATOR_{name.upper()}", str(value))
        config = OrchestrationConfig(_env_file=None)  # type: ignore[call-arg]
        monkeypatch.setattr(
            "baselith.core.orchestration.limits._orchestration_settings",
            lambda: config,
        )
        monkeypatch.setattr(
            "baselith.core.config.services.get_llm_config",
            lambda: SimpleNamespace(model=model),
        )
        budget = LoopBudget(limits=LoopLimits(max_tokens=None))
        budget.record_context_tokens(100_000)
        return budget.token_pressure()

    def test_the_known_window_is_used(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert self._pressure(monkeypatch, "claude-opus-5-6") == pytest.approx(0.1)
        assert self._pressure(monkeypatch, "gpt-4o") == pytest.approx(0.78125)

    def test_an_unknown_model_keeps_the_assumed_window(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert self._pressure(monkeypatch, "llama3.2") == pytest.approx(
            100_000 / DEFAULT_CONTEXT_WINDOW_TOKENS
        )

    def test_what_the_operator_set_wins(self, monkeypatch: pytest.MonkeyPatch) -> None:
        pressure = self._pressure(
            monkeypatch, "claude-opus-5-6", context_window_tokens=400_000
        )
        assert pressure == pytest.approx(0.25)

    def test_zero_still_turns_it_off(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert self._pressure(monkeypatch, "gpt-4o", context_window_tokens=0) == 0
