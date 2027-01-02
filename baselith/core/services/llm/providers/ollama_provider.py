"""
Ollama local LLM provider implementation.

This module enables integration with locally running LLMs via Ollama.
It supports the standard chat interface and automatic server host discovery.
"""

import os
from collections.abc import AsyncIterator
from typing import Any

import httpx

from baselith.core.observability.logging import get_logger

try:
    import ollama
except ImportError:
    ollama = None  # type: ignore[assignment]

from baselith.core.resilience.circuit_breaker import get_circuit_breaker
from baselith.core.resilience.dependency_timeout import restart_dependency_timeout
from baselith.core.services.llm._closing import closing_stream
from baselith.core.services.llm.cost_control import estimate_tokens
from baselith.core.services.llm.errors import map_provider_exception
from baselith.core.services.llm.exceptions import LLMProviderError, describe_exception
from baselith.core.services.llm.providers._ollama_request import (
    chat_messages,
    chat_options,
    usage_from_ollama,
)
from baselith.core.services.llm.tool_calling import (
    LLMResult,
    LLMToolSpec,
    ResponseFormat,
    ToolCall,
    ToolChoice,
)
from baselith.core.services.llm.usage import publish_model, publish_usage

logger = get_logger(__name__)

_BREAKER = "ollama_provider"


def _to_ollama_tools(tools: list[LLMToolSpec]) -> list[dict[str, Any]]:
    """Map neutral tool specs to Ollama ``tools`` (function) entries.

    Ollama follows OpenAI's function-tool shape.
    """
    return [
        {
            "type": "function",
            "function": {
                "name": spec.name,
                "description": spec.description,
                "parameters": spec.parameters or {"type": "object"},
            },
        }
        for spec in tools
    ]


