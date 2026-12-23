"""Service-level message API: one turn of a real conversation.

:func:`baselith.core.services.llm.structured.generate_structured` takes a *prompt*. An
agentic loop does not have one — it has a history, and flattening that history
into a prompt on every iteration is precisely the defect this path exists to
remove (tool-call correlation, ``is_error`` and thinking blocks are lost, and
the rebuilt prefix defeats the prompt cache).

Two modes, chosen per request:

* **Native messages** — the provider advertises ``supports_messages`` and
  native tools are enabled. The history goes to ``provider.generate_messages``
  as-is, and the turn is accounted for exactly like a structured one.
* **Degraded** — anything else. The history is rendered as a transcript by
  :func:`baselith.core.services.llm.messages.render_as_prompt` and handed to the
  existing structured path, which brings its own span, retry and accounting.
  The conversation still reaches the model; only the structure is lost.

Kept out of ``service.py`` (module size cap), like ``structured`` and
``_streaming``; ``LLMService.generate_messages`` is the public entry point.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, cast

from baselith.core.lifecycle.deterministic import get_llm_override_kwargs
from baselith.core.models.pricing import qualified_model_id
from baselith.core.observability import get_tracer
from baselith.core.observability.genai_semconv import provider_attributes
from baselith.core.observability.logging import get_logger
from baselith.core.resilience import retry
from baselith.core.services.llm._accounting import account_turn, record_usage_cost
from baselith.core.services.llm._deadline import await_within_deadline
from baselith.core.services.llm._message_stream import can_stream_turn, stream_attempt
from baselith.core.services.llm._provider_call import in_provider_slot
from baselith.core.services.llm._telemetry import (
    gen_ai_provider_for,
    report_tokens_to_middleware,
)
from baselith.core.services.llm.cost_control import estimate_tokens_async
from baselith.core.services.llm.deferred_tools import offered_tools, tools_for_turn
from baselith.core.services.llm.errors import (
    RETRYABLE_ERRORS,
    LLMRefusalError,
    is_retryable,
    retry_after_from_exception,
    safe_error_text,
)
from baselith.core.services.llm.exceptions import (
    LLMProviderError,
    RateLimitError,
    StreamInterruptedError,
)
from baselith.core.services.llm.messages import (
    Message,
    ToolResultBlock,
    ToolUseBlock,
    render_as_prompt,
    render_for_completion,
)
from baselith.core.services.llm.model_capabilities import configured_max_tokens
from baselith.core.services.llm.rate_limit import acquire_llm_call_slot
from baselith.core.services.llm.stop_reasons import STOP_REFUSAL, apply_stop_reason
from baselith.core.services.llm.thinking import resolve_effort
from baselith.core.services.llm.tool_calling import (
    LLMResult,
    LLMToolSpec,
    ResponseFormat,
    ToolChoice,
)
from baselith.core.services.llm.usage import Usage

if TYPE_CHECKING:  # pragma: no cover - typing only
    from baselith.core.services.llm.interfaces import MessageCapableProvider
    from baselith.core.services.llm.service import LLMService

logger = get_logger(__name__)

__all__ = ["generate_messages", "supports_message_api"]

#: Same eligibility as every other path: transient classes retry, client
#: errors and refusals do not.
_RETRYABLE = RETRYABLE_ERRORS


def supports_message_api(service: LLMService, *, tool_use: bool = False) -> bool:
    """Whether *service* will send a real message list for this configuration.

    Both halves matter: a provider that cannot receive messages obviously
    degrades, but so does one whose native tool API is switched off — the
    coercion fallback speaks prompts, and pretending otherwise would send a
    tool-calling conversation to a path that cannot answer one.

    The switch exists per provider too: a vLLM server started without a tool
    parser (``LLM_VLLM_NATIVE_TOOLS=false``) still speaks the message API but
    answers a request carrying ``tools``/``tool_choice`` with HTTP 400. A turn
    that involves tools therefore degrades on such a provider, exactly as
    ``generate_structured`` already sends it to prompt coercion.

    Args:
        service: The owning :class:`LLMService`.
        tool_use: Whether the turn offers tools or its history carries tool
            calls/results. Only *offered* tools are what a parserless server
            rejects (``tool_choice="auto"`` is an HTTP 400 there); a turn whose
            history alone carries tool blocks is degraded too, conservatively,
            so the primary's transcript never depends on the server's chat
            template rendering tool turns. Fallback-chain stages are filtered
            on offered tools only (``fallback_runtime``).
    """
    if not getattr(service.config, "enable_native_tools", False):
        return False
    if not getattr(service.provider, "supports_messages", False):
        return False
    # Message-capable providers declare the flag; one that does not is
    # assumed native, which is what the message API meant before the flag.
    if tool_use and getattr(service.provider, "supports_native_tools", True) is False:
        return False
    return True


def _involves_tools(messages: list[Message], tools: list[LLMToolSpec] | None) -> bool:
    """Whether a turn needs the provider's native tool API to go as messages."""
    if tools:
        return True
    return any(
        isinstance(block, ToolUseBlock | ToolResultBlock)
        for message in messages
        for block in getattr(message, "content", ())
    )


