"""OpenAI provider speaking the Responses API instead of Chat Completions.

Selected by ``LLM_OPENAI_API=responses``; the default (``chat``) never imports
this module. It is the same provider as far as the rest of the stack can tell:
the same name (``openai``), the same API key and base URL handling, the same
circuit breaker (``openai_provider``, so a fallback chain that skips an open
``openai`` stage still sees it) and the same neutral errors. Only the wire API
changes.

What is different on the wire, and why it is built this way:

* **Stateless.** Every call sends ``store=false`` and never a
  ``previous_response_id``. Provider-side state does not survive a fallback
  stage and would keep tenant prompts at OpenAI for 30 days; the neutral
  history already carries everything a turn needs.
* **Reasoning is replayed verbatim.** A reasoning model's tool loop only
  works if the reasoning items it returned come back with the tool results.
  Each response's complete ``output`` list is kept in one carrier
  :class:`~baselith.core.services.llm._message_types.ThinkingBlock` and sent
  back as it was received (see :mod:`._openai_responses_input`).
* **The per-call ``effort`` hint reaches OpenAI here** as ``reasoning.effort``;
  Chat Completions ignores it by design.
* **Streaming is text only.** :meth:`generate_stream` streams text deltas.
  Streaming a turn that carries tools (:meth:`generate_messages_stream`) is not
  implemented, ``supports_streaming_tools`` is False, and agent turns run
  buffered: the whole answer is delivered at the end of the turn.

The base class is reused for the key, the client, ``close`` and usage
publication. Every public call is overridden here; ``generate_image`` is not,
because images are a different endpoint.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

from baselith.core.observability.logging import get_logger
from baselith.core.resilience.circuit_breaker import get_circuit_breaker
from baselith.core.services.llm._message_mapping import render_as_prompt
from baselith.core.services.llm.errors import LLMRefusalError, map_provider_exception
from baselith.core.services.llm.exceptions import describe_exception
from baselith.core.services.llm.messages import Message
from baselith.core.services.llm.providers._openai_responses_input import (
    to_responses_input,
)
from baselith.core.services.llm.providers._openai_responses_request import (
    build_request,
)
from baselith.core.services.llm.providers._openai_responses_result import (
    result_from_response,
)
from baselith.core.services.llm.providers._openai_responses_stream import stream_text
from baselith.core.services.llm.providers.openai_provider import OpenAIProvider
from baselith.core.services.llm.stop_reasons import (
    TRUNCATION_STOP_REASONS,
    raise_for_refusal,
)
from baselith.core.services.llm.tool_calling import (
    LLMResult,
    LLMToolSpec,
    ResponseFormat,
    ToolChoice,
)

logger = get_logger(__name__)

__all__ = ["OpenAIResponsesProvider"]

#: The breaker the chat provider uses. The fallback chain looks a stage's
#: breaker up by ``f"{provider}_provider"`` for provider ``openai``, so a
#: breaker of another name would make "skip an open stage" blind to this one.
_BREAKER = "openai_provider"

#: Appended to a JSON-mode request that never mentions JSON: the API refuses
#: ``json_object`` output when the input does not ask for it.
_JSON_HINT = "\nOutput MUST be a valid JSON object."


class OpenAIResponsesProvider(OpenAIProvider):
    """Asynchronous OpenAI provider over the Responses API (stateless)."""

    supports_native_tools: bool = True
    supports_messages: bool = True
    #: Text streams; a streamed turn carrying tools is not implemented.
    supports_streaming_tools: bool = False

    async def _create(
        self,
        items: list[dict[str, Any]],
        model: str,
        *,
        instructions: str | None,
        tools: list[LLMToolSpec] | None = None,
        tool_choice: ToolChoice | None = None,
        response_format: ResponseFormat | None = None,
        json_mode: bool = False,
        kwargs: dict[str, Any],
        fallback_prompt: str,
    ) -> LLMResult:
        """Send one ``responses.create`` call and read the reply.

        Args:
            items: The ``input`` items.
            model: Target model id.
            instructions: System prompt.
            tools: Tools the model may call.
            tool_choice: Selection policy.
            response_format: Structured-output constraint.
            json_mode: Request a JSON object.
            kwargs: Caller kwargs.
            fallback_prompt: Prompt text for the no-usage token estimate.

        Returns:
            LLMResult: The reply; usage is published to a caller's sink.
        """
        request = build_request(
            items,
            model,
            instructions=instructions,
            tools=tools,
            tool_choice=tool_choice,
            response_format=response_format,
            json_mode=json_mode,
            kwargs=kwargs,
            default_effort=self._reasoning_effort,
        )
        response = await self._ensure_client().responses.create(**request)
        result = result_from_response(
            response, model=model, fallback_prompt=fallback_prompt
        )
        self._record_usage(kwargs, result.usage)
        return result

    @get_circuit_breaker(_BREAKER)
    async def generate(
        self, prompt: str, model: str, json_mode: bool = False, **kwargs: Any
    ) -> tuple[str, int]:
        """Execute one plain text request.

        Args:
            prompt: User message content.
            model: Model id.
            json_mode: Request a JSON object response.
            **kwargs: ``system``, ``temperature``, ``max_tokens``, ``effort``,
                ``allow_refusal``, ``usage_sink``, ``extra_body``.

        Returns:
            tuple[str, int]: The response text and the total tokens used.

        Raises:
            LLMProviderError: The call failed, or the response ``failed``.
            LLMRefusalError: The model declined and ``allow_refusal`` is unset.
        """
        try:
            system = kwargs.get("system", "") or ""
            if json_mode and "json" not in f"{system} {prompt}".lower():
                system += _JSON_HINT
            result = await self._create(
                to_responses_input([Message.user(prompt)], model),
                model,
                instructions=system or None,
                json_mode=json_mode,
                kwargs=kwargs,
                fallback_prompt=prompt,
            )
            if not kwargs.get("allow_refusal", False):
                raise_for_refusal(result.stop_reason, result.stop_details, model=model)
            if result.stop_reason in TRUNCATION_STOP_REASONS:
                logger.warning(
                    "llm_response_truncated",
                    extra={"model": model, "stop_reason": result.stop_reason},
                )
            return result.text or "", result.tokens_used
        except LLMRefusalError:
            raise  # a billed, successful call the model declined; already logged
        except Exception as e:
            logger.error(
                f"{self.provider_label} generation error: {describe_exception(e)}"
            )
            raise map_provider_exception(e, provider=self.provider_label) from e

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
        """Generate with native function calling / structured output.

        Args:
            prompt: User turn.
            model: Model id.
            tools: Tools the model may call.
            tool_choice: Selection policy (auto when tools are given).
            response_format: Optional structured-output constraint.
            **kwargs: ``system``, ``temperature``, ``max_tokens``, ``effort``.

        Returns:
            LLMResult: text and/or tool calls, usage, and the replayable turn.
        """
        try:
            return await self._create(
                to_responses_input([Message.user(prompt)], model),
                model,
                instructions=kwargs.get("system") or None,
                tools=tools,
                tool_choice=tool_choice,
                response_format=response_format,
                kwargs=kwargs,
                fallback_prompt=prompt,
            )
        except Exception as e:
            logger.error(
                f"{self.provider_label} structured generation error: "
                f"{describe_exception(e)}"
            )
            raise map_provider_exception(e, provider=self.provider_label) from e

    @get_circuit_breaker(_BREAKER)
    async def generate_messages(
        self,
        messages: list[Message],
        model: str,
        *,
        tools: list[LLMToolSpec] | None = None,
        system: str | None = None,
        **kwargs: Any,
    ) -> LLMResult:
        """Generate one turn from a neutral message history.

        Args:
            messages: Conversation so far, oldest first.
            model: Model id.
            tools: Tools the model may call.
            system: System prompt, sent as ``instructions``.
            **kwargs: ``tool_choice``, ``response_format`` and the rest of the
                :meth:`generate_structured` surface.

        Returns:
            LLMResult: text and/or tool calls, usage, and ``message`` — the
            assistant turn, carrying the output items to replay next turn.
        """
        try:
            return await self._create(
                to_responses_input(messages, model),
                model,
                instructions=system or kwargs.get("system") or None,
                tools=tools,
                tool_choice=kwargs.pop("tool_choice", None),
                response_format=kwargs.pop("response_format", None),
                kwargs=kwargs,
                fallback_prompt=render_as_prompt(messages),
            )
        except Exception as e:
            logger.error(
                f"{self.provider_label} message generation error: "
                f"{describe_exception(e)}"
            )
            raise map_provider_exception(e, provider=self.provider_label) from e

    def generate_messages_stream(
        self,
        messages: list[Message],
        model: str,
        *,
        tools: list[LLMToolSpec] | None = None,
        system: str | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[Any]:
        """Not implemented: a streamed turn with tools is not available here.

        ``supports_streaming_tools`` is False, so the agent loop never calls
        this; its turns run through :meth:`generate_messages`.

        Raises:
            NotImplementedError: Always.
        """
        raise NotImplementedError(
            "Streaming a tool-carrying turn is not implemented for "
            "LLM_OPENAI_API=responses; use generate_messages (buffered) or "
            "LLM_OPENAI_API=chat"
        )

    @get_circuit_breaker(_BREAKER)
    async def generate_stream(
        self, prompt: str, model: str, **kwargs: Any
    ) -> AsyncIterator[tuple[str, int]]:
        """Stream a plain text completion.

        Args:
            prompt: User message content.
            model: Model id.
            **kwargs: Same surface as :meth:`generate`.

        Yields:
            tuple[str, int]: Text chunks with a running token estimate, then a
            final empty chunk carrying the exact billed total.
        """
        try:
            request = build_request(
                to_responses_input([Message.user(prompt)], model),
                model,
                instructions=kwargs.get("system") or None,
                tools=None,
                tool_choice=None,
                response_format=None,
                json_mode=False,
                kwargs=kwargs,
                default_effort=self._reasoning_effort,
            )
            async for chunk in stream_text(
                self._ensure_client(),
                request,
                prompt=prompt,
                model=model,
                allow_refusal=bool(kwargs.get("allow_refusal", False)),
                record_usage=lambda usage: self._record_usage(kwargs, usage),
            ):
                yield chunk
        except LLMRefusalError:
            raise
        except Exception as e:
            logger.error(
                f"{self.provider_label} streaming error: {describe_exception(e)}"
            )
            raise map_provider_exception(
                e, provider=self.provider_label, action="streaming"
            ) from e
