"""Google Gemini provider (google-genai SDK).

Optional dependency: install with ``pip install "baselith-core[gemini]"``.
The import is guarded — the provider raises :class:`LLMProviderError` at
call time when the SDK is absent, so the core package never hard-depends
on ``google-genai``.

Native tool-calling and structured outputs are supported: tool specs map to
Gemini ``function_declarations`` and a ``ResponseFormat`` maps to
``response_mime_type="application/json"`` + ``response_schema``. A forced
single tool (``ToolChoice.forced``) is mode ``ANY`` restricted to that
function through ``allowed_function_names``.

Every call publishes its metered usage (uncached input, output with thinking
tokens, cached input) to the caller's ``usage_sink`` and, for the structured
path, on ``LLMResult.usage``; see
:func:`~baselith.core.services.llm.providers._gemini_response.usage_from_gemini`.

The API key is held as a :class:`pydantic.SecretStr` and unwrapped only when
the SDK client is built. SDK failures go through the neutral error taxonomy
(:mod:`baselith.core.services.llm.errors`): a 429, a 5xx, a timeout or a dropped
connection is retryable, and any other 4xx is a breaker-neutral
:class:`~baselith.core.services.llm.errors.LLMClientError`. The first
candidate's finish reason is mapped onto the neutral stop reasons:
``MAX_TOKENS`` is a truncation, and the safety-type reasons (and a blocked
prompt) are a refusal, handled exactly like an Anthropic ``refusal`` or an
OpenAI refusal. Any other finish reason (``MALFORMED_FUNCTION_CALL``,
``MISSING_THOUGHT_SIGNATURE`` ...) still passes through lower-cased and also
logs an ``llm_gemini_abnormal_finish`` warning.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

from pydantic import SecretStr

from baselith.core.observability.logging import get_logger
from baselith.core.resilience.circuit_breaker import get_circuit_breaker
from baselith.core.resilience.dependency_timeout import restart_dependency_timeout
from baselith.core.services.llm.errors import (
    LLMClientError,
    LLMConnectionError,
    LLMContextOverflowError,
    LLMRateLimitError,
    LLMRefusalError,
    LLMServerError,
    LLMTimeoutError,
    is_context_overflow,
    map_provider_exception,
    retry_after_from_exception,
    safe_error_text,
)
from baselith.core.services.llm.exceptions import LLMProviderError, describe_exception
from baselith.core.services.llm.providers._gemini_client import gemini_http_options
from baselith.core.services.llm.providers._gemini_response import (
    usage_from_gemini,
    warn_abnormal_finish,
)
from baselith.core.services.llm.stop_reasons import (
    STOP_MAX_TOKENS,
    STOP_REFUSAL,
    raise_for_refusal,
)
from baselith.core.services.llm.tool_calling import (
    LLMResult,
    LLMToolSpec,
    ResponseFormat,
    ToolCall,
    ToolChoice,
)
from baselith.core.services.llm.usage import Usage

logger = get_logger(__name__)

#: Gemini ``FinishReason`` names meaning the model or its safety layer declined
#: to produce the answer (google-genai 1.x enum). Mapped to ``refusal``.
GEMINI_REFUSAL_REASONS = frozenset(
    {
        "SAFETY",
        "RECITATION",
        "BLOCKLIST",
        "PROHIBITED_CONTENT",
        "SPII",
        "IMAGE_SAFETY",
        "IMAGE_PROHIBITED_CONTENT",
        "IMAGE_RECITATION",
    }
)

#: Gemini ``FinishReason`` name for an answer cut off by the output cap.
GEMINI_TRUNCATION_REASON = "MAX_TOKENS"

#: Finish reasons that mean "finished normally".
_NORMAL_FINISH = frozenset({"STOP", "FINISH_REASON_UNSPECIFIED"})

#: Exception class names (httpx, aiohttp) for a request that timed out or
#: never reached the API. google-genai raises them unwrapped.
_TIMEOUT_NAMES = frozenset({"TimeoutException", "ServerTimeoutError"})
_CONNECTION_NAMES = frozenset(
    {"ConnectError", "NetworkError", "TransportError", "ClientConnectionError"}
)


def _enum_name(value: Any) -> str | None:
    """The member name of a google-genai enum, or the plain string."""
    name = getattr(value, "name", None)
    if isinstance(name, str):
        return name
    return value if isinstance(value, str) else None


def _refusal_details(reason: str, message: str | None) -> dict[str, Any]:
    """``stop_details`` for a refusal: the lower-cased reason, and why."""
    details: dict[str, Any] = {"category": reason.lower()}
    if message:
        details["explanation"] = message
    return details


def gemini_stop(
    finish_reason: str | None,
    *,
    block_reason: str | None = None,
    message: str | None = None,
) -> tuple[str, dict[str, Any] | None]:
    """Map a Gemini finish (or prompt block) reason to a neutral stop reason.

    Args:
        finish_reason: The first candidate's ``FinishReason`` name, if any.
        block_reason: ``prompt_feedback.block_reason`` name, when the prompt
            itself was blocked and no candidate came back.
        message: The provider's explanation, when it sent one.

    Returns:
        ``(stop_reason, stop_details)``: ``refusal`` with a category for a
        safety-type reason or a blocked prompt, ``max_tokens`` for
        ``MAX_TOKENS``, ``end_turn`` for a normal finish, otherwise the
        lower-cased Gemini name so an unusual finish is never hidden.
    """
    if block_reason and block_reason != "BLOCKED_REASON_UNSPECIFIED":
        return STOP_REFUSAL, _refusal_details(block_reason, message)
    if finish_reason is None or finish_reason in _NORMAL_FINISH:
        return "end_turn", None
    if finish_reason in GEMINI_REFUSAL_REASONS:
        return STOP_REFUSAL, _refusal_details(finish_reason, message)
    if finish_reason == GEMINI_TRUNCATION_REASON:
        return STOP_MAX_TOKENS, None
    return finish_reason.lower(), None


def _response_stop(response: Any) -> tuple[str, dict[str, Any] | None]:
    """Neutral stop reason of an SDK ``GenerateContentResponse``."""
    candidates = getattr(response, "candidates", None)
    if isinstance(candidates, list) and candidates:
        first = candidates[0]
        message = getattr(first, "finish_message", None)
        return gemini_stop(
            _enum_name(getattr(first, "finish_reason", None)),
            message=message if isinstance(message, str) else None,
        )
    feedback = getattr(response, "prompt_feedback", None)
    message = getattr(feedback, "block_reason_message", None)
    return gemini_stop(
        None,
        block_reason=_enum_name(getattr(feedback, "block_reason", None)),
        message=message if isinstance(message, str) else None,
    )


def map_gemini_exception(exc: BaseException, *, action: str = "") -> LLMProviderError:
    """Translate a google-genai failure into the neutral error taxonomy.

    google-genai reports the HTTP status as ``APIError.code`` (not the
    ``status_code`` the shared mapper reads) and lets httpx/aiohttp transport
    errors through unwrapped, so both are recognised here before falling back
    to :func:`~baselith.core.services.llm.errors.map_provider_exception`.

    Args:
        exc: The exception raised by the SDK call.
        action: Optional qualifier for the message (``"streaming"``).

    Returns:
        The most specific neutral error; neutral errors are returned as is.
    """
    if isinstance(exc, LLMProviderError):
        return exc
    names = frozenset(cls.__name__ for cls in type(exc).__mro__)
    message = f"{f'Gemini {action}'.strip()} error: {safe_error_text(exc)}"
    code = getattr(exc, "code", None)
    if "APIError" in names and isinstance(code, int) and not isinstance(code, bool):
        if code == 429:
            return LLMRateLimitError(
                message, retry_after=retry_after_from_exception(exc), status_code=429
            )
        if code >= 500:
            return LLMServerError(message, status_code=code)
        if is_context_overflow(code, str(exc)):
            return LLMContextOverflowError(message, status_code=code)
        if code >= 400:
            return LLMClientError(message, status_code=code)
    if names & _TIMEOUT_NAMES:
        return LLMTimeoutError(message)
    if names & _CONNECTION_NAMES:
        return LLMConnectionError(message)
    return map_provider_exception(exc, provider="Gemini", action=action)


def _to_function_declarations(tools: list[LLMToolSpec]) -> list[dict[str, Any]]:
    """Map neutral tool specs to Gemini function declarations."""
    return [
        {
            "name": t.name,
            "description": t.description,
            "parameters": t.parameters,
        }
        for t in tools
    ]


def _function_calling_config(
    tool_choice: ToolChoice | None,
) -> dict[str, Any] | None:
    """Map a neutral tool choice to Gemini's ``function_calling_config``.

    ``any`` is mode ``ANY`` (some declared function must be called). ``tool``
    is the same mode narrowed with ``allowed_function_names`` to the one named
    function; without the name the model could call any of them, so a forced
    single tool was not forced at all.

    Returns:
        The config dict, or ``None`` for ``auto`` (Gemini's default) and for
        no choice.
    """
    mode = getattr(tool_choice, "mode", None)
    if mode == "any":
        return {"mode": "ANY"}
    if mode == "tool" and tool_choice is not None:
        return {"mode": "ANY", "allowed_function_names": [tool_choice.name]}
    if mode == "none":
        return {"mode": "NONE"}
    return None


def _call_options(kwargs: dict[str, Any]) -> dict[str, Any]:
    """The caller's system prompt and sampling parameters, as given."""
    names = ("system", "temperature", "max_tokens", "top_p", "seed")
    return {name: kwargs.get(name) for name in names}


class GeminiProvider:
    """LLM provider backed by the Google Gemini API (google-genai SDK)."""

    supports_native_tools: bool = True

    def __init__(
        self,
        api_key: SecretStr | str,
        request_timeout: float = 120.0,
    ):
        """Initialize the provider (client built lazily on first call).

        Args:
            api_key: Gemini API key; a plain string is wrapped in
                :class:`~pydantic.SecretStr` so it never shows in a ``repr``.
            request_timeout: Per-request timeout in seconds.
        """
        self._api_key = (
            api_key if isinstance(api_key, SecretStr) else SecretStr(api_key)
        )
        self._request_timeout = request_timeout
        self._client: Any | None = None

    def _ensure_client(self) -> Any:
        """Build the async google-genai client on first use."""
        if self._client is None:
            try:
                from google import genai
            except ImportError as exc:
                raise LLMProviderError(
                    "google-genai is not installed — "
                    'install with: pip install "baselith-core[gemini]"'
                ) from exc
            http_options: Any = gemini_http_options(self._request_timeout)
            self._client = genai.Client(
                api_key=self._api_key.get_secret_value(),
                http_options=http_options,
            )
        return self._client

    async def close(self) -> None:
        """Release the underlying client (no persistent transport to close)."""
        self._client = None

    @staticmethod
    def _record_usage(kwargs: dict[str, Any], usage: Usage) -> None:
        """Publish the metered usage to a caller-supplied sink, when there is one.

        The ``(text, total_tokens)`` return type cannot carry the
        input/output/cache split, and re-deriving it from a tokenizer estimate
        drops thinking tokens and bills cache reads at the full input rate.
        """
        sink = kwargs.get("usage_sink")
        if isinstance(sink, list) and not usage.is_empty:
            sink.append(usage)

    def _config(
        self,
        json_mode: bool = False,
        *,
        system: str | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        top_p: float | None = None,
        seed: int | None = None,
        tools: list[LLMToolSpec] | None = None,
        response_format: ResponseFormat | None = None,
        tool_choice: ToolChoice | None = None,
    ) -> dict[str, Any]:
        """Build the generate_content config dict from neutral parameters."""
        config: dict[str, Any] = {}
        if system:
            config["system_instruction"] = system
        sampling = {
            "temperature": temperature,
            "max_output_tokens": max_tokens,
            "top_p": top_p,
            "seed": seed,
        }
        config.update({k: v for k, v in sampling.items() if v is not None})
        if tools:
            config["tools"] = [
                {"function_declarations": _to_function_declarations(tools)}
            ]
            calling = _function_calling_config(tool_choice)
            if calling is not None:
                config["tool_config"] = {"function_calling_config": calling}
        if response_format is not None:
            config["response_mime_type"] = "application/json"
            config["response_schema"] = response_format.schema
        elif json_mode:
            config["response_mime_type"] = "application/json"
        return config

    @get_circuit_breaker("gemini_provider")
    async def generate(
        self, prompt: str, model: str, json_mode: bool = False, **kwargs: Any
    ) -> tuple[str, int]:
        """Generate a text completion.

        Returns:
            tuple[str, int]: Response text and total token count.
        """
        client = self._ensure_client()
        try:
            response = await client.aio.models.generate_content(
                model=model,
                contents=prompt,
                config=self._config(
                    json_mode,
                    **_call_options(kwargs),
                ),
            )
            # Booked before the refusal check: a declined answer was billed.
            usage = usage_from_gemini(response)
            self._record_usage(kwargs, usage)
            stop_reason, stop_details = _response_stop(response)
            if not kwargs.get("allow_refusal", False):
                raise_for_refusal(stop_reason, stop_details, model=model)
            if stop_reason == STOP_MAX_TOKENS:
                logger.warning(
                    "llm_response_truncated",
                    extra={"model": model, "stop_reason": stop_reason},
                )
            warn_abnormal_finish(stop_reason, model=model)
            return response.text or "", usage.total
        except LLMRefusalError:
            # Billed and answered; ``raise_for_refusal`` already logged it.
            raise
        except Exception as e:
            logger.error(f"Gemini generation error: {describe_exception(e)}")
            raise map_gemini_exception(e) from e

    @get_circuit_breaker("gemini_provider")
    async def generate_structured(
        self,
        prompt: str,
        model: str,
        *,
        tools: list[LLMToolSpec] | None = None,
        tool_choice: ToolChoice | None = None,
        response_format: ResponseFormat | None = None,
        **kwargs: Any,
    ) -> LLMResult:
        """Generate with native tool-calling / structured output."""
        client = self._ensure_client()
        try:
            response = await client.aio.models.generate_content(
                model=model,
                contents=prompt,
                config=self._config(
                    **_call_options(kwargs),
                    tools=tools,
                    tool_choice=tool_choice,
                    response_format=response_format,
                ),
            )
            tool_calls = self._extract_tool_calls(response)
            usage = usage_from_gemini(response)
            self._record_usage(kwargs, usage)
            stop_reason, stop_details = _response_stop(response)
            warn_abnormal_finish(stop_reason, model=model)
            # The refusal/truncation policy is applied by the caller
            # (``apply_stop_reason``), as for every other provider.
            if tool_calls and stop_reason == "end_turn":
                stop_reason = "tool_use"
            return LLMResult(
                text=getattr(response, "text", None) or None,
                tool_calls=tool_calls,
                stop_reason=stop_reason,
                stop_details=stop_details,
                tokens_used=usage.total,
                usage=usage,
                native=True,
                raw=response,
            )
        except Exception as e:
            logger.error(f"Gemini structured generation error: {describe_exception(e)}")
            raise map_gemini_exception(e) from e

    @staticmethod
    def _extract_tool_calls(response: Any) -> list[ToolCall]:
        """Pull function calls out of the first candidate, if any."""
        calls: list[ToolCall] = []
        for idx, fc in enumerate(getattr(response, "function_calls", None) or []):
            calls.append(
                ToolCall(
                    id=getattr(fc, "id", None) or f"call_{idx}",
                    name=fc.name,
                    arguments=dict(fc.args or {}),
                )
            )
        return calls

    @get_circuit_breaker("gemini_provider")
    async def generate_stream(
        self, prompt: str, model: str, **kwargs: Any
    ) -> AsyncIterator[tuple[str, int]]:
        """Yield ``(chunk_text, tokens_so_far)`` tuples for a streamed reply.

        A last one without text follows when the count grew after the last text.
        """
        client = self._ensure_client()
        try:
            stream = await client.aio.models.generate_content_stream(
                model=model,
                contents=prompt,
                config=self._config(**_call_options(kwargs)),
            )
            total = told = 0
            metered = Usage()
            try:
                async for chunk in stream:
                    restart_dependency_timeout()
                    text = getattr(chunk, "text", None) or ""
                    # Every chunk carries the cumulative metadata so far; the
                    # last one is the billed figure.
                    chunk_usage = usage_from_gemini(chunk)
                    if not chunk_usage.is_empty:
                        metered = chunk_usage
                        total = chunk_usage.total
                    if text:
                        yield text, (told := total)
                    stop_reason, stop_details = _response_stop(chunk)
                    if stop_reason == STOP_REFUSAL and not kwargs.get("allow_refusal"):
                        raise_for_refusal(stop_reason, stop_details, model=model)
                    if stop_reason == STOP_MAX_TOKENS:
                        logger.warning(
                            "llm_response_truncated",
                            extra={"model": model, "stop_reason": stop_reason},
                        )
                    warn_abnormal_finish(stop_reason, model=model)
                if total != told:
                    yield "", total
            finally:
                # Once per call, also when the stream ends in a refusal or an
                # error: what was metered up to there was billed.
                self._record_usage(kwargs, metered)
        except LLMRefusalError:
            raise
        except Exception as e:
            logger.error(f"Gemini streaming error: {describe_exception(e)}")
            raise map_gemini_exception(e, action="streaming") from e