@retry(
    max_attempts=3,
    base_delay=1.0,
    max_delay=30.0,
    retryable_exceptions=_RETRYABLE,
)
async def _messages_with_retry(
    service: LLMService,
    messages: list[Message],
    model: str,
    **kwargs: Any,
) -> LLMResult:
    """Call the provider's message API with rate-limit retry.

    Mirrors ``structured._native_with_retry``: only transient failures retry;
    everything else fails fast and feeds the provider circuit breaker.
    """
    # Narrowed by ``supports_message_api`` at the only call site: the message
    # API is an optional capability (:class:`MessageCapableProvider`), so the
    # base provider protocol does not declare it.
    provider = cast("MessageCapableProvider", service.provider)
    # Popped, never forwarded: it is the caller's callback, not a provider
    # parameter. Streaming is decided per stage (fallback clones included).
    on_text = kwargs.pop("on_text", None)
    kwargs["tools"] = tools_for_turn(provider, model, kwargs.get("tools"), messages)
    try:
        if on_text is not None and can_stream_turn(service, kwargs):
            return await stream_attempt(service, messages, model, on_text, **kwargs)
        # Bounded by the ambient LoopBudget's remaining wall-clock time.
        return await await_within_deadline(
            in_provider_slot(
                service, lambda: provider.generate_messages(messages, model, **kwargs)
            )
        )
    except StreamInterruptedError:
        # Text already reached the caller: never retried, never re-sent.
        raise
    except _RETRYABLE as e:
        logger.warning(
            "Transient provider failure (messages, %s), will retry: %s",
            type(e).__name__,
            e,
        )
        raise
    except Exception as e:
        if not is_retryable(e):
            raise
        logger.warning(f"Rate limit hit (messages), will retry: {e}")
        raise RateLimitError(str(e), retry_after=retry_after_from_exception(e)) from e


async def _degrade_to_prompt(
    service: LLMService,
    messages: list[Message],
    *,
    model: str,
    tools: list[LLMToolSpec] | None,
    tool_choice: ToolChoice | None,
    response_format: ResponseFormat | None,
    system: str | None,
    temperature: float | None,
    max_tokens: int | None,
    allow_refusal: bool,
    effort: str | None = None,
) -> LLMResult:
    """Send the conversation as a transcript through the structured path.

    The transcript carries a convergence nudge that the structured message
    shape does not need: a provider reading a flattened conversation has no
    ``tool_result`` block to tell it the work came back, and without the
    instruction it re-requests tool calls it has already been answered until
    the iteration cap. It is appended *here* rather than inside
    ``render_as_prompt``, which is also used to estimate input tokens — an
    instruction is not part of the conversation being measured.
    """
    from baselith.core.services.llm.structured import generate_structured

    logger.debug(
        "llm_messages_degraded_to_prompt",
        extra={"model": model, "provider": service.config.provider},
    )
    tools = offered_tools(tools, messages)
    transcript = render_for_completion(messages)
    return await generate_structured(
        service,
        transcript,
        model=model,
        tools=tools,
        tool_choice=tool_choice,
        response_format=response_format,
        system_prompt=system,
        temperature=temperature,
        max_tokens=max_tokens,
        allow_refusal=allow_refusal,
        effort=effort,
    )


