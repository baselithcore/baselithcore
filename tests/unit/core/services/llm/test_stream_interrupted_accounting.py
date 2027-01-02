"""Whatever ends a text stream, what was generated is charged, once.

The provider bills every token it sent. A caller who closes the page after each
first sentence must not get those tokens for free, or the tenant's cost cap
never fires for them.
"""

from __future__ import annotations

import asyncio
import gc
from collections.abc import AsyncIterator
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from baselith.core.config.quotas import QuotaConfig
from baselith.core.context import reset_tenant_context, set_tenant_context
from baselith.core.models.pricing import estimate_cost
from baselith.core.orchestration.budget_context import (
    activate_budget,
    deactivate_budget,
)
from baselith.core.orchestration.limits import (
    BudgetExceededError,
    LoopBudget,
    LoopLimits,
)
from baselith.core.quotas.manager import CostBudgetExceededError, QuotaManager
from baselith.core.quotas.store import InMemoryQuotaStore
from baselith.core.services.llm.errors import LLMClientError
from baselith.core.services.llm.exceptions import LLMProviderError
from baselith.core.services.llm.service import LLMService
from baselith.core.services.llm.stream_events import (
    StreamEnd,
    TextDelta,
    ToolCallDelta,
    ToolCallStarted,
    generate_stream_events,
)
from baselith.core.services.llm.tool_calling import LLMResult
from baselith.core.services.llm.usage import Usage
from baselith.core.services.llm.usage_sinks import (
    UsageReport,
    register_usage_sink,
    unregister_usage_sink,
)
from baselith.core.utils.tokens import estimate_tokens

MODEL = "gpt-4o-mini"
PROMPT = "Tell me about circuit breakers. " * 20
CHUNKS = ["A circuit ", "breaker stops ", "calls to a ", "service that fails."]


@pytest.fixture
def reports():
    """Every billed turn, as the usage sinks see it."""
    seen: list[UsageReport] = []
    register_usage_sink(seen.append)
    yield seen
    unregister_usage_sink(seen.append)


@pytest.fixture
def ledger(monkeypatch) -> InMemoryQuotaStore:
    """A tenant with a daily cap that one interrupted stream exceeds."""
    manager = QuotaManager(
        config=QuotaConfig(
            QUOTAS_ENABLED=True,
            QUOTA_BACKEND="memory",
            QUOTA_TENANT_DAILY_COST_USD=0.00001,
        ),
        store=InMemoryQuotaStore(),
    )
    monkeypatch.setattr(
        "baselith.core.quotas.cost_enforcement.get_quota_manager", lambda: manager
    )
    return manager


class _Provider:
    """Streams ``CHUNKS`` and, like the real ones, a running cumulative count."""

    def __init__(self, *, fail_after: int | None = None, hang_after: int | None = None):
        self.fail_after = fail_after
        self.hang_after = hang_after
        self.metered: Usage | None = None
        self.closed = 0

    async def generate_stream(
        self, prompt: str, model: str, **kwargs
    ) -> AsyncIterator[tuple[str, int]]:
        total = estimate_tokens(prompt)
        try:
            for index, text in enumerate(CHUNKS):
                if index == self.fail_after:
                    raise LLMProviderError("connection reset")
                if index == self.hang_after:
                    await asyncio.sleep(3600)
                total += estimate_tokens(text)
                yield text, total
            if self.metered is not None:
                kwargs["usage_sink"].append(self.metered)
                yield "", self.metered.total
        finally:
            self.closed += 1


def _service(provider: object, **config: object) -> LLMService:
    defaults = {
        "provider": "openai",
        "model": MODEL,
        "enable_cache": False,
        "fallback_chain": "",
        "max_concurrent_requests": 0,
    }
    with patch("baselith.core.services.llm.service.get_llm_config") as get_config:
        get_config.return_value = Mock(**{**defaults, **config})
        service = LLMService()
    service.provider = provider
    service.cost_tracker = None
    return service


def _expected(read: int) -> tuple[int, int]:
    return estimate_tokens(PROMPT), estimate_tokens("".join(CHUNKS[:read]))


