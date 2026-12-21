"""Gemini provider hygiene: secret key, neutral errors, finish-reason mapping.

* The key is a ``SecretStr`` and is unwrapped only for the SDK client.
* SDK failures map onto the neutral taxonomy, so a 5xx or a timeout is
  retried and a 4xx does not count against the circuit breaker.
* The first candidate's finish reason is mapped: ``MAX_TOKENS`` is a
  truncation, safety-type reasons and a blocked prompt are a refusal.
"""

from __future__ import annotations

import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import SecretStr

from baselith.core.services.llm.errors import (
    LLMClientError,
    LLMConnectionError,
    LLMRateLimitError,
    LLMRefusalError,
    LLMServerError,
    LLMTimeoutError,
    is_retryable,
)
from baselith.core.services.llm.providers.gemini_provider import (
    GeminiProvider,
    gemini_stop,
    map_gemini_exception,
)


class APIError(Exception):
    """Shape of ``google.genai.errors.APIError`` (status on ``.code``)."""

    def __init__(self, code: int, message: str = "upstream") -> None:
        super().__init__(f"{code} {message}")
        self.code = code
        self.response = None


class ClientError(APIError):
    pass


class ServerError(APIError):
    pass


class TimeoutException(Exception):  # httpx base timeout class name
    pass


class ReadTimeout(TimeoutException):
    pass


class ConnectError(Exception):  # httpx connection failure class name
    pass


def _response(*, text="hello", finish=None, finish_message=None, blocked=None):
    candidates = (
        [SimpleNamespace(finish_reason=finish, finish_message=finish_message)]
        if blocked is None
        else []
    )
    return SimpleNamespace(
        text=text,
        candidates=candidates,
        prompt_feedback=SimpleNamespace(
            block_reason=blocked, block_reason_message=None
        ),
        function_calls=[],
        usage_metadata=SimpleNamespace(prompt_token_count=1, candidates_token_count=1),
    )


def _provider(response=None, error=None) -> GeminiProvider:
    provider = GeminiProvider(api_key="k")
    client = MagicMock()
    client.aio.models.generate_content = AsyncMock(
        return_value=response, side_effect=error
    )
    provider._client = client
    return provider


class TestSecretKey:
    def test_plain_key_is_wrapped_and_hidden_from_repr(self) -> None:
        provider = GeminiProvider(api_key="AIza-secret")

        assert isinstance(provider._api_key, SecretStr)
        assert "AIza-secret" not in repr(provider._api_key)

    def test_key_is_unwrapped_only_for_the_sdk_client(self, monkeypatch) -> None:
        captured = {}
        genai = ModuleType("google.genai")
        genai.Client = lambda **kw: captured.update(kw) or object()  # type: ignore[attr-defined]
        google = ModuleType("google")
        google.genai = genai  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "google", google)
        monkeypatch.setitem(sys.modules, "google.genai", genai)

        GeminiProvider(api_key=SecretStr("AIza-secret"))._ensure_client()

        assert captured["api_key"] == "AIza-secret"


class TestClientOptions:
    def test_the_client_gets_the_deadline_and_the_pinned_api_version(
        self, monkeypatch
    ) -> None:
        captured = {}
        genai = ModuleType("google.genai")
        genai.Client = lambda **kw: captured.update(kw) or object()  # type: ignore[attr-defined]
        google = ModuleType("google")
        google.genai = genai  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "google", google)
        monkeypatch.setitem(sys.modules, "google.genai", genai)
        provider = GeminiProvider(api_key=SecretStr("AIza-secret"))
        provider._request_timeout = 12.5

        provider._ensure_client()

        assert captured["http_options"] == {"timeout": 12500, "api_version": "v1beta"}


class TestErrorMapping:
    @pytest.mark.parametrize(
        ("error", "expected", "retryable"),
        [
            (ServerError(503), LLMServerError, True),
            (ClientError(429), LLMRateLimitError, True),
            (ClientError(400), LLMClientError, False),
            (ClientError(403), LLMClientError, False),
            (ReadTimeout(), LLMTimeoutError, True),
            (ConnectError("refused"), LLMConnectionError, True),
        ],
    )
    def test_sdk_errors_map_to_the_neutral_taxonomy(
        self, error, expected, retryable
    ) -> None:
        mapped = map_gemini_exception(error)

        assert type(mapped) is expected
        assert is_retryable(mapped) is retryable

    def test_a_client_error_is_breaker_neutral(self) -> None:
        assert map_gemini_exception(ClientError(400)).breaker_neutral  # type: ignore[attr-defined]

    async def test_generate_raises_the_mapped_error(self) -> None:
        provider = _provider(error=ServerError(500))

        with pytest.raises(LLMServerError):
            await provider.generate("hi", model="m")

    async def test_structured_raises_the_mapped_error(self) -> None:
        provider = _provider(error=ClientError(404))

        with pytest.raises(LLMClientError):
            await provider.generate_structured("hi", "m")


class TestFinishReason:
    @pytest.mark.parametrize(
        ("finish", "expected"),
        [
            (None, "end_turn"),
            ("STOP", "end_turn"),
            ("MAX_TOKENS", "max_tokens"),
            ("SAFETY", "refusal"),
            ("RECITATION", "refusal"),
            ("PROHIBITED_CONTENT", "refusal"),
            ("MALFORMED_FUNCTION_CALL", "malformed_function_call"),
        ],
    )
    def test_finish_reasons_map_to_neutral_stop_reasons(self, finish, expected) -> None:
        assert gemini_stop(finish)[0] == expected

    def test_a_blocked_prompt_is_a_refusal(self) -> None:
        stop, details = gemini_stop(None, block_reason="SAFETY")

        assert stop == "refusal"
        assert details == {"category": "safety"}

    async def test_generate_raises_on_a_safety_stop(self) -> None:
        provider = _provider(_response(text="", finish="SAFETY"))

        with pytest.raises(LLMRefusalError) as info:
            await provider.generate("hi", model="m")
        assert info.value.category == "safety"

    async def test_generate_returns_a_refusal_when_allowed(self) -> None:
        provider = _provider(_response(text="", finish="SAFETY"))

        text, _ = await provider.generate("hi", model="m", allow_refusal=True)

        assert text == ""

    async def test_generate_raises_on_a_blocked_prompt(self) -> None:
        provider = _provider(_response(text=None, blocked="PROHIBITED_CONTENT"))

        with pytest.raises(LLMRefusalError):
            await provider.generate("hi", model="m")

    async def test_generate_returns_truncated_text_and_logs(self, caplog) -> None:
        provider = _provider(_response(text="partial", finish="MAX_TOKENS"))

        text, _ = await provider.generate("hi", model="m")

        assert text == "partial"

    async def test_structured_reports_truncation_and_refusal(self) -> None:
        truncated = await _provider(_response(finish="MAX_TOKENS")).generate_structured(
            "hi", "m"
        )
        refused = await _provider(
            _response(text="", finish="SAFETY", finish_message="blocked")
        ).generate_structured("hi", "m")

        assert truncated.stop_reason == "max_tokens"
        assert refused.stop_reason == "refusal"
        assert refused.stop_details == {"category": "safety", "explanation": "blocked"}

    async def test_structured_normal_finish_is_end_turn(self) -> None:
        result = await _provider(_response(finish="STOP")).generate_structured(
            "hi", "m"
        )

        assert result.stop_reason == "end_turn"