class OllamaProvider:
    """
    Asynchronous Ollama API provider.

    Interfaces with the Ollama service using its official Python client.
    Handles version-specific differences in client initialization and response formats.
    """

    # Ollama's chat API accepts ``tools`` and returns ``message.tool_calls``.
    # Forced tool_choice isn't supported upstream, so forcing is best-effort.
    supports_native_tools: bool = True

    def __init__(
        self,
        api_base: str | None = None,
        *,
        request_timeout: float | None = None,
        connect_timeout: float | None = None,
    ):
        """
        Initialize the Ollama provider.

        Args:
            api_base: Overriding base URL for the Ollama server.
                      If omitted, it resolves via framework services config.
            request_timeout: Per-request deadline in seconds. The config the
                      service was built with sets it; omitted, the framework
                      default applies.
            connect_timeout: TCP connect deadline in seconds, same fallback.
        """
        from baselith.core.config.services import get_llm_config
        from baselith.core.services.llm.runtime import api_base_for

        llm_config = get_llm_config()
        # ``api_base_for``, not the raw ``api_base``: that field holds the
        # *default* provider's endpoint, so falling back to it would send a
        # policy-routed Ollama call to, say, an OpenAI-compatible gateway —
        # which answers nothing on ``/api/chat`` and stalls until the read
        # timeout. Resolving through the shared rule keeps this provider
        # pointed at an Ollama endpoint or at its own SDK default.
        self.api_base = api_base or api_base_for(llm_config, "ollama")
        # Explicit deadline: without it the underlying httpx client waits
        # forever on a hung local server, pinning the calling worker.
        # The service's own config wins: a policy-pinned slow local model
        # used to be cut off at the process-wide default however long its
        # own config allowed.
        self._timeout = httpx.Timeout(
            request_timeout
            if request_timeout is not None
            else llm_config.request_timeout,
            connect=connect_timeout
            if connect_timeout is not None
            else llm_config.connect_timeout,
        )
        self.client: Any = None

    def _endpoint(self) -> str:
        """The server this provider talks to, for error messages.

        A wrong base URL is the failure mode operators actually hit — a policy
        switch used to hand this provider whatever ``LLM_API_BASE`` held, and a
        timeout against the wrong host reads exactly like a slow model. Naming
        the endpoint in the error is what tells those two apart.
        """
        return self.api_base or "the default local Ollama endpoint"

    def _ensure_client(self) -> Any:
        """
        Lazily initialize the Ollama AsyncClient.

        Supports fallback for older versions that rely on OLLAMA_HOST environment variables.

        Returns:
            The initialized Ollama AsyncClient instance.
        """
        if self.client is not None:
            return self.client

        if self.api_base:
            try:
                self.client = ollama.AsyncClient(
                    host=self.api_base, timeout=self._timeout
                )
                logger.info(f"Initialized Ollama provider with base: {self.api_base}")
            except AttributeError:
                # Fallback for older client versions that don't support explicit host injection via constructor.
                os.environ["OLLAMA_HOST"] = self.api_base
                logger.info(f"Set OLLAMA_HOST environment variable: {self.api_base}")
                self.client = ollama.AsyncClient(timeout=self._timeout)
        else:
            self.client = ollama.AsyncClient(timeout=self._timeout)
            logger.info("Initialized Ollama provider with default local settings")

        return self.client

    async def close(self) -> None:
        """
        Close the Ollama async client.
        """
        if self.client is not None:
            try:
                if hasattr(self.client, "close") and callable(self.client.close):
                    await self.client.close()
                self.client = None
                logger.info("Closed Ollama provider client")
            except Exception as e:
                logger.warning(f"Error closing Ollama client: {e}")

    def _record_usage(self, kwargs: dict[str, Any], response: Any) -> None:
        """Publish the reply's token counts to the caller's sink, if any."""
        publish_usage(kwargs, usage_from_ollama(response))

    def _failure(self, exc: Exception, action: str = "") -> LLMProviderError:
        """*exc* in the shared error classes, naming the server that was called."""
        return map_provider_exception(
            exc, provider="Ollama", action=action, endpoint=self._endpoint()
        )

    @get_circuit_breaker(_BREAKER)
    async def generate(
        self, prompt: str, model: str, json_mode: bool = False, **kwargs: Any
    ) -> tuple[str, int]:
        """
        Send a chat completion request to the local Ollama instance.

        Args:
            prompt: User message content.
            model: Name of the local model (e.g., 'llama3').
            json_mode: If True, instructs Ollama to format output as JSON.
            **kwargs: ``system``, ``temperature``, ``max_tokens``, ``top_p``,
                ``seed`` and ``usage_sink``.

        Returns:
            tuple[str, int]: Response text and combined token count.

        Raises:
            LLMProviderError: The call failed. The subclass says whether the
                server was unreachable, refused the request or broke.
        """
        client = self._ensure_client()
        if not client:
            raise LLMProviderError(
                "Ollama client library not available or failed to initialize"
            )

        try:
            request_kwargs = chat_options(kwargs)
            if json_mode:
                request_kwargs["format"] = "json"

            # Execute the asynchronous chat request.
            response = await client.chat(
                model=model,
                messages=chat_messages(prompt, kwargs.get("system")),
                **request_kwargs,
            )
            self._record_usage(kwargs, response)

            # Robust content and token extraction as Ollama schema can vary by version.
            content = self._extract_content(response)
            tokens_used = self._extract_tokens(response, prompt, content)

            return content, tokens_used

        except Exception as e:
            logger.error(f"Ollama generation error: {describe_exception(e)}")
            raise self._failure(e) from e

    @get_circuit_breaker(_BREAKER)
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
        """
        Generate using Ollama's native tool-calling / structured-output support.

        Tools map to the ``tools`` argument; ``response_format`` maps to the
        ``format`` argument (a JSON Schema, which recent Ollama enforces).
        ``message.tool_calls`` are parsed into :class:`ToolCall` (Ollama already
        returns arguments as a dict; call ids are synthesized since Ollama does
        not assign them). Forced ``tool_choice`` is best-effort: ``none`` omits
        tools, other modes simply expose the tools and let the model decide.

        Args:
            prompt: User turn.
            model: Local model name.
            tools: Tools the model may call.
            tool_choice: Selection policy (best-effort; see above).
            response_format: Optional structured-output constraint.
            **kwargs: As for :meth:`generate`.

        Returns:
            LLMResult: text and/or structured tool calls with token usage.
        """
        client = self._ensure_client()
        if not client:
            raise LLMProviderError(
                "Ollama client library not available or failed to initialize"
            )

        try:
            request_kwargs: dict[str, Any] = {
                "model": model,
                "messages": chat_messages(prompt, kwargs.get("system")),
                **chat_options(kwargs),
            }
            expose_tools = tools and not (
                tool_choice is not None and tool_choice.mode == "none"
            )
            if expose_tools:
                request_kwargs["tools"] = _to_ollama_tools(tools or [])
            if response_format is not None:
                # Recent Ollama accepts a JSON Schema for `format` to enforce
                # structured output; older versions treat any truthy value as
                # JSON mode.
                request_kwargs["format"] = response_format.schema

            response = await client.chat(**request_kwargs)
            self._record_usage(kwargs, response)

            content = self._extract_content(response)
            tool_calls = self._extract_tool_calls(response)
            tokens_used = self._extract_tokens(response, prompt, content)

            return LLMResult(
                text=content or None,
                tool_calls=tool_calls,
                stop_reason="tool_use" if tool_calls else "stop",
                tokens_used=tokens_used,
                usage=usage_from_ollama(response),
                native=True,
                raw=response,
            )

        except Exception as e:
            logger.error(f"Ollama structured generation error: {describe_exception(e)}")
            raise self._failure(e) from e

    def _extract_tool_calls(self, response: Any) -> list[ToolCall]:
        """Parse Ollama tool calls, tolerating dict- and object-shaped schemas.

        Ollama does not assign call ids, so synthesize a stable one per index.
        """
        if isinstance(response, dict):
            message = response.get("message", {})
            raw_calls = (
                message.get("tool_calls", []) if isinstance(message, dict) else []
            )
        else:
            message = getattr(response, "message", None)
            raw_calls = getattr(message, "tool_calls", None) or []

        calls: list[ToolCall] = []
        for idx, call in enumerate(raw_calls):
            if isinstance(call, dict):
                function = call.get("function", {})
                name = function.get("name", "")
                arguments = function.get("arguments", {})
            else:
                function = getattr(call, "function", None)
                name = getattr(function, "name", "")
                arguments = getattr(function, "arguments", {})
            if not name:
                continue
            calls.append(
                ToolCall(
                    id=f"ollama-call-{idx}",
                    name=name,
                    arguments=dict(arguments) if arguments else {},
                )
            )
        return calls

    @get_circuit_breaker(_BREAKER)
    async def generate_stream(
        self, prompt: str, model: str, **kwargs: Any
    ) -> AsyncIterator[tuple[str, int]]:
        """
        Request a streaming completion from the local Ollama instance.

        Args:
            prompt: User message content.
            model: Target local model name.
            **kwargs: As for :meth:`generate`.

        Yields:
            tuple[str, int]: Chunks of text and current estimation of total
            tokens; the last one, without text, carries the server's count.
        """
        client = self._ensure_client()
        if not client:
            raise LLMProviderError("Ollama client not initialized")

        try:
            stream = await client.chat(
                model=model,
                messages=chat_messages(prompt, kwargs.get("system")),
                stream=True,
                **chat_options(kwargs),
            )

            # Estimate prompt tokens once; accumulate per-delta instead of
            # re-tokenizing the full accumulated text on every chunk.
            tokens = estimate_tokens(prompt)
            # A delta's whitespace IS text: " world" and "\n\n" carry the
            # word and paragraph breaks. Only the leading blank before the
            # first word is dropped, as the OpenAI-compatible stream does.
            started = False
            async with closing_stream(stream):
                async for chunk in stream:
                    # Also when it only carries the model's reasoning.
                    restart_dependency_timeout()
                    content = self._extract_content(chunk, strip=False)
                    if not started:
                        content = content.lstrip()
                        started = bool(content)
                    if content:
                        tokens += estimate_tokens(content)
                        yield content, tokens
                    publish_model(kwargs, chunk)
                    usage = usage_from_ollama(chunk)
                    if not usage.is_empty:  # only the last chunk has counts
                        self._record_usage(kwargs, chunk)
                        yield "", usage.total

        except Exception as e:
            logger.error(f"Ollama streaming error: {describe_exception(e)}")
            raise self._failure(e, "streaming") from e

    def _extract_content(self, response: Any, *, strip: bool = True) -> str:
        """
        Normalize and extract reasoning content from different Ollama response schemas.

        Args:
            response: Raw dictionary or object response from Ollama.
            strip: Trim surrounding whitespace — right for a whole reply, wrong
                for a streamed delta, whose spaces separate it from the next.

        Returns:
            str: The text content, stripped unless ``strip`` is false.
        """
        if isinstance(response, dict):
            text = str(response.get("message", {}).get("content", ""))
        elif hasattr(response, "message"):
            if not hasattr(response.message, "content"):
                return str(response.message)
            text = str(response.message.content)
        else:
            return str(response)
        return text.strip() if strip else text

    def _extract_tokens(self, response: Any, prompt: str, content: str) -> int:
        """
        Calculate token usage from response metadata with estimation fallback.

        Args:
            response: Raw Ollama response.
            prompt: Original request text.
            content: Generated response text.

        Returns:
            int: combined token count.
        """
        if isinstance(response, dict):
            eval_count = response.get("eval_count", 0)
            prompt_eval = response.get("prompt_eval_count", 0)
            if eval_count > 0 or prompt_eval > 0:
                return int(eval_count + prompt_eval)
        elif hasattr(response, "eval_count") or hasattr(response, "prompt_eval_count"):
            eval_count = getattr(response, "eval_count", 0) or 0
            prompt_eval = getattr(response, "prompt_eval_count", 0) or 0
            if eval_count > 0 or prompt_eval > 0:
                return int(eval_count + prompt_eval)

        # Heuristic fallback if server does not provide usage stats.
        return estimate_tokens(prompt) + estimate_tokens(content)