@pytest.mark.parametrize("read", range(1, len(CHUNKS) + 1))
async def test_a_stream_closed_at_any_chunk_is_charged(reports, read: int) -> None:
    provider = _Provider()
    stream = _service(provider).generate_response_stream(PROMPT)
    for _ in range(read):
        await anext(stream)
    await stream.aclose()

    assert provider.closed == 1, "the provider stream is closed with the caller's"
    assert len(reports) == 1
    usage = reports[0].usage
    prompt_tokens, output_tokens = _expected(read)
    assert reports[0].model == MODEL
    assert usage.estimated
    assert usage.output_tokens == output_tokens
    assert usage.input_tokens == pytest.approx(prompt_tokens, abs=read)


@pytest.mark.parametrize("read", range(len(CHUNKS)))
async def test_a_stream_cancelled_at_any_chunk_is_charged(reports, read: int) -> None:
    service = _service(_Provider(hang_after=read))

    async def consume() -> None:
        async for _ in service.generate_response_stream(PROMPT):
            pass

    task = asyncio.create_task(consume())
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert len(reports) == 1
    assert reports[0].usage.output_tokens == _expected(read)[1]
    assert reports[0].usage.input_tokens > 0


async def test_a_stream_that_breaks_is_charged(reports) -> None:
    service = _service(_Provider(fail_after=2))
    with pytest.raises(LLMProviderError, match="connection reset"):
        async for _ in service.generate_response_stream(PROMPT):
            pass
    assert len(reports) == 1
    assert reports[0].usage.output_tokens == _expected(2)[1]


async def test_a_stream_nobody_closes_is_charged_to_its_own_tenant(reports) -> None:
    """The event loop finalises it later, in a context without the tenant."""
    service = _service(_Provider())
    token = set_tenant_context("acme")
    stream = service.generate_response_stream(PROMPT)
    await anext(stream)
    reset_tenant_context(token)

    del stream
    gc.collect()
    for _ in range(20):
        await asyncio.sleep(0)
    assert [report.tenant_id for report in reports] == ["acme"]


@pytest.mark.parametrize("metered", [None, Usage(input_tokens=900, output_tokens=40)])
async def test_a_complete_stream_is_charged_once(reports, metered) -> None:
    provider = _Provider()
    provider.metered = metered
    stream = _service(provider).generate_response_stream(PROMPT)
    text = [chunk async for chunk in stream]
    await stream.aclose()

    assert "".join(text) == "".join(CHUNKS)
    assert len(reports) == 1
    if metered is not None:
        assert reports[0].usage == metered


async def test_closing_after_the_usage_arrived_charges_the_metered_figures(
    reports,
) -> None:
    provider = _Provider()
    provider.metered = Usage(input_tokens=900, output_tokens=40)
    stream = _service(provider).generate_response_stream(PROMPT)
    for _ in range(len(CHUNKS) + 1):
        await anext(stream)
    await stream.aclose()
    assert [report.usage for report in reports] == [provider.metered]


async def test_a_request_the_provider_refused_is_not_charged(reports) -> None:
    async def rejected(**_kwargs) -> AsyncIterator[tuple[str, int]]:
        raise LLMClientError("invalid api key", status_code=401)
        yield  # pragma: no cover - makes this an async generator

    service = _service(SimpleNamespace(generate_stream=rejected))
    with pytest.raises(LLMProviderError):
        async for _ in service.generate_response_stream(PROMPT):
            pass
    assert reports == []


async def test_an_interrupted_stream_counts_towards_the_tenant_cap(ledger) -> None:
    """A tenant at its cap is stopped although it never read a whole answer."""
    service = _service(_Provider())
    token = set_tenant_context("acme")
    try:
        stream = service.generate_response_stream(PROMPT)
        await anext(stream)
        await stream.aclose()
        with pytest.raises(CostBudgetExceededError):
            await anext(service.generate_response_stream(PROMPT))
    finally:
        reset_tenant_context(token)


