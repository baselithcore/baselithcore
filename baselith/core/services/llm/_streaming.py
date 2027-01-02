"""Streaming generation path for the LLM service.

Body of ``LLMService.generate_response_stream``, extracted (like
``structured.py``) to keep ``service.py`` under the module size cap. Same
accounting as the non-streaming path: token middleware reporting, ambient
LoopBudget charge at stream end, per-chunk deadline enforcement, and Gen AI
semconv metrics. A stream that ends early (closed, cancelled or broken) is
booked too: see :mod:`baselith.core.services.llm._stream_accounting`.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import TYPE_CHECKING, Any

from baselith.core.lifecycle.deterministic import get_llm_override_kwargs
from baselith.core.middleware.cost_control import (
    BudgetExceededError as MiddlewareBudgetExceededError,
)
from baselith.core.observability.genai_semconv import provider_attributes
from baselith.core.observability.logging import get_logger
from baselith.core.services.llm._closing import closing_stream
from baselith.core.services.llm._provider_call import provider_slot
from baselith.core.services.llm._stream_accounting import StreamMeter
from baselith.core.services.llm._stream_fallback import open_stream
from baselith.core.services.llm._telemetry import (
    gen_ai_provider_for,
    report_tokens_to_middleware,
)
from baselith.core.services.llm.cost_control import estimate_tokens_async
from baselith.core.services.llm.errors import (
    LLMContextOverflowError,
    neutral_error_text,
)
from baselith.core.services.llm.exceptions import (
    BudgetExceededError,
    LLMProviderError,
    describe_exception,
)
from baselith.core.services.llm.model_capabilities import configured_max_tokens
from baselith.core.services.llm.rate_limit import acquire_llm_call_slot

if TYPE_CHECKING:
    from baselith.core.services.llm.service import LLMService

logger = get_logger(__name__)


async def stream_response(
    service: LLMService,
    prompt: str,
    model: str | None = None,
    system_prompt: str | None = None,
    temperature: float | None = None,
    max_tokens: int | None = None,
    effort: str | None = None,
) -> AsyncIterator[str]:
    """Stream a response, with full budget/telemetry accounting.

    ``effort`` is the caller's extended-thinking tier (no category is known
    here, so nothing is derived); it reaches every stage's ``generate_stream``
    as an ``effort`` kwarg, which providers without a thinking API ignore.
    """
    from baselith.core.observability import get_tracer

    # Lazy: a module-level import of baselith.core.orchestration would be circular
    # (orchestration handlers import the LLM service).
    from baselith.core.orchestration.limits import (
        BudgetExceededError as LoopBudgetExceededError,
    )

    model = service._resolve_model(model)
    max_tokens = configured_max_tokens(max_tokens, service.config)
    tracer = get_tracer("llm-service")

    span_attributes: dict[str, Any] = {
        "gen_ai.operation.name": "chat",
        **provider_attributes(gen_ai_provider_for(service.config)),
        "gen_ai.request.model": model,
        "gen_ai.baselith.prompt_length": len(prompt),
        "gen_ai.baselith.streaming": True,
    }
    if effort is not None:
        span_attributes["gen_ai.baselith.thinking_effort"] = effort

    with tracer.start_span(f"chat {model}", attributes=span_attributes) as span:
        # Gate on the ambient tenant's cumulative USD budget before any
        # provider spend (no-op unless tenant cost limits are configured).
        from baselith.core.quotas.cost_enforcement import enforce_tenant_cost_budget

        await enforce_tenant_cost_budget(model=model)
        # Opt-in client-side call throttle (RESILIENCE_LLM_RATE_*): an open
        # stream is one call, the slot is taken once before it opens.
        await acquire_llm_call_slot(service.config.provider)

        # Track input tokens (large prompts encode off the event loop)
        stream_input_tokens = await estimate_tokens_async(prompt, model)
        report_tokens_to_middleware(stream_input_tokens, model="input_stream")
        if service.cost_tracker:
            service.cost_tracker.track_tokens(stream_input_tokens, model="input_stream")

        # Providers yield a CUMULATIVE count that already includes the prompt.
        # The meter starts from the prompt estimate booked above, which keeps
        # the prompt from being charged a second time on the first chunk.
        meter = StreamMeter(
            service,
            model=model,
            prompt=prompt,
            prompt_tokens=stream_input_tokens,
            span=span,
        )
        stream_kwargs: dict[str, Any] = {}
        if system_prompt:
            stream_kwargs["system"] = system_prompt
        if temperature is not None:
            stream_kwargs["temperature"] = temperature
        if max_tokens is not None:
            stream_kwargs["max_tokens"] = max_tokens
        if effort is not None:
            stream_kwargs["effort"] = effort
        # CORE_DETERMINISTIC_MODE pins sampling on streams as well.
        stream_kwargs.update(get_llm_override_kwargs(service.config.provider))
        # Providers that read the stream's usage events publish the metered
        # record here (inert for the ones that ignore the kwarg). Without it
        # the output side is only ever ``cumulative - estimate(prompt)``.
        stream_kwargs["usage_sink"] = meter.usage

        try:
            # Opening the stream also applies the per-chunk deadline from the
            # ambient LoopBudget (a stalled stream cannot outlive the
            # request's max_seconds) and fails over to the configured
            # fallback chain while no chunk has reached the caller yet.
            # The concurrency guard (LLM_MAX_CONCURRENT_REQUESTS) is held for
            # the WHOLE stream: an open stream occupies the provider exactly
            # like a non-streaming call in flight.
            async with provider_slot(service):
                chunks, _serving, serving_provider, serving_model = await open_stream(
                    service, prompt, model, stream_kwargs
                )
                meter.answered_by(serving_provider, serving_model)
                async with closing_stream(chunks):
                    async for chunk, tokens in chunks:
                        new_tokens = meter.add(chunk, tokens)
                        if new_tokens > 0:
                            report_tokens_to_middleware(
                                new_tokens, model=meter.billing_model
                            )
                            if service.cost_tracker:
                                service.cost_tracker.track_tokens(
                                    new_tokens, model=meter.billing_model
                                )
                        yield chunk
            await meter.settle()
        except BaseException as e:
            # Booked before anything else: the provider bills what it sent
            # whether the stream broke or the caller left.
            await meter.settle(e)
            if isinstance(
                e,
                (
                    BudgetExceededError,
                    MiddlewareBudgetExceededError,
                    LoopBudgetExceededError,
                ),
            ):
                span.set_attribute("gen_ai.baselith.error", "budget_exceeded")
                raise
            if not isinstance(e, Exception):
                span.set_attribute("gen_ai.baselith.error", "cancelled")
                raise
            if isinstance(e, LLMContextOverflowError):
                span.set_attribute("gen_ai.baselith.error", "context_overflow")
                raise  # its type is what tells the caller to send less
            detail = neutral_error_text(e)
            span.set_attribute("gen_ai.baselith.error", detail)
            logger.error(f"Error in streaming generation: {describe_exception(e)}")
            raise LLMProviderError(f"Streaming failed: {detail}") from e


__all__ = ["stream_response"]
