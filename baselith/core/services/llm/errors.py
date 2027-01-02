"""Neutral LLM error taxonomy, and the SDK→neutral exception mapping.

Both provider SDKs raise a precise, typed exception for every failure mode —
and the stack threw all of it away, wrapping everything as
``LLMProviderError("<Provider> error: ...")`` and then deciding whether to
retry by looking for ``"429"`` or ``"rate limit"`` *inside the string*. Two
consequences, both expensive:

* a 500, a dropped connection and a read timeout — the three most common
  transient failures — were never retried, because their messages carry none
  of those words;
* a prompt that merely *mentions* "rate limit" retried a request that was
  never throttled.

These classes restore the distinction without leaking an SDK type into the
call sites: the providers map at the boundary, and the retry layers decide by
``isinstance``. The string heuristic survives only as a last resort for
exception types the mapping does not recognise.

Mapping is duck-typed rather than ``isinstance``-based against the SDKs: both
``anthropic`` and ``openai`` declare structurally identical hierarchies
(``APIStatusError.status_code``, ``APITimeoutError`` under
``APIConnectionError``), the SDKs are optional dependencies here, and unit
tests patch the SDK module with a mock — under which an ``isinstance`` check
would silently match nothing.
"""

from __future__ import annotations

import re
from typing import Any, ClassVar

from baselith.core.observability.logging import get_logger
from baselith.core.services.llm.exceptions import (
    LLMProviderError,
    RateLimitError,
)

logger = get_logger(__name__)

__all__ = [
    "LLMClientError",
    "LLMConnectionError",
    "LLMContextOverflowError",
    "LLMRateLimitError",
    "LLMRefusalError",
    "LLMServerError",
    "LLMTimeoutError",
    "RETRYABLE_ERRORS",
    "is_context_overflow",
    "is_retryable",
    "map_provider_exception",
    "neutral_error_text",
    "safe_error_text",
    "retry_after_from_exception",
]

# Cap on a server-supplied Retry-After. A provider (or a proxy in front of it)
# can answer with a window far longer than any request is willing to wait;
# honouring it verbatim would pin a worker for minutes.
MAX_HONOURED_RETRY_AFTER_SECONDS = 120.0

# How much of an error body is read to classify it: a body can be megabytes.
_MAX_CLASSIFIED_CHARS = 4096


class LLMRateLimitError(RateLimitError):
    """The provider throttled the request (HTTP 429).

    Subclasses the historical :class:`~baselith.core.services.llm.exceptions.RateLimitError`
    so the retry decorators already armed with that class keep firing, and so
    existing ``except RateLimitError`` call sites are unaffected.

    Attributes:
        retry_after: Seconds the provider asked us to wait, when it said.
        status_code: Always 429 unless the caller overrides it.
    """

    def __init__(
        self,
        *args: object,
        retry_after: float | None = None,
        status_code: int | None = 429,
    ) -> None:
        super().__init__(*args, retry_after=retry_after)
        self.status_code = status_code


class LLMServerError(LLMProviderError):
    """The provider failed on its own side (HTTP 5xx). Retryable.

    Attributes:
        status_code: The upstream status, when one was reported.
    """

    def __init__(self, *args: object, status_code: int | None = None) -> None:
        super().__init__(*args)
        self.status_code = status_code


class LLMConnectionError(LLMProviderError):
    """The request never reached the provider (DNS, TLS, reset). Retryable."""


class LLMTimeoutError(LLMConnectionError):
    """The provider did not answer within the request deadline. Retryable.

    Subclasses :class:`LLMConnectionError` exactly as both SDKs place
    ``APITimeoutError`` under ``APIConnectionError``: a timeout *is* a
    connection-level failure, and a handler written for the broader class must
    keep catching it.
    """


class LLMClientError(LLMProviderError):
    """The request itself was rejected (4xx other than 429). Not retryable.

    A bad key, an unknown model, a malformed payload — resending it produces
    the same answer while spending another attempt. It is ``breaker_neutral``:
    the provider answered, so it says nothing about the provider's health and
    never opens its circuit breaker for the other callers.

    Attributes:
        status_code: The upstream status, when one was reported.
    """

    breaker_neutral: ClassVar[bool] = True

    def __init__(self, *args: object, status_code: int | None = None) -> None:
        super().__init__(*args)
        self.status_code = status_code


class LLMContextOverflowError(LLMClientError):
    """The conversation does not fit the model's context window.

    A client error like any other for retries, failover and the breaker (the
    same request gets the same answer), and the one a caller can do something
    about: a shorter conversation may fit
    (:mod:`baselith.core.reasoning.overflow_recovery`).
    """


