"""Text-only streaming for the OpenAI Responses provider.

``generate_stream`` yields ``(chunk, tokens_so_far)`` pairs, the contract every
provider's plain streaming call keeps. On Responses that is the typed event
stream: ``response.output_text.delta`` carries a text chunk, and the terminal
``response.completed`` / ``response.incomplete`` event carries the whole final
``Response`` with its usage.

The final response goes through :func:`result_from_response`, the reader the
buffered call uses, so a streamed answer and a buffered one cannot disagree on
the stop reason or the usage split. ``response.failed`` and ``error`` events are
raised as the neutral errors; they arrive inside a successful HTTP response and
would otherwise end the stream silently.

Streaming with tools (``generate_messages_stream``) is not implemented: the
provider declares ``supports_streaming_tools = False`` and agent turns run
buffered.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from typing import Any

from baselith.core.observability.logging import get_logger
from baselith.core.resilience.dependency_timeout import restart_dependency_timeout
from baselith.core.services.llm.cost_control import estimate_tokens
from baselith.core.services.llm.exceptions import LLMProviderError
from baselith.core.services.llm.providers._openai_responses_result import (
    failure_for_code,
    failure_from_response,
    result_from_response,
)
from baselith.core.services.llm.stop_reasons import (
    TRUNCATION_STOP_REASONS,
    raise_for_refusal,
)
from baselith.core.services.llm.usage import Usage, reported_model

logger = get_logger(__name__)

__all__ = ["stream_text"]

#: Events that end a stream with a final ``Response`` attached.
_FINAL_EVENTS = frozenset({"response.completed", "response.incomplete"})


async def _close(stream: Any) -> None:
    """Release the HTTP stream (idempotent; a dead stream may refuse)."""
    for name in ("close", "aclose"):
        closer = getattr(stream, name, None)
        if closer is None:
            continue
        try:
            await closer()
        except Exception as exc:  # closing an already-dead stream may fail
            logger.debug("openai_stream_close_failed", extra={"error": str(exc)})
        return


async def stream_text(
    client: Any,
    request: dict[str, Any],
    *,
    prompt: str,
    model: str,
    allow_refusal: bool,
    record_usage: Callable[[Usage], None],
) -> AsyncIterator[tuple[str, int]]:
    """Stream one text completion over ``responses.create(stream=True)``.

    Args:
        client: The ``AsyncOpenAI`` client.
        request: Keyword arguments for ``responses.create`` (``stream`` is added
            here).
        prompt: The prompt, for the running token estimate.
        model: Model id, for log lines and the carrier.
        allow_refusal: Return a refusal as an empty result instead of raising.
        record_usage: Callable taking a :class:`Usage`, called with the model
            as soon as the stream names it and with the metered record from the
            final event.

    Yields:
        ``(text_chunk, tokens_so_far)``; the last item, ``("", total)``, carries
        the exact billed total.

    Raises:
        LLMProviderError: A ``response.failed`` or ``error`` event, or a stream
            that ended with no final event.
        LLMRefusalError: The model refused and *allow_refusal* is False.
    """
    stream = await client.responses.create(stream=True, **request)
    tokens = estimate_tokens(prompt)
    final: Any = None
    try:
        async for event in stream:
            restart_dependency_timeout()
            kind = getattr(event, "type", None)
            if kind == "response.output_text.delta":
                chunk = str(getattr(event, "delta", "") or "")
                if chunk:
                    tokens += estimate_tokens(chunk)
                    yield chunk, tokens
            elif kind == "response.created":
                named = reported_model(getattr(event, "response", None))
                if named:
                    record_usage(Usage(response_model=named))
            elif kind in _FINAL_EVENTS:
                final = getattr(event, "response", None)
            elif kind == "response.failed":
                raise failure_from_response(getattr(event, "response", None))
            elif kind == "error":
                raise failure_for_code(
                    str(getattr(event, "code", None) or "unknown"),
                    str(getattr(event, "message", "") or ""),
                )
    finally:
        await _close(stream)

    if final is None:
        raise LLMProviderError("OpenAI response stream ended without a final event")
    result = result_from_response(final, model=model, fallback_prompt=prompt)
    usage: Usage = result.usage
    record_usage(usage)
    if not allow_refusal:
        raise_for_refusal(result.stop_reason, result.stop_details, model=model)
    if result.stop_reason in TRUNCATION_STOP_REASONS:
        logger.warning(
            "llm_response_truncated",
            extra={"model": model, "stop_reason": result.stop_reason},
        )
    # The terminal item replaces the running estimate with the billed total.
    yield "", result.tokens_used