async def generate_messages(
    service: LLMService,
    messages: list[Message],
    *,
    model: str | None = None,
    tools: list[LLMToolSpec] | None = None,
    tool_choice: ToolChoice | None = None,
    response_format: ResponseFormat | None = None,
    system: str | None = None,
    temperature: float | None = None,
    max_tokens: int | None = None,
    task_category: str | None = None,
    allow_refusal: bool = False,
    on_text: Callable[[str], None] | None = None,
    effort: str | None = None,
) -> LLMResult:
    """Generate one turn from a neutral conversation history.

    See :meth:`baselith.core.services.llm.service.LLMService.generate_messages` for the
    argument contract; this is its implementation.

    Args:
        service: The owning :class:`LLMService`.
        messages: Conversation so far, oldest first.
        model: Optional model override (config default when None).
        tools: Tools the model may call.
        tool_choice: Selection policy (defaults to auto when tools present).
        response_format: Optional structured-output constraint.
        system: System prompt — the stable, cacheable prefix.
        temperature: Optional sampling temperature.
        max_tokens: Optional output token cap.
        task_category: Optional cost-aware routing hint.
        allow_refusal: When True a refusal is returned on the result instead
            of raising ``LLMRefusalError``.
        on_text: Receives each text chunk as the provider streams it. Honoured
            only on the native message path of a provider with
            ``supports_streaming_tools`` (and ``LLM_STREAM_AGENT_TEXT`` on);
            every other path ignores it and returns the whole turn at once, so
            a caller must still handle a turn that never called it.
        effort: Optional extended-thinking tier (off/low/medium/high/xhigh/
            max). Resolved exactly like ``generate_response``: explicit wins,
            else derived from ``task_category`` when ``thinking_enabled`` is
            set. Sent to the provider as an ``effort`` kwarg — also on the
            degraded transcript path and to every fallback-chain stage;
            providers without a thinking API ignore it.

    Returns:
        LLMResult: text and/or structured tool calls with usage, and
        ``message`` when the provider built the assistant turn. Exactly one
        usage record is booked per call, streamed or not.

    Raises:
        LLMRefusalError: The model declined and ``allow_refusal`` is False.
        StreamInterruptedError: A stream failed after ``on_text`` had already
            delivered text (partial text on the exception).
    """
    from baselith.core.orchestration.limits import (
        BudgetExceededError as LoopBudgetExceededError,
    )
    from baselith.core.quotas.cost_enforcement import enforce_tenant_cost_budget
    from baselith.core.quotas.manager import CostBudgetExceededError

    resolved_model = service._resolve_model(model, task_category)
    max_tokens = configured_max_tokens(max_tokens, service.config)
    effort = resolve_effort(service.config, effort, task_category)
    if not supports_message_api(service, tool_use=_involves_tools(messages, tools)):
        return await _degrade_to_prompt(
            service,
            messages,
            model=resolved_model,
            tools=tools,
            tool_choice=tool_choice,
            response_format=response_format,
            system=system,
            temperature=temperature,
            max_tokens=max_tokens,
            allow_refusal=allow_refusal,
            effort=effort,
        )

    tracer = get_tracer("llm-service")
    span_attributes: dict[str, Any] = {
        "gen_ai.operation.name": "chat",
        **provider_attributes(gen_ai_provider_for(service.config)),
        "gen_ai.request.model": resolved_model,
        "gen_ai.baselith.native_tools": True,
        "gen_ai.baselith.message_api": True,
        "gen_ai.baselith.tool_count": len(tools) if tools else 0,
        "gen_ai.baselith.turns": len(messages),
        "gen_ai.baselith.structured": response_format is not None,
    }
    if effort is not None:
        span_attributes["gen_ai.baselith.thinking_effort"] = effort

    with tracer.start_span(
        f"chat {resolved_model}", attributes=span_attributes
    ) as span:
        # Gate on the ambient tenant's cumulative USD budget BEFORE any
        # provider spend (no-op unless tenant cost limits are configured;
        # fails open on store errors). The agent loop runs through here, so
        # without this gate the tenant cap was written by four paths and
        # enforced on two — an agentic deployment could never trip it.
        try:
            await enforce_tenant_cost_budget(model=resolved_model)
        except CostBudgetExceededError:
            span.set_attribute("gen_ai.baselith.error", "tenant_cost_budget_exceeded")
            raise
        # Opt-in client-side call throttle (RESILIENCE_LLM_RATE_*).
        await acquire_llm_call_slot(service.config.provider)

        # Estimated from the transcript: the pre-call middleware ledger only
        # needs a size, and the provider's metered split replaces it below.
        input_tokens = await estimate_tokens_async(
            render_as_prompt(messages), resolved_model
        )
        report_tokens_to_middleware(input_tokens, model="input")
        if service.cost_tracker:
            service.cost_tracker.track_tokens(input_tokens, model="input")

        extra: dict[str, Any] = {}
        if temperature is not None:
            extra["temperature"] = temperature
        if max_tokens is not None:
            extra["max_tokens"] = max_tokens
        if effort is not None:
            extra["effort"] = effort
        if allow_refusal:
            extra["allow_refusal"] = True
        # What the caller has been shown so far: the basis of the estimate
        # booked when the stream is cancelled or breaks mid-way.
        streamed: list[str] = []
        if on_text is not None:

            def _tap(chunk: str, _forward: Callable[[str], None] = on_text) -> None:
                streamed.append(chunk)
                _forward(chunk)

            extra["on_text"] = _tap
        # CORE_DETERMINISTIC_MODE pins sampling on the agent loop's path too,
        # not only on plain text generation.
        extra.update(get_llm_override_kwargs(service.config.provider))

        started = time.perf_counter()
        # Overwritten below by whichever stage answers; pre-seeded so the
        # refusal handler can attribute the turn without a NameError.
        serving_provider: str = service.config.provider
        serving_model = resolved_model
        try:
            # Through the fallback chain, never straight at the provider: with
            # LLM_FALLBACK_CHAIN configured, a provider failure falls through
            # to the next message-capable stage (open breakers are skipped and
            # budget/deadline errors stay fatal). Calling the provider directly
            # here would have silently dropped cross-provider failover the
            # moment an agent took the message path.
            from baselith.core.services.llm.fallback_runtime import (
                maybe_run_messages_with_fallback,
            )

            (
                raw_result,
                serving_provider,
                serving_model,
            ) = await maybe_run_messages_with_fallback(
                service,
                messages,
                resolved_model,
                tools=tools,
                system=system,
                tool_choice=tool_choice,
                response_format=response_format,
                **extra,
            )
            result = cast("LLMResult", raw_result)
            span.set_attribute("gen_ai.baselith.serving_provider", serving_provider)
            span.set_attribute("gen_ai.response.model", serving_model)
        except LLMRefusalError:
            # A refusal is generated, billed output: book the turn before the
            # error propagates, or the spend leaves no trace in any ledger.
            billing_model = qualified_model_id(serving_provider, serving_model)
            billed = account_turn(
                service,
                span,
                model=billing_model,
                result=LLMResult(stop_reason=STOP_REFUSAL, usage=Usage()),
                input_tokens=input_tokens,
                started=started,
                provider=serving_provider,
            )
            await record_usage_cost(billing_model, billed)
            raise
        except (StreamInterruptedError, asyncio.CancelledError) as interrupted:
            # Generated, billed output the caller already saw: book an
            # estimate of it exactly once, or a broken or abandoned stream
            # (a client that opens many and cancels) leaves no trace in any
            # ledger and escapes the budget.
            span.set_attribute(
                "gen_ai.baselith.error",
                "cancelled"
                if isinstance(interrupted, asyncio.CancelledError)
                else "stream_interrupted",
            )
            partial = "".join(streamed)
            billing_model = qualified_model_id(serving_provider, serving_model)
            billed = account_turn(
                service,
                span,
                model=billing_model,
                result=LLMResult(
                    text=partial or None,
                    stop_reason="error",
                    tokens_used=input_tokens
                    + await estimate_tokens_async(partial, serving_model),
                ),
                input_tokens=input_tokens,
                started=started,
                provider=serving_provider,
            )
            await record_usage_cost(billing_model, billed)
            raise
        except (LoopBudgetExceededError, RateLimitError):
            span.set_attribute("gen_ai.baselith.error", "budget_or_rate_limit")
            raise
        except LLMProviderError:
            raise
        except Exception as e:
            # A streamed turn's failure text is never echoed: an upstream body
            # may quote the prompt or a credential (type and status only).
            detail = safe_error_text(e) if on_text is not None else str(e)
            span.set_attribute("gen_ai.baselith.error", detail)
            logger.error(f"Message generation failed: {detail}")
            raise LLMProviderError(f"Message generation failed: {detail}") from None

        # The model that answered, provider-namespaced when local.
        billing_model = qualified_model_id(serving_provider, serving_model)
        billed = account_turn(
            service,
            span,
            model=billing_model,
            result=result,
            input_tokens=input_tokens,
            started=started,
            provider=serving_provider,
        )
        # Book the cost on the tenant's cumulative ledger, exactly as the text,
        # streaming and structured paths do. ``account_turn`` deliberately
        # stops at the per-request ledgers (middleware, metrics, LoopBudget)
        # and hands back the billed split for this. Missing it here would make
        # the flagship agent loop invisible to the tenant's cumulative spend:
        # unmetered cost, and a cost cap that silently never fires. Priced
        # independently of the LoopBudget charge, which returns 0 outside an
        # orchestrated request — background jobs meter too. Never raises.
        #
        # Only the native branch books here: the degraded branch returns
        # through ``generate_structured``, which books it already, so booking
        # again would double-charge the tenant.
        await record_usage_cost(billing_model, billed)
        # Stop-reason policy last: the call is accounted for either way.
        return apply_stop_reason(
            result, model=resolved_model, allow_refusal=allow_refusal
        )