class LLMRefusalError(LLMProviderError):
    """The model declined to answer (``stop_reason == "refusal"``).

    Distinct from a content-filter *error*: the request succeeded and was
    billed, the model simply refused to produce the completion. Callers that
    want to inspect the refusal instead of failing pass ``allow_refusal=True``.
    ``breaker_neutral`` for the same reason: a refusal is an answer, not an
    outage.

    Attributes:
        category: Provider-reported refusal category, when given.
        explanation: Provider-reported explanation, when given.
    """

    breaker_neutral: ClassVar[bool] = True

    def __init__(
        self,
        *args: object,
        category: str | None = None,
        explanation: str | None = None,
    ) -> None:
        if not args:
            detail = ": ".join(part for part in (category, explanation) if part)
            args = (
                f"Model refused to answer ({detail})"
                if detail
                else "Model refused to answer",
            )
        super().__init__(*args)
        self.category = category
        self.explanation = explanation


#: Failures worth another attempt: the condition may not hold a moment later.
RETRYABLE_ERRORS: tuple[type[Exception], ...] = (
    LLMRateLimitError,
    RateLimitError,
    LLMServerError,
    LLMConnectionError,
    LLMTimeoutError,
)

#: Substrings that identify a throttle in an exception type the mapping does
#: not know. Kept narrow on purpose — this is the heuristic that used to be
#: the *only* signal.
_RATE_LIMIT_MARKERS = ("429", "rate limit", "too many")


#: How providers say that a prompt is too long. Each pattern names the context
#: or the prompt's token count, so a 400 about an output cap, an image or a
#: string field does not match.
_CONTEXT_OVERFLOW_RE = re.compile(
    r"context[ _-](?:length|window|size)[ _-](?:is )?exceeded"
    r"|(?:maximum|max|available) context (?:length|window|size|limit)"
    r"|exceeds? (?:the )?(?:model'?s? )?context (?:length|window|limit)"
    r"|longer than the (?:maximum model|(?:model's )?(?:maximum )?context) length"
    r"|(?:prompt|input) (?:is )?too long"
    r"|too many (?:input|prompt) tokens"
    r"|input tokens exceed the configured limit"
    r"|input token count .{0,40}exceeds the maximum number of tokens"
    r"|maximum input length is .{0,20}tokens"
    r"|`inputs` tokens \+ `max_new_tokens` must be",
    re.IGNORECASE,
)


def is_context_overflow(status: int | None, text: str) -> bool:
    """Whether a rejected request was rejected for its length.

    Args:
        status: The HTTP status, when there was one.
        text: The provider's error code and message.

    Returns:
        True for a 413, and for a 400 or 422 whose text says so.
    """
    if status == 413:
        return True
    if status not in (None, 400, 422):
        return False
    return _CONTEXT_OVERFLOW_RE.search(text[:_MAX_CLASSIFIED_CHARS]) is not None


def is_retryable(exc: BaseException) -> bool:
    """Whether *exc* is worth retrying.

    Args:
        exc: The failure raised by a provider call.

    Returns:
        bool: True for the transient classes (rate limit, 5xx, connection,
        timeout). Unknown exception types fall back to the legacy substring
        heuristic so nothing that used to retry stops retrying.
    """
    if isinstance(exc, (LLMClientError, LLMRefusalError)):
        return False
    if isinstance(exc, RETRYABLE_ERRORS):
        return True
    # Unknown type, or the generic provider wrapper: fall back to the text.
    text = str(exc).lower()
    return any(marker in text for marker in _RATE_LIMIT_MARKERS)


def retry_after_from_exception(exc: BaseException) -> float | None:
    """Extract the RFC 9110 ``Retry-After`` window from a provider exception.

    Provider SDKs surface the HTTP response on the raised error, so the header
    is reachable without depending on any one SDK's types: the lookup is
    duck-typed and every failure path returns ``None``, leaving the retry layer
    on its own backoff curve.

    Only the delta-seconds form is honoured. The HTTP-date form is valid per
    the RFC but rare from these APIs, and parsing it correctly needs the
    server's clock — a skewed one would produce a wildly wrong wait.

    Args:
        exc: The provider exception, typically a 429.

    Returns:
        float | None: Seconds to wait, or ``None`` when unavailable, absurd
        (beyond :data:`MAX_HONOURED_RETRY_AFTER_SECONDS`) or not a number.
    """
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None)
    if headers is None:
        return None
    try:
        raw = headers.get("retry-after") or headers.get("Retry-After")
    except Exception:
        logger.debug("retry_after_header_unreadable", exc_info=True)
        return None
    if not raw:
        return None
    try:
        seconds = float(str(raw).strip())
    except (TypeError, ValueError):
        return None  # HTTP-date form, or malformed
    if seconds <= 0 or seconds > MAX_HONOURED_RETRY_AFTER_SECONDS:
        return None
    return seconds


def _class_names(exc: BaseException) -> frozenset[str]:
    """Every class name in *exc*'s MRO (SDK-agnostic type identification)."""
    return frozenset(cls.__name__ for cls in type(exc).__mro__)


def _status_code(exc: BaseException) -> int | None:
    """The upstream HTTP status carried by *exc*, when it is a real int.

    On the exception itself (the vendor SDKs), else on its ``response`` (httpx
    and the clients built on its errors).
    """
    for carrier in (exc, getattr(exc, "response", None)):
        status: Any = getattr(carrier, "status_code", None)
        if isinstance(status, int) and not isinstance(status, bool):
            return status
    return None


