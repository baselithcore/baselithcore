"""A prompt rejected for its length is told apart from every other bad request."""

from __future__ import annotations

import pytest

from baselith.core.services.llm.errors import (
    LLMClientError,
    LLMContextOverflowError,
    is_context_overflow,
    is_retryable,
    map_provider_exception,
)
from baselith.core.services.llm.providers._openai_responses_result import (
    failure_for_code,
)
from baselith.core.services.llm.providers.gemini_provider import map_gemini_exception

pytestmark = pytest.mark.unit

TOO_LONG = [
    "This model's maximum context length is 8192 tokens. However, your messages "
    "resulted in 9001 tokens.",
    "Error code: 400 - {'error': {'code': 'context_length_exceeded'}}",
    "Your input exceeds the context window of this model.",
    "prompt is too long: 210044 tokens > 200000 maximum",
    "input length and `max_tokens` exceed context limit: 199000 + 8000 > 200000",
    "Input is too long for requested model.",
    "The input token count (1050000) exceeds the maximum number of tokens "
    "allowed (1048576).",
    "the request exceeds the available context size, try increasing it",
    "The decoder prompt (length 5000) is longer than the maximum model length of 4096.",
    "This is longer than the model's maximum context length.",
    "The prompt is longer than the model's context length.",
    "Input tokens exceed the configured limit of 272000 tokens.",
    "Too many input tokens",
    "The maximum input length is 131072 tokens.",
    "`inputs` tokens + `max_new_tokens` must be <= 4096. Given: 5000",
]
OTHER = [
    "max_tokens is too large: 9000. This model supports at most 4096 completion tokens",
    "messages.0.content.0.image.source: image exceeds 5 MB maximum",
    "Invalid 'input[0]': string too long. Expected a string with maximum length 1048576",
    "messages: tool_use ids were found without tool_result blocks",
    "invalid x-api-key",
]


class APIStatusError(Exception):
    """The shape both SDKs give an HTTP failure."""

    def __init__(self, text: str, status_code: int = 400) -> None:
        super().__init__(text)
        self.status_code = status_code


@pytest.mark.parametrize("text", TOO_LONG)
def test_every_provider_wording_is_recognised(text: str) -> None:
    error = map_provider_exception(APIStatusError(text), provider="X")
    assert isinstance(error, LLMContextOverflowError)
    assert error.status_code == 400


@pytest.mark.parametrize("text", OTHER)
def test_another_bad_request_stays_a_client_error(text: str) -> None:
    error = map_provider_exception(APIStatusError(text), provider="X")
    assert type(error) is LLMClientError


def test_the_wording_counts_only_on_a_rejected_request() -> None:
    assert not is_context_overflow(401, TOO_LONG[0])
    assert not is_context_overflow(500, TOO_LONG[0])
    assert is_context_overflow(413, "request_too_large")


def test_it_is_neither_retried_nor_held_against_the_provider() -> None:
    error = map_provider_exception(APIStatusError(TOO_LONG[0]), provider="X")
    assert isinstance(error, LLMClientError)
    assert not is_retryable(error)
    assert error.breaker_neutral


def test_a_redacted_mapping_still_knows_why() -> None:
    error = map_provider_exception(
        APIStatusError(TOO_LONG[0]), provider="X", redact=True
    )
    assert isinstance(error, LLMContextOverflowError)
    assert "8192" not in str(error)


def test_gemini_reports_its_status_elsewhere() -> None:
    class APIError(Exception):
        code = 400

    assert isinstance(
        map_gemini_exception(APIError(TOO_LONG[6])), LLMContextOverflowError
    )
    assert type(map_gemini_exception(APIError("bad schema"))) is LLMClientError


def test_a_failed_response_carries_only_a_code() -> None:
    assert isinstance(
        failure_for_code("context_length_exceeded"), LLMContextOverflowError
    )
    assert type(failure_for_code("invalid_image", "bad")) is LLMClientError
