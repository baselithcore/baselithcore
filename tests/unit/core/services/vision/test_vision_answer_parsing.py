"""Vision answers are read by block type and checked against the stop reason.

A Messages API response can open with ``thinking`` blocks, so ``content[0]``
may not be text. A refusal or a cut-off answer must not come back as a
complete one. And the Gemini key must never be in the URL.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from baselith.core.services.llm.errors import LLMRefusalError
from baselith.core.services.llm.exceptions import LLMProviderError
from baselith.core.services.vision import backends, media_backends
from baselith.core.services.vision.backends import (
    VisionTruncatedError,
    anthropic_answer,
    gemini_answer,
    openai_answer,
)
from baselith.core.services.vision.models import VisionProvider, VisionRequest


def _completion(content="ok", finish="stop", refusal=None):
    message = SimpleNamespace(content=content, refusal=refusal)
    return SimpleNamespace(
        choices=[SimpleNamespace(message=message, finish_reason=finish)]
    )


class TestAnthropic:
    def test_text_is_read_past_leading_thinking_blocks(self) -> None:
        data = {
            "stop_reason": "end_turn",
            "content": [
                {"type": "thinking", "thinking": "", "signature": "s"},
                {"type": "text", "text": "A "},
                {"type": "text", "text": "cat"},
            ],
        }

        assert anthropic_answer(data, model="m") == "A cat"

    def test_a_complete_answer_without_text_is_not_returned_empty(self) -> None:
        data = {"stop_reason": "end_turn", "content": [{"type": "thinking"}]}

        with pytest.raises(ValueError, match="stop_reason=end_turn"):
            anthropic_answer(data, model="m")

    def test_refusal_raises(self) -> None:
        data = {
            "stop_reason": "refusal",
            "stop_details": {"category": "cyber", "explanation": "no"},
            "content": [],
        }

        with pytest.raises(LLMRefusalError) as info:
            anthropic_answer(data, model="m")
        assert info.value.category == "cyber"

    @pytest.mark.parametrize("stop", ["max_tokens", "model_context_window_exceeded"])
    def test_truncation_raises_with_the_partial_text(self, stop: str) -> None:
        data = {
            "stop_reason": stop,
            "content": [
                {"type": "thinking", "thinking": ""},
                {"type": "text", "text": "half"},
            ],
        }

        with pytest.raises(VisionTruncatedError) as info:
            anthropic_answer(data, model="m")
        assert info.value.partial_content == "half"
        assert info.value.stop_reason == stop
        assert info.value.breaker_neutral

    def test_thinking_only_answer_cut_by_the_cap_is_not_returned_empty(self) -> None:
        data = {"stop_reason": "max_tokens", "content": [{"type": "thinking"}]}

        with pytest.raises(VisionTruncatedError):
            anthropic_answer(data, model="m")


class TestOpenAI:
    def test_content_is_returned(self) -> None:
        assert openai_answer(_completion("A dog"), model="m") == "A dog"

    def test_refusal_field_raises(self) -> None:
        with pytest.raises(LLMRefusalError):
            openai_answer(_completion(None, refusal="I can't help"), model="m")

    def test_content_filter_raises_a_refusal(self) -> None:
        with pytest.raises(LLMRefusalError):
            openai_answer(_completion("", finish="content_filter"), model="m")

    def test_length_raises_truncation(self) -> None:
        with pytest.raises(VisionTruncatedError):
            openai_answer(_completion("half", finish="length"), model="m")

    def test_no_choices_raises(self) -> None:
        with pytest.raises(LLMProviderError):
            openai_answer(SimpleNamespace(choices=[]), model="m")


class TestGemini:
    def test_every_text_part_is_joined_and_thoughts_skipped(self) -> None:
        data = {
            "candidates": [
                {
                    "finishReason": "STOP",
                    "content": {
                        "parts": [
                            {"text": "plan", "thought": True},
                            {"text": "A "},
                            {"inline_data": {}},
                            {"text": "bird"},
                        ]
                    },
                }
            ]
        }

        assert gemini_answer(data, model="m") == "A bird"

    def test_safety_finish_raises_a_refusal(self) -> None:
        data = {"candidates": [{"finishReason": "SAFETY"}]}

        with pytest.raises(LLMRefusalError):
            gemini_answer(data, model="m")

    def test_blocked_prompt_raises_a_refusal(self) -> None:
        data = {"promptFeedback": {"blockReason": "PROHIBITED_CONTENT"}}

        with pytest.raises(LLMRefusalError):
            gemini_answer(data, model="m")

    def test_max_tokens_raises_truncation(self) -> None:
        data = {
            "candidates": [
                {"finishReason": "MAX_TOKENS", "content": {"parts": [{"text": "ha"}]}}
            ]
        }

        with pytest.raises(VisionTruncatedError) as info:
            gemini_answer(data, model="m")
        assert info.value.partial_content == "ha"

    def test_no_candidates_raises(self) -> None:
        with pytest.raises(LLMProviderError):
            gemini_answer({}, model="m")


def _service_with(payload: dict) -> MagicMock:
    client = AsyncMock()
    response = MagicMock()
    response.json.return_value = payload
    client.post.return_value = response
    service = MagicMock()
    service._google_key = "AIza-secret"
    service.models = {VisionProvider.GOOGLE: "gemini-x"}
    service._get_http_client.return_value = client
    return service


_GEMINI_OK = {
    "candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": "ok"}]}}]
}


class TestGeminiKeyStaysOutOfTheUrl:
    async def test_image_backend_sends_the_key_as_a_header(self) -> None:
        service = _service_with(_GEMINI_OK)
        request = VisionRequest(prompt="p", provider=VisionProvider.GOOGLE)

        result = await backends.analyze_google(service, request, "p")

        call = service._get_http_client.return_value.post.await_args
        assert result.content == "ok"
        assert "params" not in call.kwargs
        assert "AIza-secret" not in call.args[0]
        assert call.kwargs["headers"]["x-goog-api-key"] == "AIza-secret"

    async def test_media_backend_sends_the_key_as_a_header(self) -> None:
        service = _service_with(_GEMINI_OK)

        result = await media_backends._google_generate(service, [{"text": "p"}])

        call = service._get_http_client.return_value.post.await_args
        assert result.content == "ok"
        assert "params" not in call.kwargs
        assert "AIza-secret" not in call.args[0]
        assert call.kwargs["headers"]["x-goog-api-key"] == "AIza-secret"