class TestTheRequestBudget:
    @staticmethod
    def _bind(**limits):
        budget = LoopBudget(limits=LoopLimits(**limits))
        return budget, activate_budget(budget)

    async def test_an_interrupted_stream_is_charged_to_it(self) -> None:
        budget, token = self._bind(budget_usd=1.0)
        try:
            stream = _service(_Provider()).generate_response_stream(PROMPT)
            await anext(stream)
            await stream.aclose()
        finally:
            deactivate_budget(token)
        prompt_tokens, output_tokens = _expected(1)
        assert budget.cost_usd == pytest.approx(
            estimate_cost(MODEL, prompt_tokens, output_tokens), rel=0.05
        )

    async def test_running_over_it_while_closing_does_not_surface(
        self, reports
    ) -> None:
        _, token = self._bind(budget_usd=1e-9)
        try:
            stream = _service(_Provider()).generate_response_stream(PROMPT)
            await anext(stream)
            await stream.aclose()  # raises nothing
        finally:
            deactivate_budget(token)
        assert len(reports) == 1

    async def test_a_complete_stream_over_it_is_on_the_tenant_ledger(
        self, reports
    ) -> None:
        _, token = self._bind(budget_usd=1e-9)
        try:
            with pytest.raises(BudgetExceededError):
                async for _ in _service(_Provider()).generate_response_stream(PROMPT):
                    pass
        finally:
            deactivate_budget(token)
        assert len(reports) == 1


async def test_the_booking_survives_a_server_that_keeps_cancelling(
    reports, monkeypatch
) -> None:
    """A dropped client cancels every later await, the ledger write included."""
    booked: list[float] = []

    async def slow_write(usd: float, **_kwargs) -> None:
        await asyncio.sleep(0.02)
        booked.append(usd)

    monkeypatch.setattr(
        "baselith.core.quotas.cost_enforcement.record_tenant_llm_cost", slow_write
    )
    service = _service(_Provider(hang_after=1))

    async def consume() -> None:
        async for _ in service.generate_response_stream(PROMPT):
            pass

    task = asyncio.create_task(consume())
    await asyncio.sleep(0.01)
    while not task.done():
        task.cancel()
        await asyncio.sleep(0)
    await asyncio.sleep(0.05)
    assert len(booked) == 1


async def test_a_smaller_model_of_the_same_provider_bills_at_its_own_price(
    reports,
) -> None:
    async def down(**_kwargs) -> AsyncIterator[tuple[str, int]]:
        raise LLMProviderError("overloaded")
        yield  # pragma: no cover - makes this an async generator

    service = _service(
        SimpleNamespace(generate_stream=down),
        model="gpt-4o",
        fallback_chain=f"openai:{MODEL}",
    )
    smaller = _service(_Provider())
    with patch(
        "baselith.core.services.llm._stream_fallback._clone_service",
        return_value=smaller,
    ):
        async for _ in service.generate_response_stream(PROMPT):
            pass
    assert [report.model for report in reports] == [MODEL]


class TestTheEventStream:
    """The same rule for the stream that also carries tool calls."""

    @staticmethod
    def _service(*events: object, hangs: bool = False) -> SimpleNamespace:
        async def stream(*_args, **_kwargs) -> AsyncIterator[object]:
            for event in events:
                yield event
            if hangs:
                await asyncio.sleep(3600)

        return SimpleNamespace(
            provider=SimpleNamespace(
                supports_native_tools=True, generate_structured_stream=stream
            ),
            config=SimpleNamespace(provider="openai", enable_native_tools=True),
            cost_tracker=None,
            _resolve_model=lambda model: model or MODEL,
        )

    async def test_closed_early_is_charged(self, reports) -> None:
        service = self._service(
            TextDelta("Let me look that up."),
            ToolCallStarted("c1", "search"),
            ToolCallDelta("c1", '{"query": "circuit breakers"}'),
        )
        stream = generate_stream_events(service, PROMPT)
        for _ in range(3):
            await anext(stream)
        await stream.aclose()
        assert len(reports) == 1
        assert reports[0].usage.output_tokens == estimate_tokens(
            'Let me look that up.{"query": "circuit breakers"}'
        )

    async def test_cancelled_is_charged(self, reports) -> None:
        service = self._service(TextDelta("Let me "), hangs=True)

        async def consume() -> None:
            async for _ in generate_stream_events(service, PROMPT):
                pass

        task = asyncio.create_task(consume())
        await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert len(reports) == 1

    async def test_read_to_the_end_is_charged_once(self, reports) -> None:
        metered = Usage(input_tokens=900, output_tokens=40)
        result = LLMResult(text="done", usage=metered, tokens_used=940)
        service = self._service(TextDelta("done"), StreamEnd(result))
        events = [event async for event in generate_stream_events(service, PROMPT)]
        assert events[-1] == StreamEnd(result)
        assert [report.usage for report in reports] == [metered]
