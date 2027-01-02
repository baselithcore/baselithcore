"""What a google-genai response tells the accounting layer.

Two pure readers over a ``GenerateContentResponse`` (duck-typed: the SDK is an
optional extra and is never imported here):

* :func:`usage_from_gemini` turns ``usage_metadata`` into the neutral
  :class:`~baselith.core.services.llm.usage.Usage` record, so Gemini spend is
  priced from metered buckets like every other provider's and not from a
  prompt-plus-candidates sum.
* :func:`warn_abnormal_finish` makes an unusual finish reason visible in the
  logs; it never changes what the provider returns.
"""

from __future__ import annotations

from typing import Any

from baselith.core.observability.logging import get_logger
from baselith.core.services.llm.stop_reasons import STOP_MAX_TOKENS, STOP_REFUSAL
from baselith.core.services.llm.usage import Usage, reported_model

__all__ = ["usage_from_gemini", "warn_abnormal_finish"]

logger = get_logger(__name__)

#: Neutral stop reasons that need no warning from here: a normal end of turn
#: (or of a tool turn), a refusal (``raise_for_refusal`` logs it) and a
#: truncation (the provider logs ``llm_response_truncated``). Anything else is
#: a Gemini finish reason passed through lower-cased by ``gemini_stop``:
#: ``malformed_function_call``, ``unexpected_tool_call``, ``too_many_tool_calls``,
#: ``missing_thought_signature``, ``malformed_response``, ``other`` and so on.
_QUIET_STOPS = frozenset({"end_turn", "tool_use", STOP_REFUSAL, STOP_MAX_TOKENS})


def _count(value: Any) -> int:
    """A usage counter as a non-negative int (``None`` and mocks read as 0)."""
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return max(value, 0)


def usage_from_gemini(response: Any) -> Usage:
    """Read the metered token buckets of a ``generateContent`` response.

    Gemini reports the prompt as one figure that already contains the tokens
    served from a cache (``cached_content_token_count``), so the cached part is
    split out and billed at the cache-read rate. Thinking tokens are reported
    apart from the answer's (``thoughts_token_count``) but are billed as
    output, as are the tokens a server-side tool feeds back to the model
    (``tool_use_prompt_token_count``), which bill as input.

    Args:
        response: A ``GenerateContentResponse`` (or one streamed chunk); an
            object without ``usage_metadata`` reads as no usage.

    Returns:
        Usage: ``input`` is the uncached prompt plus tool-use prompt tokens,
        ``output`` the candidate plus thinking tokens and ``cache_read`` the
        cached prompt tokens. Empty when the response carried no metadata.
    """
    raw = getattr(response, "usage_metadata", None)
    model = reported_model(response, "model_version")
    if raw is None:
        return Usage(response_model=model)
    prompt = _count(getattr(raw, "prompt_token_count", 0))
    cached = min(_count(getattr(raw, "cached_content_token_count", 0)), prompt)
    return Usage(
        input_tokens=prompt
        - cached
        + _count(getattr(raw, "tool_use_prompt_token_count", 0)),
        output_tokens=_count(getattr(raw, "candidates_token_count", 0))
        + _count(getattr(raw, "thoughts_token_count", 0)),
        cache_read_tokens=cached,
        response_model=model,
    )


def warn_abnormal_finish(stop_reason: str, *, model: str) -> None:
    """Log a WARNING when Gemini ended a turn for a reason that is not a stop.

    A malformed function call or a missing thought signature otherwise
    surfaces as an empty answer with nothing in the logs to explain it. The
    stop reason the caller sees is unchanged.

    Args:
        stop_reason: The neutral stop reason from ``gemini_stop``.
        model: The model that answered, for the log record.
    """
    if stop_reason in _QUIET_STOPS:
        return
    logger.warning(
        "llm_gemini_abnormal_finish",
        extra={"model": model, "finish_reason": stop_reason},
    )
