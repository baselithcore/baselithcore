"""Read a Responses API ``Response`` back into the neutral :class:`LLMResult`.

Pure functions, no client. One reader serves the buffered call and the final
event of a stream, so the two cannot disagree about what a response meant.

What the mapping decides:

* **Text and tool calls** come from the ``output`` items: ``message`` items
  carry ``output_text`` (and ``refusal``) parts, ``function_call`` items carry
  the call. A ``function_call``'s ``arguments`` is a JSON *string*, parsed here
  with the same ``_raw`` fallback the Chat Completions reader uses.
* **The replayable turn.** The whole ``output`` list goes, as JSON dicts and
  exactly as returned, into one carrier ``ThinkingBlock`` (see
  :mod:`._openai_responses_input`), ahead of the ordinary text and tool blocks
  the agent loop reads.
* **Stop reason.** ``failed`` is raised (a failure inside an HTTP 200 would
  otherwise surface as an empty answer); ``incomplete`` becomes ``max_tokens``
  (``content_filter`` becomes ``refusal``) so the existing truncation policy
  applies; a refusal part becomes ``refusal``; otherwise ``tool_use`` or
  ``end_turn``.
* **Usage.** ``input_tokens`` counts cached tokens *inside* it and
  ``output_tokens`` counts reasoning tokens inside it, so the cached share is
  split out as a cache read and nothing is subtracted from the output.

Nothing here logs a payload: reasoning items are encrypted and opaque, and the
output may be a tenant's data.
"""

from __future__ import annotations

import json
from typing import Any

from baselith.core.observability.logging import get_logger
from baselith.core.services.llm._message_types import (
    ContentBlock,
    Message,
    TextBlock,
    ThinkingBlock,
    ToolUseBlock,
)
from baselith.core.services.llm.cost_control import estimate_tokens
from baselith.core.services.llm.errors import (
    LLMClientError,
    LLMContextOverflowError,
    LLMRateLimitError,
    LLMServerError,
    is_context_overflow,
)
from baselith.core.services.llm.exceptions import LLMProviderError
from baselith.core.services.llm.providers._openai_responses_input import carrier_payload
from baselith.core.services.llm.stop_reasons import STOP_MAX_TOKENS, STOP_REFUSAL
from baselith.core.services.llm.tool_calling import LLMResult, ToolCall
from baselith.core.services.llm.usage import Usage, reported_model

logger = get_logger(__name__)

__all__ = [
    "failure_for_code",
    "failure_from_response",
    "output_items",
    "result_from_response",
    "usage_from_response",
]

#: ``error.code`` values that mean the request was rejected (not retryable, and
#: no statement about the provider's health).
_CLIENT_ERROR_CODES = frozenset(
    {
        "invalid_prompt",
        "data_residency_mismatch",
        "bio_policy",
        "invalid_image",
        "invalid_image_format",
        "invalid_base64_image",
        "invalid_image_url",
        "image_too_large",
        "image_too_small",
        "image_parse_error",
        "image_content_policy_violation",
        "invalid_image_mode",
        "image_file_too_large",
        "unsupported_image_media_type",
        "empty_image_file",
        "failed_to_download_image",
        "image_file_not_found",
    }
)
_SERVER_ERROR_CODES = frozenset({"server_error", "vector_store_timeout"})

#: Longest slice of the provider's own error message that is logged.
_MAX_ERROR_CHARS = 300


def _get(obj: Any, name: str) -> Any:
    """Read ``name`` off an SDK object or a plain dict."""
    if isinstance(obj, dict):
        return obj.get(name)
    return getattr(obj, name, None)


def _int(value: Any) -> int:
    """Non-negative int, or 0 for ``None``/mocks/non-numeric values."""
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return max(value, 0)


def output_items(response: Any) -> list[dict[str, Any]]:
    """The response's ``output`` items as JSON-ready dicts, as returned.

    Serialised the way the SDK serialises a model it is handed as request
    input (``exclude_unset``, JSON mode), so replaying the dicts sends what
    appending ``response.output`` to ``input`` would have sent.

    Args:
        response: The ``Response`` (SDK object or dict).

    Returns:
        list[dict]: One dict per output item.
    """
    items: list[dict[str, Any]] = []
    for item in _get(response, "output") or []:
        if isinstance(item, dict):
            items.append(dict(item))
            continue
        dump = getattr(item, "model_dump", None)
        if callable(dump):
            items.append(dict(dump(mode="json", exclude_unset=True)))
    return items


def usage_from_response(raw: Any, *, model: str | None = None) -> Usage:
    """Split a Responses ``usage`` object into billing buckets.

    Args:
        raw: ``response.usage``, or ``None``. The images API reports the same
            fields.
        model: The model the response names.

    Returns:
        Usage: Uncached input, cached input as a cache read, and every output
        token (reasoning included). Empty when *raw* is ``None``.
        ``input_tokens_details.cache_write_tokens`` is not mapped: how OpenAI
        bills it is not documented, and an assumed premium would misprice.
    """
    if raw is None:
        return Usage(response_model=model)
    input_tokens = _int(_get(raw, "input_tokens"))
    cached = min(
        _int(_get(_get(raw, "input_tokens_details"), "cached_tokens")), input_tokens
    )
    return Usage(
        input_tokens=input_tokens - cached,
        output_tokens=_int(_get(raw, "output_tokens")),
        cache_read_tokens=cached,
        response_model=model,
    )


