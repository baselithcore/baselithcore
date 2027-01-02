"""Books one stream on every ledger, exactly once, however it ends.

A stream can be read to the end, break, be cancelled or be closed by a caller
who has seen enough. The provider bills what it generated in all four cases, so
all four are charged: the metered usage when the provider reported it, an
estimate of what was sent and received otherwise.
"""

from __future__ import annotations

import asyncio
import contextvars
import time
from typing import TYPE_CHECKING, Any

from baselith.core.models.pricing import qualified_model_id
from baselith.core.observability.logging import get_logger
from baselith.core.services.llm._accounting import (
    charge_usage_to_budget,
    record_usage_cost,
    set_usage_span_attributes,
)
from baselith.core.services.llm._telemetry import (
    gen_ai_provider_for,
    record_genai_metrics,
)
from baselith.core.services.llm.cost_control import estimate_tokens_async
from baselith.core.services.llm.errors import LLMRefusalError
from baselith.core.services.llm.usage import (
    CallUsage,
    Usage,
    billed_usage,
    reported_usage,
)
from baselith.core.services.llm.usage_sinks import finish_ledger_write

if TYPE_CHECKING:
    from baselith.core.services.llm.service import LLMService

logger = get_logger(__name__)

__all__ = ["StreamMeter", "StreamUsageSink"]


class StreamUsageSink(CallUsage):
    """Where providers report a stream's usage, and the stage being asked.

    To a provider it is the plain ``usage_sink`` list. Whoever opens the stream
    marks each attempt, so the usage of a stage that failed is not billed to
    the one that answered, and a wait that is interrupted is booked on the
    model that was working at the time.
    """

    def __init__(self) -> None:
        super().__init__()
        #: ``(provider, model)`` of the attempt in flight, if any.
        self.stage: tuple[str, str] | None = None

    def begin(self, provider: str, model: str) -> None:
        """An attempt on this stage starts."""
        self.clear()
        self.stage = (provider, model)

    def discard(self) -> None:
        """The attempt failed without an answer."""
        self.clear()
        self.stage = None


