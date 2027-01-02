"""Per-turn accounting shared by the generation paths.

One completed turn has to reach four places: the middleware cost controller,
the optional per-service cost tracker, the Gen AI metrics histograms and the
ambient request budget — plus the span, in OTel's semantic conventions, and
the tenant's cumulative ledger. Having that sequence written out once means a
refusal (which is generated, billed output) is booked exactly like an answer
instead of quietly escaping every ledger on its way out.

Every helper here takes a whole :class:`~baselith.core.services.llm.usage.Usage`
record rather than an ``(input, output)`` pair. That is deliberate: the pair
folded ``cache_read_tokens`` and ``cache_write_tokens`` into the input figure,
and each of the eleven call sites then had to remember to re-split it — none
did, so cached prompt tokens (~0.1x input) were priced at the full input rate
in every ledger. A record forwards its buckets by name and cannot be
mis-attributed.

Split from ``structured`` for the module size cap.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any

from baselith.core.observability.genai_semconv import (
    GEN_AI_RESPONSE_FINISH_REASONS,
    GEN_AI_RESPONSE_MODEL,
    GEN_AI_USAGE_CACHE_CREATION_INPUT_TOKENS_DEPRECATED,
    GEN_AI_USAGE_CACHE_READ_INPUT_TOKENS,
    GEN_AI_USAGE_CACHE_WRITE_INPUT_TOKENS,
    GEN_AI_USAGE_INPUT_TOKENS,
    GEN_AI_USAGE_OUTPUT_TOKENS,
)
from baselith.core.observability.logging import get_logger
from baselith.core.services.llm._telemetry import (
    gen_ai_provider_for,
    record_genai_metrics,
    report_tokens_to_middleware,
)
from baselith.core.services.llm.tool_calling import LLMResult
from baselith.core.services.llm.usage import Usage, billed_usage
from baselith.core.services.llm.usage_sinks import (
    UsageReport,
    emit_usage_report,
    finish_ledger_write,
)

if TYPE_CHECKING:
    from baselith.core.services.llm.service import LLMService

logger = get_logger(__name__)

__all__ = [
    "account_turn",
    "book_turn",
    "charge_usage_to_budget",
    "record_usage_cost",
    "set_usage_span_attributes",
]


def set_usage_span_attributes(span: Any, usage: Usage) -> None:
    """Write one turn's token buckets onto *span* in OTel semconv terms.

    Span semantics follow the GenAI semantic conventions:
    ``gen_ai.usage.input_tokens`` is the **total** prompt — fresh input plus
    cache reads plus cache writes — and the two cache attributes report the
    subsets of it. That is the opposite of the internal :class:`Usage`
    record, whose ``input_tokens`` is *fresh* input only (Anthropic's
    ``input_tokens`` excludes both cache counters and the OpenAI reader
    subtracts its cached prefix out) because each bucket is its own price
    tier. Only the span view is summed here; pricing, budgets and the tenant
    ledger keep reading the four separate buckets.

    ``gen_ai.usage.cache_creation.input_tokens`` is dual-emitted with its
    replacement ``cache_write.input_tokens`` for the deprecation window.

    ``gen_ai.response.model`` is written only when the provider named the model
    that answered. The stage the call was sent to is on
    ``gen_ai.baselith.serving_model``.

    Args:
        span: The active generation span.
        usage: The billed record for the turn.
    """
    cache_read = max(usage.cache_read_tokens, 0)
    cache_write = max(usage.cache_write_tokens, 0)
    span.set_attribute(
        GEN_AI_USAGE_INPUT_TOKENS,
        max(usage.input_tokens, 0) + cache_read + cache_write,
    )
    span.set_attribute(GEN_AI_USAGE_OUTPUT_TOKENS, usage.output_tokens)
    if usage.response_model:
        span.set_attribute(GEN_AI_RESPONSE_MODEL, usage.response_model)
    if cache_read:
        span.set_attribute(GEN_AI_USAGE_CACHE_READ_INPUT_TOKENS, cache_read)
    if cache_write:
        span.set_attribute(GEN_AI_USAGE_CACHE_WRITE_INPUT_TOKENS, cache_write)
        span.set_attribute(
            GEN_AI_USAGE_CACHE_CREATION_INPUT_TOKENS_DEPRECATED, cache_write
        )


def charge_usage_to_budget(model: str, usage: Usage) -> float:
    """Charge one turn against the ambient per-request ``LoopBudget``.

    All four buckets are forwarded, so a cache read is priced at its own rate
    (~0.1x input) instead of at the full input rate — which is what made
    ``LoopLimits.budget_usd`` abort well-cached runs roughly five times too
    early.

    Args:
        model: The model that served the turn.
        usage: The billed record for the turn.

    Returns:
        float: USD charged (0.0 outside an orchestrated request).

    Raises:
        baselith.core.orchestration.limits.BudgetExceededError: When the charge pushes
            the request over its ``budget_usd`` cap.
    """
    from baselith.core.orchestration.budget_context import charge_llm_cost

    return charge_llm_cost(
        model,
        usage.input_tokens,
        usage.output_tokens,
        cache_read_tokens=usage.cache_read_tokens,
        cache_write_tokens=usage.cache_write_tokens,
        embedding=usage.embedding,
    )


async def record_usage_cost(
    model: str, usage: Usage, *, batch: bool = False, requests: int = 1
) -> None:
    """Book one turn's dollar cost on the ambient tenant's cumulative ledger.

    The one ledger :func:`account_turn` cannot book itself (it is sync and
    this is async); :func:`book_turn` does both. It is what
    :func:`baselith.core.quotas.cost_enforcement.enforce_tenant_cost_budget` gates the
    *next* call on. Priced independently of the ``LoopBudget`` charge, which
    returns 0 outside an orchestrated request: background jobs meter too.

    Never raises. In particular an unpriced model under
    ``BASELITH_UNKNOWN_MODEL_COST_POLICY=reject`` is a "don't meter", not a
    run-aborting error: this runs *after* the provider has answered and been
    paid, so letting ``UnknownModelCostRejected`` out here would destroy a
    completed generation the user already owes money for. The reject policy's
    documented meaning ("raises instead of billing anything") is implemented
    where it can hold — the pre-call gate in ``enforce_tenant_cost_budget``.

    Args:
        model: The model that served the turn.
        usage: The billed record for the turn.
        batch: True when the turn was served by a batch API, which bills at
            half the interactive rate across every bucket. Only the batch
            path may set it: an interactive call priced as a batch would
            under-meter by 2x, exactly as a batch priced interactively
            over-meters by 2x.
        requests: How many model calls *usage* stands for (the metered
            entries of a batch job; one otherwise). Forwarded to the usage
            sinks, which count requests.
    """
    # Every billed turn reaches the usage sinks here, before pricing, so an
    # unpriced model under the reject policy is still observed as tokens.
    emit_usage_report(
        UsageReport(model=model, usage=usage, batch=batch, requests=requests)
    )

    from baselith.core.quotas.cost_enforcement import (
        UnknownModelCostRejected,
        llm_call_cost_usd,
        record_tenant_llm_cost,
    )

    try:
        cost = llm_call_cost_usd(
            model,
            usage.input_tokens,
            usage.output_tokens,
            cache_read_tokens=usage.cache_read_tokens,
            cache_write_tokens=usage.cache_write_tokens,
            batch=batch,
            embedding=usage.embedding,
        )
    except UnknownModelCostRejected:
        # ``price_unknown_model`` already logged this model once per process.
        logger.debug("llm_cost_not_metered_unknown_model", extra={"model": model})
        return
    await record_tenant_llm_cost(cost)


def account_turn(
    service: LLMService,
    span: Any,
    *,
    model: str,
    result: LLMResult,
    input_tokens: int,
    started: float,
    provider: str | None = None,
) -> Usage:
    """Book one completed turn against every per-request ledger and the span.

    Shared by the success path and the refusal path: a refusal is generated,
    billed output, so it is accounted for exactly like an answer before the
    error propagates.

    Args:
        service: The owning :class:`LLMService`.
        span: The active generation span.
        model: The model that served the turn.
        result: What came back (or what is known of it, for a refusal).
        input_tokens: The prompt estimate already booked pre-call.
        started: ``time.perf_counter()`` at the start of the call.
        provider: The provider that actually served it, when a fallback stage
            did. Defaults to the configured one — which is right only when no
            failover happened, and mislabels every Gen AI metric when it did.

    Returns:
        Usage: The billed four-bucket record.
    """
    # The provider's metered record when it reported one; the legacy
    # "total minus an estimate of the prompt" derivation otherwise.
    billed = billed_usage(
        result.usage,
        fallback_input=input_tokens,
        fallback_total=result.tokens_used,
    )
    # The middleware ledger already booked the estimated prompt side pre-call,
    # so only the remainder of the total may be added — the exact split drives
    # pricing and telemetry, not the running total.
    output_tokens = max(result.tokens_used - input_tokens, 0)
    set_usage_span_attributes(span, billed)
    span.set_attribute("gen_ai.baselith.tool_calls", len(result.tool_calls))
    if isinstance(result.stop_reason, str) and result.stop_reason:
        span.set_attribute(GEN_AI_RESPONSE_FINISH_REASONS, [result.stop_reason])

    report_tokens_to_middleware(output_tokens, model=model)
    if service.cost_tracker:
        service.cost_tracker.track_tokens(output_tokens, model=model)
    record_genai_metrics(
        gen_ai_provider_for(service.config, provider),
        model,
        input_tokens=billed.input_tokens,
        output_tokens=billed.output_tokens,
        cache_read_tokens=billed.cache_read_tokens,
        cache_write_tokens=billed.cache_write_tokens,
        duration_seconds=time.perf_counter() - started,
    )
    # Charge real dollar cost against the ambient per-request LoopBudget
    # (no-op outside an orchestrated request).
    charge_usage_to_budget(model, billed)
    return billed


async def book_turn(
    service: LLMService,
    span: Any,
    *,
    model: str,
    result: LLMResult,
    input_tokens: int,
    started: float,
    provider: str | None = None,
) -> Usage:
    """:func:`account_turn`, plus the tenant's cumulative ledger.

    The tenant's ledger is written whatever ``account_turn`` raises, and even
    if the caller is cancelled meanwhile: the turn that puts a run over its
    budget has been generated and paid for like the ones before it.

    Args:
        service: See :func:`account_turn`, as for the other arguments.

    Returns:
        Usage: The billed four-bucket record.

    Raises:
        BudgetExceededError: The turn put the request over one of its budgets.
    """
    billed = billed_usage(
        result.usage,
        fallback_input=input_tokens,
        fallback_total=result.tokens_used,
    )
    try:
        return account_turn(
            service,
            span,
            model=model,
            result=result,
            input_tokens=input_tokens,
            started=started,
            provider=provider,
        )
    finally:
        await finish_ledger_write(record_usage_cost(model, billed))