def failure_for_code(code: str, message: str = "") -> LLMProviderError:
    """The neutral error for a response or stream error with this ``code``.

    Args:
        code: The ``error.code`` the API reported (``unknown`` when it sent
            none).
        message: The provider's own message. Logged, bounded and
            credential-masked; the error names the code only, because its text
            reaches clients and this one may quote the prompt.

    Returns:
        The most specific neutral error: rate limit, server error, a rejected
        request (breaker-neutral), or a plain provider error for a code this
        code does not know.
    """
    from baselith.core.observability.redaction import redact_secrets

    detail = redact_secrets(message[:_MAX_ERROR_CHARS]).strip()
    if detail:
        logger.error(f"OpenAI response failed ({code}): {detail}")
    text = f"OpenAI response failed ({code})"
    if code == "rate_limit_exceeded":
        return LLMRateLimitError(text)
    if code in _SERVER_ERROR_CODES:
        return LLMServerError(text)
    if is_context_overflow(None, f"{code} {message}"):
        return LLMContextOverflowError(text)
    if code in _CLIENT_ERROR_CODES:
        return LLMClientError(text)
    return LLMProviderError(text)


def failure_from_response(response: Any) -> LLMProviderError:
    """The neutral error for a ``failed`` response.

    Args:
        response: A response whose ``status`` is ``failed``.

    Returns:
        See :func:`failure_for_code`.
    """
    error = _get(response, "error")
    return failure_for_code(
        str(_get(error, "code") or "unknown"), str(_get(error, "message") or "")
    )


def _parse_arguments(raw: Any) -> dict[str, Any]:
    """A tool call's JSON-string arguments as a dict (``_raw`` when unparseable)."""
    try:
        parsed = json.loads(raw) if raw else {}
    except (json.JSONDecodeError, TypeError):
        return {"_raw": raw}
    return parsed if isinstance(parsed, dict) else {"_raw": parsed}


def _stop_reason(
    response: Any, *, refused: bool, has_calls: bool
) -> tuple[str, dict[str, Any] | None]:
    """The neutral stop reason, and a refusal's details when it is one."""
    status = _get(response, "status")
    reason = _get(_get(response, "incomplete_details"), "reason")
    if refused:
        return STOP_REFUSAL, None
    if status == "incomplete":
        if reason == "content_filter":
            return STOP_REFUSAL, {"explanation": "content_filter"}
        # ``max_output_tokens`` and any reason added later: the answer is cut
        # off, which is what the truncation policy keys on.
        return STOP_MAX_TOKENS, None
    return ("tool_use" if has_calls else "end_turn"), None


def result_from_response(
    response: Any, *, model: str, fallback_prompt: str
) -> LLMResult:
    """Read a ``Response`` into the neutral :class:`LLMResult`.

    Args:
        response: The ``Response`` (SDK object or dict).
        model: The model the request asked for; stored on the carrier so a later
            request to another model does not replay these items.
        fallback_prompt: Prompt text, used only to estimate tokens when the
            server reported no usage at all.

    Returns:
        LLMResult: text and/or tool calls, metered usage, the normalised stop
        reason, and ``message`` — the assistant turn, carrier first.

    Raises:
        LLMProviderError: The response ``failed`` (or ended in a state a
            synchronous call never returns), as the most specific neutral
            error.
    """
    status = _get(response, "status")
    if status == "failed":
        raise failure_from_response(response)
    if status in ("cancelled", "queued", "in_progress"):
        raise LLMProviderError(f"OpenAI response did not finish (status {status})")

    texts: list[str] = []
    refusals: list[str] = []
    blocks: list[ContentBlock] = []
    calls: list[ToolCall] = []
    for item in _get(response, "output") or []:
        kind = _get(item, "type")
        if kind == "message":
            for part in _get(item, "content") or []:
                part_type = _get(part, "type")
                if part_type == "output_text":
                    texts.append(str(_get(part, "text") or ""))
                elif part_type == "refusal":
                    refusals.append(str(_get(part, "refusal") or ""))
        elif kind == "function_call":
            call_id = str(_get(item, "call_id") or _get(item, "id") or "")
            name = str(_get(item, "name") or "")
            arguments = _parse_arguments(_get(item, "arguments"))
            calls.append(ToolCall(id=call_id, name=name, arguments=arguments))
            blocks.append(ToolUseBlock(id=call_id, name=name, input=dict(arguments)))

    text = "".join(texts).strip() or None
    refusal = " ".join(r for r in refusals if r.strip()).strip() or None
    if text:
        blocks.insert(0, TextBlock(text=text))
    items = output_items(response)
    if items:
        blocks.insert(0, ThinkingBlock(payload=carrier_payload(items, model)))

    stop_reason, details = _stop_reason(
        response, refused=refusal is not None, has_calls=bool(calls)
    )
    if refusal is not None:
        details = {"explanation": refusal}

    usage = usage_from_response(_get(response, "usage"), model=reported_model(response))
    tokens_used = (
        usage.total
        or _int(_get(_get(response, "usage"), "total_tokens"))
        or (estimate_tokens(fallback_prompt) + estimate_tokens(text or ""))
    )
    return LLMResult(
        text=text,
        tool_calls=calls,
        stop_reason=stop_reason,
        stop_details=details,
        tokens_used=tokens_used,
        usage=usage,
        native=True,
        raw=response,
        message=Message(role="assistant", content=blocks),
    )
