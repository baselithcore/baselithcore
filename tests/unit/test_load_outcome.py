"""The load profile must not count a failed chat turn as an answer."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import ModuleType

import pytest

from baselith.core.orchestration.mixins._failure_paths import BUDGET_RESPONSE
from baselith.core.orchestration.mixins._streaming import STREAM_ERROR_MESSAGE
from baselith.core.reasoning.react import LLM_ERROR_ANSWER

_PATH = Path(__file__).resolve().parents[1] / "load" / "outcome.py"


@pytest.fixture(scope="module")
def outcome() -> ModuleType:
    spec = importlib.util.spec_from_file_location("load_outcome", _PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _body(**fields: object) -> str:
    return json.dumps({"answer": "BaselithCore is an engine.", **fields})


class TestChat:
    def test_an_answer_is_not_a_failure(self, outcome):
        assert outcome.chat_failure(_body(error=False)) is None

    def test_an_answer_may_talk_about_errors(self, outcome):
        body = _body(answer="Look in the log: An error occurred is the usual text.")
        assert outcome.chat_failure(body) is None

    def test_a_failed_run_names_its_code(self, outcome):
        body = _body(error=True, error_code="provider_unavailable")
        assert "provider_unavailable" in outcome.chat_failure(body)

    @pytest.mark.parametrize(
        "answer",
        [
            LLM_ERROR_ANSWER,
            BUDGET_RESPONSE,
            STREAM_ERROR_MESSAGE,
            "Error processing request: connection refused",
        ],
    )
    def test_a_failure_notice_without_the_field_is_a_failure(self, outcome, answer):
        assert outcome.chat_failure(_body(answer=answer))

    @pytest.mark.parametrize("body", ["", "<html>", "[]", '{"answer": " "}'])
    def test_what_is_no_chat_response_is_a_failure(self, outcome, body):
        assert outcome.chat_failure(body)


class TestStream:
    @pytest.mark.parametrize(
        "line",
        ["event: error", f"data: {STREAM_ERROR_MESSAGE}", f"data: {BUDGET_RESPONSE}"],
    )
    def test_a_failed_run_is_recognised(self, outcome, line):
        assert outcome.frame_failure(line)

    @pytest.mark.parametrize(
        "line",
        ["", ": keepalive", "event: done", "data: [DONE]", "data: Hello", "id: 3"],
    )
    def test_ordinary_frames_are_not_failures(self, outcome, line):
        assert outcome.frame_failure(line) is None
