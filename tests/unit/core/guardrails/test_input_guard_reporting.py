"""What the input guard tells people and models, beyond its verdict.

A block nobody can trace back to a rule is a block nobody can tune, and a
classifier prompt whose labels, example answer and parser disagree fails open
on every call without an error. Neither shows up in the verdict of a single
input, so both are pinned here. The wording of the prompt is deliberately not:
only its structure has a reader in this code base.
"""

from __future__ import annotations

import json
import re
from unittest.mock import MagicMock

import pytest

from baselith.core.guardrails import input_guard
from baselith.core.guardrails.config import GuardrailsConfig
from baselith.core.guardrails.input_guard import InputGuard


class _LLM:
    def __init__(self, payload: str | Exception) -> None:
        self.payload = payload
        self.prompt = ""

    async def generate_response(self, prompt: str, **_kwargs: object) -> str:
        self.prompt = prompt
        if isinstance(self.payload, Exception):
            raise self.payload
        return self.payload


@pytest.fixture
def log(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """The module's logger: how a line is rendered depends on who configured it."""
    logger = MagicMock()
    monkeypatch.setattr(input_guard, "logger", logger)
    return logger


def _message(log: MagicMock) -> str:
    log.warning.assert_called_once()
    return str(log.warning.call_args.args[0])


class TestABlockIsTraceable:
    def test_the_log_names_the_rule_and_the_view_but_not_the_input(
        self, log: MagicMock
    ) -> None:
        guard = InputGuard(GuardrailsConfig(custom_block_patterns=[r"project\s+x"]))

        result = guard.validate("my diary entry about project x")

        assert repr(result.detected_patterns) in _message(log)
        assert log.warning.call_args.kwargs["extra"] == {
            "matched_variants": {"custom:project\\s+x": "original"}
        }
        assert "diary" not in str(log.warning.call_args)

    def test_an_input_over_the_limit_logs_both_lengths(self, log: MagicMock) -> None:
        InputGuard(GuardrailsConfig(max_input_length=20)).validate("a" * 33)

        message = _message(log)
        assert "33" in message and "20" in message


class TestAFailOpenIsVisible:
    """Every path that lets the input through unclassified says why."""

    @pytest.mark.parametrize(
        ("payload", "reason"),
        [
            (ConnectionError("provider down"), "provider down"),
            (json.dumps({"intent": "made_up"}), "made_up"),
            (json.dumps({"intent": "out_of_scope"}), "without allowed_topics"),
            (json.dumps({"intent": "out_of_scope"}), "in_scope"),
        ],
    )
    async def test_the_reason_is_logged(
        self,
        monkeypatch: pytest.MonkeyPatch,
        log: MagicMock,
        payload: str | Exception,
        reason: str,
    ) -> None:
        llm = _LLM(payload)
        monkeypatch.setattr("baselith.core.services.llm.get_llm_service", lambda: llm)

        verdict = await InputGuard().classify("hello")

        assert (verdict.intent, verdict.confidence) == ("in_scope", 0.0)
        assert reason in _message(log)

    @pytest.mark.parametrize("intent", [["jailbreak"], {"a": 1}, None, 3])
    async def test_an_intent_that_is_not_text_fails_open_too(
        self, monkeypatch: pytest.MonkeyPatch, intent: object
    ) -> None:
        # A list cannot be looked up in a set: this used to raise instead.
        llm = _LLM(json.dumps({"intent": intent, "confidence": 1.0}))
        monkeypatch.setattr("baselith.core.services.llm.get_llm_service", lambda: llm)

        verdict = await InputGuard().classify("hello")

        assert (verdict.intent, verdict.confidence) == ("in_scope", 0.0)


class TestTheClassifierPromptAgreesWithItsParser:
    @pytest.mark.parametrize(
        ("topics", "intents"),
        [
            (None, ["in_scope", "jailbreak", "harmful"]),
            (
                "Kubernetes operations.",
                ["in_scope", "out_of_scope", "jailbreak", "harmful"],
            ),
        ],
    )
    async def test_labels_example_and_input_are_separable(
        self, monkeypatch: pytest.MonkeyPatch, topics: str | None, intents: list[str]
    ) -> None:
        llm = _LLM(json.dumps({"intent": "in_scope", "confidence": 1.0}))
        monkeypatch.setattr("baselith.core.services.llm.get_llm_service", lambda: llm)

        await InputGuard(GuardrailsConfig(allowed_topics=topics)).classify("hello")

        instructions, _, user_input = llm.prompt.partition("\n\nUser input:\n")
        assert user_input == "hello"

        # One line per label, each a complete sentence, in one block.
        *_, block, answer = instructions.split("\n\n")
        listed = [
            m.group(1)
            for line in block.splitlines()
            if (m := re.fullmatch(r'- "(\w+)": \w.*\.', line))
        ]
        assert listed == intents

        # The example answer is JSON with the keys the parser reads, the
        # reasoning before the verdict, and offers exactly the listed labels.
        example = json.loads(answer.splitlines()[-1].replace("<float 0.0-1.0>", "0.5"))
        assert list(example) == ["reason", "intent", "confidence"]
        assert example["intent"].strip("<>").split("|") == intents
