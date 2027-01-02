"""Books model calls made outside the text generation funnel.

Vision, image generation and hosted embeddings call a provider of their own.
They are paid for like any other call, so they are checked against the tenant's
budget before they are sent and land on the same ledgers afterwards: the run's
budget, the tenant's spend, the usage sinks, the token reports and the
``gen_ai.*`` metrics.
"""

from __future__ import annotations

import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from baselith.core.models.pricing import qualified_model_id
from baselith.core.observability.genai_semconv import (
    GEN_AI_OPERATION_NAME,
    GEN_AI_REQUEST_MODEL,
    provider_attributes,
)
from baselith.core.observability.logging import get_logger
from baselith.core.services.llm._accounting import (
    charge_usage_to_budget,
    record_usage_cost,
    set_usage_span_attributes,
)
from baselith.core.services.llm._telemetry import (
    gen_ai_provider_name,
    record_genai_metrics,
    report_tokens_to_middleware,
)
from baselith.core.services.llm.usage import Usage
from baselith.core.services.llm.usage_sinks import finish_ledger_write

logger = get_logger(__name__)

__all__ = ["SideCall", "charge_side_usage", "metered_call"]


def charge_side_usage(model: str, usage: Usage) -> None:
    """Count *usage* against the request's token cap and its run budget.

    Args:
        model: The pricing id of the model.
        usage: What the call used.

    Raises:
        BudgetExceededError: The request is over one of its budgets.
    """
    try:
        if usage.output_tokens:
            # The pair every token sink reads as one call: prompt, then answer.
            try:
                report_tokens_to_middleware(usage.prompt_tokens, model="input")
            finally:
                report_tokens_to_middleware(usage.output_tokens, model=model)
        else:
            # No answer follows, so a lone prompt report would be paired with
            # the next call's.
            report_tokens_to_middleware(usage.prompt_tokens, model=model)
    finally:
        charge_usage_to_budget(model, usage)


class SideCall:
    """One open call; :meth:`book` is due as soon as the provider answers."""

    def __init__(self, span: Any, provider: str, model: str, operation: str) -> None:
        """Args:
        span: The call's span.
        provider: The provider, as ``LLM_PROVIDER`` spells it.
        model: The requested model.
        operation: ``gen_ai.operation.name``.
        """
        self._span = span
        self._provider = provider
        self._model = model
        self._operation = operation
        self._started = time.perf_counter()

    async def book(self, usage: Usage) -> None:
        """Book the answer, before it is read: a refused or cut one is billed too.

        Args:
            usage: What the provider reported. Images and audio cannot be
                sized here, so a call it did not meter is logged, not guessed.

        Raises:
            BudgetExceededError: The request is over one of its budgets.
        """
        set_usage_span_attributes(self._span, usage)
        record_genai_metrics(
            gen_ai_provider_name(self._provider),
            self._model,
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            cache_read_tokens=usage.cache_read_tokens,
            cache_write_tokens=usage.cache_write_tokens,
            duration_seconds=time.perf_counter() - self._started,
            operation=self._operation,
        )
        if usage.is_empty:
            logger.warning(
                "llm_call_not_metered_by_provider",
                extra={"provider": self._provider, "model": self._model},
            )
            return
        billed_as = qualified_model_id(self._provider, self._model)
        # The tenant's ledger and the sinks first: the provider has been paid
        # even when this call puts the request over its budget.
        await finish_ledger_write(record_usage_cost(billed_as, usage))
        charge_side_usage(billed_as, usage)


@asynccontextmanager
async def metered_call(
    provider: str, model: str, *, operation: str = "chat"
) -> AsyncIterator[SideCall]:
    """Open a paid call: its span, and the tenant's budget check before it.

    Args:
        provider: The provider, as ``LLM_PROVIDER`` spells it.
        model: The model about to be called.
        operation: ``gen_ai.operation.name``.

    Yields:
        SideCall: Takes the usage once the provider has answered.

    Raises:
        CostBudgetExceededError: The tenant has no budget left.
        UnknownModelCostRejected: The model has no price and the deployment
            refuses such calls.
    """
    from baselith.core.observability import get_tracer
    from baselith.core.quotas.cost_enforcement import enforce_tenant_cost_budget

    with get_tracer("llm-service").start_span(
        f"{operation} {model}",
        attributes={
            GEN_AI_OPERATION_NAME: operation,
            **provider_attributes(gen_ai_provider_name(provider)),
            GEN_AI_REQUEST_MODEL: model,
        },
    ) as span:
        await enforce_tenant_cost_budget(model=qualified_model_id(provider, model))
        yield SideCall(span, provider, model, operation)
