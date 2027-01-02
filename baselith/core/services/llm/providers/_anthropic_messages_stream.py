"""Streamed message-API turn for the Anthropic provider.

The buffered turn (:mod:`._anthropic_messages`) waits for the whole reply; this
one reads the same request as a stream and hands every text delta to the caller
the moment it arrives, which is what lets a typed agent on Anthropic write its
answer out token by token instead of all at once at the end (OpenAI and vLLM
already did).

What stays identical to the buffered turn, by construction:

* the request: :func:`._anthropic_messages._build_create_kwargs` builds both, so
  the prompt prefix, its cache breakpoints and the tool block are the same;
* the result: :func:`._anthropic_messages.result_from_turn` builds both, so text,
  tool calls, usage, stop reason and the replayable assistant ``message`` match;
* ``pause_turn`` continuation: a paused turn is resumed with its partial content
  appended, up to the same bound, and the text keeps flowing across the seam.

What is specific to a stream:

* **Tool calls are never streamed.** Their arguments arrive as partial JSON; the
  parsed calls surface only on the final result, built from the SDK's accumulated
  message.
* **Failures.** An error before any text is a provider error like a buffered
  one. After text reached the caller the consumer decides what to do: the layer
  above turns it into ``StreamInterruptedError`` and never restarts the turn.
* **Structured output** (``response_format``) needs the whole reply to validate,
  so ``can_stream_turn`` keeps it on the buffered path; it is rejected here too.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import TYPE_CHECKING, Any

from baselith.core.observability.logging import get_logger
from baselith.core.resilience.dependency_timeout import restart_dependency_timeout
from baselith.core.services.llm.errors import map_provider_exception
from baselith.core.services.llm.exceptions import describe_exception
from baselith.core.services.llm.messages import Message
from baselith.core.services.llm.providers._anthropic_messages import (
    _build_create_kwargs,
    result_from_turn,
)
from baselith.core.services.llm.providers._anthropic_response import require_complete
from baselith.core.services.llm.providers._anthropic_streaming import _content_delta
from baselith.core.services.llm.stop_reasons import (
    MAX_PAUSE_TURN_CONTINUATIONS,
    is_paused,
)
from baselith.core.services.llm.tool_calling import LLMToolSpec, ToolChoice
from baselith.core.services.llm.usage import Usage, reported_model

if TYPE_CHECKING:  # pragma: no cover - typing only
    from baselith.core.services.llm.providers.anthropic_provider import (
        AnthropicProvider,
    )

logger = get_logger(__name__)

__all__ = ["stream_messages"]


async def stream_messages(
    provider: AnthropicProvider,
    messages: list[Message],
    model: str,
    *,
    tools: list[LLMToolSpec] | None = None,
    system: str | None = None,
    **kwargs: Any,
) -> AsyncIterator[Any]:
    """Stream one turn of the Anthropic Messages API from a neutral history.

    Args:
        provider: The owning :class:`AnthropicProvider`.
        messages: Conversation so far, oldest first.
        model: Model name.
        tools: Tools the model may call (delivered whole, never streamed).
        system: System prompt; carries the prompt-cache breakpoint.
        **kwargs: ``tool_choice`` and the same surface as ``generate_messages``.

    Yields:
        ``TextDelta`` per text chunk, then one ``StreamEnd`` whose result is
        what the buffered turn would have returned.
    """
    # Lazy: stream_events imports the service layer (avoid import cycle).
    from baselith.core.services.llm.stream_events import StreamEnd, TextDelta

    tool_choice: ToolChoice | None = kwargs.pop("tool_choice", None)
    if kwargs.pop("response_format", None) is not None:
        raise ValueError("a structured-output turn cannot be streamed")
    try:
        create_kwargs = _build_create_kwargs(
            model,
            messages,
            tools=tools,
            tool_choice=tool_choice,
            response_format=None,
            system=system,
            kwargs=kwargs,
        )
        api, extra = provider._messages_api(kwargs)
        wire = list(create_kwargs["messages"])
        blocks: list[Any] = []
        usage = Usage()
        response: Any = None
        paused: Any = None

        for turn in range(MAX_PAUSE_TURN_CONTINUATIONS + 1):
            try:
                async with api.stream(
                    **{**create_kwargs, "messages": wire}, **extra
                ) as stream:
                    async for event in stream:
                        restart_dependency_timeout()
                        delta = _content_delta(event)
                        if delta is not None and delta[0] == "text" and delta[2]:
                            yield TextDelta(delta[2])
                    response = require_complete(await stream.get_final_message())
            except Exception as exc:
                if turn == 0:
                    raise
                # Completed turns were billed and their text already reached the
                # caller: finish with what exists, marked unfinished.
                logger.warning(
                    "anthropic_pause_turn_continuation_failed",
                    extra={
                        "model": model,
                        "turn": turn,
                        "error": describe_exception(exc),
                    },
                )
                response = paused
                break
            turn_blocks = list(response.content or [])
            blocks.extend(turn_blocks)
            usage = usage.merge(
                Usage.from_anthropic(
                    getattr(response, "usage", None), model=reported_model(response)
                )
            )
            if not is_paused(getattr(response, "stop_reason", None)):
                break
            paused = response
            wire = [*wire, {"role": "assistant", "content": turn_blocks}]
        else:
            logger.warning(
                "anthropic_pause_turn_budget_exhausted",
                extra={"model": model, "continuations": MAX_PAUSE_TURN_CONTINUATIONS},
            )

        yield StreamEnd(
            result_from_turn(
                provider, messages, response, blocks, usage, kwargs=kwargs, model=model
            )
        )
    except Exception as e:
        logger.error(f"Anthropic message streaming error: {describe_exception(e)}")
        raise map_provider_exception(e, provider="Anthropic", action="streaming") from e
