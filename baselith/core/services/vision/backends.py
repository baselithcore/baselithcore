"""
Vision provider backends.

HTTP/SDK calls for each vision provider (OpenAI, Anthropic, Google, Ollama),
extracted from ``baselith/core/services/vision/service.py`` to keep modules under the
500-line cap. Each function receives the owning :class:`VisionService` for
access to resolved keys, model identifiers, and the shared HTTP client.

Answers are read by block type and checked against the provider's stop
reason before they are returned: a refusal raises
:class:`~baselith.core.services.llm.errors.LLMRefusalError`, and an answer cut
short by the output cap or the context window raises
:class:`VisionTruncatedError` (carrying the partial text) instead of being
returned as if complete. Every answer is booked before those checks
(:mod:`baselith.core.services.llm.side_calls`): a refused or cut one was paid for
too. The Gemini key travels in the ``x-goog-api-key``
header, never in the URL.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, ClassVar

from pydantic import SecretStr

from baselith.core.config import get_vision_config
from baselith.core.observability.logging import get_logger
from baselith.core.services.llm.errors import LLMRefusalError
from baselith.core.services.llm.exceptions import LLMProviderError
from baselith.core.services.llm.providers._ollama_request import usage_from_ollama
from baselith.core.services.llm.providers._openai_request import (
    apply_reasoning_defaults,
    refusal_of,
)
from baselith.core.services.llm.side_calls import metered_call
from baselith.core.services.llm.stop_reasons import (
    STOP_MAX_TOKENS,
    STOP_REFUSAL,
    TRUNCATION_STOP_REASONS,
    raise_for_refusal,
)
from baselith.core.services.llm.usage import Usage, reported_model
from baselith.core.services.vision._anthropic import (
    answer_text,
    joined_text,
    output_limits,
)
from baselith.core.services.vision._keys import reveal_key
from baselith.core.services.vision._usage import anthropic_usage, gemini_usage
from baselith.core.services.vision.models import (
    VisionProvider,
    VisionRequest,
    VisionResponse,
)

if TYPE_CHECKING:  # pragma: no cover
    from baselith.core.services.vision.service import VisionService

logger = get_logger(__name__)

#: Stop reasons meaning the answer is incomplete. Anthropic also stops with
#: ``model_context_window_exceeded`` when the input leaves no room to finish.
_TRUNCATED = TRUNCATION_STOP_REASONS | {"model_context_window_exceeded"}

GEMINI_URL = (
    "https://generativelanguage.googleapis.com/v1/models/{model}:generateContent"
)


class VisionTruncatedError(LLMProviderError):
    """The provider cut the answer short (output cap or context window).

    Raised instead of returning a partial answer as complete. Breaker-neutral
    and not retryable: the provider answered, and the same request would be
    cut at the same place.

    Attributes:
        provider: Provider label.
        stop_reason: The provider's stop reason.
        partial_content: The text received before the cut.
    """

    breaker_neutral: ClassVar[bool] = True

    def __init__(self, provider: str, stop_reason: str, partial_content: str) -> None:
        super().__init__(
            f"{provider} vision answer was cut short (stop reason "
            f"{stop_reason!r}); raise max_tokens or shorten the input"
        )
        self.provider = provider
        self.stop_reason = stop_reason
        self.partial_content = partial_content


def anthropic_answer(data: dict[str, Any], *, model: str) -> str:
    """Text of a raw Messages API response, after the stop-reason checks.

    A response can open with ``thinking`` blocks, so the text blocks are
    joined (see :func:`~._anthropic.answer_text`), never taken from
    ``content[0]``.

    Args:
        data: The decoded JSON response.
        model: Model id, for the refusal log line.

    Returns:
        The joined text of every ``text`` block.

    Raises:
        LLMRefusalError: ``stop_reason`` is ``refusal``.
        VisionTruncatedError: ``max_tokens`` or
            ``model_context_window_exceeded``.
        ValueError: A complete response that carries no text.
    """
    stop_reason = data.get("stop_reason")
    details = data.get("stop_details")
    raise_for_refusal(
        stop_reason, details if isinstance(details, dict) else None, model=model
    )
    if stop_reason in _TRUNCATED:
        raise VisionTruncatedError("anthropic", str(stop_reason), joined_text(data))
    return answer_text(data)


def openai_answer(response: Any, *, model: str) -> str:
    """Text of a chat completion, after the refusal and truncation checks.

    Args:
        response: The SDK chat completion.
        model: Model id, for the refusal log line.

    Returns:
        The message content (empty string when there is none).

    Raises:
        LLMProviderError: The response carried no choice.
        LLMRefusalError: The message carries a refusal, or the content filter
            stopped it.
        VisionTruncatedError: ``finish_reason`` is ``length``.
    """
    choices = getattr(response, "choices", None) or []
    if not choices:
        raise LLMProviderError("OpenAI vision response carried no choices")
    choice = choices[0]
    refusal = refusal_of(choice.message)
    if refusal:
        raise_for_refusal(STOP_REFUSAL, {"explanation": refusal}, model=model)
    finish = getattr(choice, "finish_reason", None)
    if finish == "content_filter":
        raise LLMRefusalError(category="content_filter")
    text = choice.message.content or ""
    if finish in _TRUNCATED:
        raise VisionTruncatedError("openai", str(finish), text)
    return text


def gemini_answer(data: dict[str, Any], *, model: str) -> str:
    """Text of a raw ``generateContent`` response, after the stop checks.

    Every text part of the first candidate is joined (thought parts are
    skipped), instead of indexing the first part.

    Args:
        data: The decoded JSON response.
        model: Model id, for the refusal log line.

    Returns:
        The joined answer text.

    Raises:
        LLMProviderError: No candidate and no block reason came back.
        LLMRefusalError: A safety-type finish reason or a blocked prompt.
        VisionTruncatedError: ``MAX_TOKENS``.
    """
    candidates = data.get("candidates") or []
    feedback = data.get("promptFeedback") or {}
    if not candidates and not feedback.get("blockReason"):
        raise LLMProviderError("Gemini vision response carried no candidates")
    # Imported here: the provider module is not otherwise on the vision path.
    from baselith.core.services.llm.providers.gemini_provider import gemini_stop

    first = candidates[0] if candidates else {}
    stop_reason, details = gemini_stop(
        first.get("finishReason"),
        block_reason=None if candidates else feedback.get("blockReason"),
    )
    raise_for_refusal(stop_reason, details, model=model)
    parts = (first.get("content") or {}).get("parts") or []
    text = "".join(
        part.get("text", "")
        for part in parts
        if isinstance(part, dict) and not part.get("thought")
    )
    if stop_reason == STOP_MAX_TOKENS:
        raise VisionTruncatedError("google", stop_reason, text)
    return text


def gemini_headers(api_key: str | SecretStr) -> dict[str, str]:
    """Request headers for the Gemini REST API.

    The key goes in ``x-goog-api-key`` rather than a ``?key=`` query
    parameter, where URL-logging instrumentation (access logs, tracing spans,
    httpx debug logs) would record it. A wrapped key is unwrapped here, at the
    request.
    """
    return {
        "Content-Type": "application/json",
        "x-goog-api-key": reveal_key(api_key),
    }


async def analyze_openai(
    service: VisionService, request: VisionRequest, prompt: str
) -> VisionResponse:
    """Analyze using OpenAI."""
    if not service._openai_key:
        raise ValueError("OpenAI API key not configured")

    client = service._get_openai_client()
    model = service.models[VisionProvider.OPENAI]

    # Build messages with images
    content: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
    for image in request.images:
        content.append(image.to_openai_format())

    # Chat Completions takes the cap as ``max_completion_tokens`` (current
    # models answer 400 to ``max_tokens``), and reasoning models accept only
    # the default temperature: the same shaping the LLM provider applies.
    kwargs: dict[str, Any] = apply_reasoning_defaults(
        {
            "max_completion_tokens": request.max_tokens,
            "temperature": request.temperature,
        },
        model,
        None,
    )
    if request.json_mode:
        kwargs["response_format"] = {"type": "json_object"}
    async with metered_call("openai", model) as call:
        response = await client.chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": content}],
            **kwargs,
        )
        usage = Usage.from_openai(response.usage, model=reported_model(response))
        await call.book(usage)

        return VisionResponse(
            success=True,
            content=openai_answer(response, model=model),
            provider="openai",
            model=model,
            tokens_used=response.usage.total_tokens if response.usage else 0,
            response_model=usage.response_model,
            raw_response=response.model_dump(),
        )


async def analyze_anthropic(
    service: VisionService, request: VisionRequest, prompt: str
) -> VisionResponse:
    """Analyze using Anthropic."""
    if not service._anthropic_key:
        raise ValueError("Anthropic API key not configured")

    model = service.models[VisionProvider.ANTHROPIC]

    # Build content with images
    content: list[dict[str, Any]] = []
    for image in request.images:
        content.append(image.to_anthropic_format())
    content.append({"type": "text", "text": prompt})

    client = service._get_http_client()
    async with metered_call("anthropic", model) as call:
        response = await client.post(
            "https://api.anthropic.com/v1/messages",
            headers={
                "x-api-key": reveal_key(service._anthropic_key),
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            },
            json={
                "model": model,
                **output_limits(model, request.max_tokens, request.effort),
                "messages": [{"role": "user", "content": content}],
            },
            timeout=60.0,
        )
        response.raise_for_status()
        data = response.json()
        usage = anthropic_usage(data)
        await call.book(usage)

        return VisionResponse(
            success=True,
            content=anthropic_answer(data, model=model),
            provider="anthropic",
            model=model,
            tokens_used=data.get("usage", {}).get("input_tokens", 0)
            + data.get("usage", {}).get("output_tokens", 0),
            response_model=usage.response_model,
            raw_response=data,
        )


async def analyze_google(
    service: VisionService, request: VisionRequest, prompt: str
) -> VisionResponse:
    """Analyze using Google Gemini."""
    if not service._google_key:
        raise ValueError("Google API key not configured")

    model = service.models[VisionProvider.GOOGLE]

    # Build parts with images
    parts: list[dict[str, Any]] = []
    for image in request.images:
        parts.append(
            {
                "inline_data": {
                    "mime_type": image.media_type,
                    "data": image.data,
                }
            }
        )
    parts.append({"text": prompt})

    client = service._get_http_client()
    async with metered_call("gemini", model) as call:
        response = await client.post(
            GEMINI_URL.format(model=model),
            headers=gemini_headers(service._google_key),
            json={
                "contents": [{"parts": parts}],
                "generationConfig": {
                    "maxOutputTokens": request.max_tokens,
                    "temperature": request.temperature,
                },
            },
            timeout=60.0,
        )
        response.raise_for_status()
        data = response.json()
        usage = gemini_usage(data)
        await call.book(usage)

        return VisionResponse(
            success=True,
            content=gemini_answer(data, model=model),
            provider="google",
            model=model,
            tokens_used=data.get("usageMetadata", {}).get("totalTokenCount", 0),
            response_model=usage.response_model,
            raw_response=data,
        )


async def analyze_ollama(
    service: VisionService, request: VisionRequest, prompt: str
) -> VisionResponse:
    """Analyze using Ollama (local)."""
    _cfg = get_vision_config()
    model = service.models[VisionProvider.OLLAMA]
    ollama_url = _cfg.ollama_url

    # Ollama expects images as base64 array
    images = [img.data for img in request.images if img.source_type == "base64"]

    payload: dict[str, Any] = {
        "model": model,
        "prompt": prompt,
        "images": images,
        "stream": False,
    }
    if request.json_mode:
        payload["format"] = "json"
    client = service._get_http_client()
    async with metered_call("ollama", model) as call:
        response = await client.post(
            f"{ollama_url}/api/generate",
            json=payload,
            timeout=180.0,
        )
        response.raise_for_status()
        data = response.json()
        usage = usage_from_ollama(data)
        await call.book(usage)

        return VisionResponse(
            success=True,
            content=data.get("response", ""),
            provider="ollama",
            model=model,
            tokens_used=data.get("eval_count", 0),
            response_model=usage.response_model,
            raw_response=data,
        )


__all__ = [
    "VisionTruncatedError",
    "analyze_anthropic",
    "analyze_google",
    "analyze_ollama",
    "analyze_openai",
]