class StreamMeter:
    """Running totals of one stream and their single booking."""

    def __init__(
        self,
        service: LLMService,
        *,
        model: str,
        prompt: str,
        prompt_tokens: int,
        span: Any = None,
    ) -> None:
        """Args:
        service: The service the stream was requested from.
        model: The requested model.
        prompt: The prompt, for the span.
        prompt_tokens: Its estimated size, already reported to the middleware.
        span: The span to write usage on, when there is one.
        """
        self.usage = StreamUsageSink()
        self.provider: str = service.config.provider
        self.model = model
        self._service = service
        self._prompt = prompt
        self._prompt_tokens = prompt_tokens
        self._span = span
        self._total = prompt_tokens
        self._received: list[str] = []
        self._answering = False
        self._settled = False
        self._started = time.perf_counter()
        # A stream nobody closes is finalised by the event loop, in a context
        # of its own. The tenant, budget and plugin are those of the caller.
        self._context = contextvars.copy_context()

    @property
    def billing_model(self) -> str:
        """The model that answers, namespaced by provider when it is local."""
        return qualified_model_id(self.provider, self.model)

    def answered_by(self, provider: str, model: str) -> None:
        """The stage that is answering. What follows is charged to it."""
        self._answering = True
        if self._span is not None and (provider, model) != (self.provider, self.model):
            self._span.set_attribute("gen_ai.baselith.served_by", provider)
            self._span.set_attribute("gen_ai.baselith.serving_model", model)
        self.provider, self.model = provider, model

    def add(self, text: str, total: int | None = None) -> int:
        """Count one received piece.

        Args:
            text: The text that arrived.
            total: The provider's cumulative count, prompt included. The latest
                figure wins even when it corrects the estimate downward.

        Returns:
            How many tokens the count grew by (negative for a correction).
        """
        self._received.append(text)
        if total is None:
            return 0
        grown = total - self._total
        self._total = total
        return grown

    async def settle(self, failure: BaseException | None = None) -> None:
        """Book the stream. Only the first call does anything.

        The write runs to completion even if the caller is cancelled during it.

        Args:
            failure: What ended the stream early, ``None`` when it was read to
                the end.

        Raises:
            BudgetExceededError: A complete stream pushed the request over its
                own budget. It is on the tenant's ledger by then.
        """
        if self._settled:
            return
        self._settled = True
        if failure is None:
            await finish_ledger_write(self._book(), self._context)
            return
        if not self._generated(failure):
            return
        if not self._answering and self.usage.stage is not None:
            self.provider, self.model = self.usage.stage
        try:
            await finish_ledger_write(self._book_partial(), self._context)
        except Exception as exc:
            # The failure being handled is the one the caller has to see.
            logger.warning(
                "llm_stream_partial_usage_not_booked",
                extra={"model": self.billing_model, "error": type(exc).__name__},
            )

    def _generated(self, failure: BaseException) -> bool:
        """Whether the provider did billable work before *failure*."""
        from baselith.core.orchestration.limits import BudgetExceededError

        if self._answering or any(not record.is_empty for record in self.usage):
            return True
        # The wait for the first chunk was cut short with a request in flight,
        # or the model ran and declined. Any other failure is a request the
        # provider did not serve.
        return self.usage.stage is not None and isinstance(
            failure, (asyncio.CancelledError, BudgetExceededError, LLMRefusalError)
        )

    async def _book(self) -> None:
        billed = billed_usage(
            reported_usage(self.usage),
            fallback_input=self._prompt_tokens,
            fallback_total=self._total,
        )
        await self._record(billed)
        # After the tenant's ledger: this raises when the request is over its
        # budget, and the provider has been paid either way.
        charge_usage_to_budget(self.billing_model, billed)

    async def _book_partial(self) -> None:
        from baselith.core.orchestration.limits import BudgetExceededError

        billed = reported_usage(self.usage) or Usage()
        named = billed.response_model
        if billed.estimated or billed.is_empty:
            output = await estimate_tokens_async("".join(self._received), self.model)
            # What the provider counted beyond the text is prompt: a system
            # prompt is in its figure and not in the estimate of the prompt.
            billed = Usage.estimate(
                max(self._prompt_tokens, self._total - output),
                output,
                response_model=named,
            )
        await self._record(billed)
        try:
            charge_usage_to_budget(self.billing_model, billed)
        except BudgetExceededError:
            logger.debug("llm_budget_exceeded_by_partial_stream")

    async def _record(self, billed: Usage) -> None:
        """The span, the tenant's cumulative ledger and the metrics."""
        model = self.billing_model
        if self._span is not None:
            # Both halves of the semconv pair (plus the cache tiers): a span
            # carrying only the output count cannot be read as cost.
            set_usage_span_attributes(self._span, billed)
            # Opt-in OpenInference enrichment. The streamed text is not
            # written, so content capture covers the prompt side only.
            from baselith.core.observability.openinference import (
                openinference_llm_attributes,
            )

            for key, value in openinference_llm_attributes(
                model=model,
                provider=self.provider,
                # OpenInference has no cache tiers: its prompt count means
                # "tokens in the prompt", so it gets the whole prompt side.
                input_tokens=billed.prompt_tokens,
                output_tokens=billed.output_tokens,
                prompt=self._prompt,
            ).items():
                self._span.set_attribute(key, value)
        # Priced independently of the request budget, which charges nothing
        # outside an orchestrated request: background jobs meter too.
        await record_usage_cost(model, billed)
        record_genai_metrics(
            gen_ai_provider_for(self._service.config, self.provider),
            model,
            input_tokens=billed.input_tokens,
            output_tokens=billed.output_tokens,
            cache_read_tokens=billed.cache_read_tokens,
            cache_write_tokens=billed.cache_write_tokens,
            duration_seconds=time.perf_counter() - self._started,
        )