#: The status each Anthropic error type stands for. An error that ends a stream
#: arrives after the ``200`` that opened it, so the type in the event is the only
#: place that says whether it was a throttle, an outage or a bad request.
_STREAM_ERROR_STATUS: dict[str, int] = {
    "invalid_request_error": 400,
    "authentication_error": 401,
    "billing_error": 402,
    "permission_error": 403,
    "not_found_error": 404,
    "request_too_large": 413,
    "rate_limit_error": 429,
    "api_error": 500,
    "timeout_error": 504,
    "overloaded_error": 529,
}


def _stream_error_status(exc: BaseException) -> int | None:
    """The status an error event inside a ``200`` stream stands for."""
    body = getattr(exc, "body", None)
    error = body.get("error") if isinstance(body, dict) else None
    kind = error.get("type") if isinstance(error, dict) else None
    return _STREAM_ERROR_STATUS.get(kind) if isinstance(kind, str) else None


def safe_error_text(exc: BaseException) -> str:
    """A description of *exc* that can never carry a body, prompt or header.

    SDK errors stringify with the upstream response body, and a server that
    echoes its request back (a 400 quoting the offending message, a gateway
    reflecting an ``Authorization`` header) would put prompts, tool arguments
    or bearer tokens into exception messages and logs. Only the exception's
    class name and HTTP status are safe to keep.

    Args:
        exc: The upstream exception.

    Returns:
        ``"<ClassName>"`` or ``"<ClassName> (HTTP <status>)"``.
    """
    status = _status_code(exc)
    name = type(exc).__name__
    return f"{name} (HTTP {status})" if status is not None else name


def neutral_error_text(exc: BaseException) -> str:
    """The message of an error of this package, else :func:`safe_error_text`.

    This package's own errors say what an operator can act on (which stage has
    no message API, which model no server answers for) and never quote an
    upstream body.
    """
    return str(exc) if isinstance(exc, LLMProviderError) else safe_error_text(exc)


def map_provider_exception(
    exc: BaseException,
    *,
    provider: str,
    action: str = "",
    redact: bool | None = None,
    endpoint: str = "",
) -> LLMProviderError:
    """Translate an SDK exception into this package's neutral taxonomy.

    The message names the failure by type and status only
    (:func:`safe_error_text`): it travels to clients, job records, checkpoints
    and spans, and an SDK's own text may quote a prompt or a credential. Each
    provider logs that text, masked, before it maps the error.

    Args:
        exc: The exception raised by the provider SDK.
        provider: Human-readable provider label for the message
            (``"Anthropic"``, ``"OpenAI"``).
        action: Optional qualifier for the message (``"streaming"``).
        redact: Deprecated and ignored: the message is always redacted.
        endpoint: The server that was called, for the message. Worth naming
            where a wrong address is a common cause (a self-hosted server).

    Returns:
        LLMProviderError: The most specific neutral class the exception maps
        to; a plain :class:`LLMProviderError` when it matches nothing known.
        Neutral errors are returned unchanged, so a mapping applied twice is a
        no-op.
    """
    if redact is not None:
        import warnings

        from baselith.core.stability import _deprecation_message

        warnings.warn(
            _deprecation_message(
                "map_provider_exception(redact=)", "1.11", "2.0", None
            ),
            DeprecationWarning,
            stacklevel=2,
        )
    if isinstance(exc, LLMProviderError):
        return exc

    label = f"{provider} {action}".strip()
    detail = safe_error_text(exc)
    where = f" against {endpoint}" if endpoint else ""
    message = f"{label} error{where}: {detail}"
    names = _class_names(exc)

    # Timeout before connection: both SDKs nest APITimeoutError under
    # APIConnectionError, so the broader check would swallow it. The SDKs wrap
    # what fails before the response; while a stream is read, httpx's own
    # classes come through (``TimeoutException`` under ``TransportError``).
    if names & {"APITimeoutError", "TimeoutException"} or isinstance(exc, TimeoutError):
        return LLMTimeoutError(message)
    if names & {"APIConnectionError", "TransportError"} or isinstance(
        exc, ConnectionError
    ):
        return LLMConnectionError(message)

    status = _status_code(exc)
    if status is not None and status < 400:
        status = _stream_error_status(exc)
    if status == 429 or "RateLimitError" in names:
        return LLMRateLimitError(
            message,
            retry_after=retry_after_from_exception(exc),
            status_code=status or 429,
        )
    if status is not None:
        if status >= 500:
            return LLMServerError(message, status_code=status)
        if is_context_overflow(status, str(exc)):
            return LLMContextOverflowError(message, status_code=status)
        if status >= 400:
            return LLMClientError(message, status_code=status)
    if is_retryable(exc):
        # A throttle only its text gives away, and the text stops here.
        return LLMRateLimitError(
            message, retry_after=retry_after_from_exception(exc), status_code=None
        )
    return LLMProviderError(message)
