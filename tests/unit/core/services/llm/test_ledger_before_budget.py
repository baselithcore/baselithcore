"""The turn that exhausts a run's budget is on the tenant's ledger.

Charging a turn to the run raises when the run is over its cap. The provider
has been paid by then, so the tenant's cumulative spend has to include the turn:
a deployment whose runs all end at their cap would otherwise never see the last,
and largest, call of each.
"""

from __future__ import annotations

import asyncio
from unittest.mock import Mock, patch

import pytest

from baselith.core.orchestration.budget_context import (
    activate_budget,
    deactivate_budget,
)
from baselith.core.orchestration.limits import (
    BudgetExceededError,
    LoopBudget,
    LoopLimits,
)
from baselith.core.services.llm.messages import Message
from baselith.core.services.llm.service import LLMService
from baselith.core.services.llm.stream_events import TextDelta
from baselith.core.services.llm.tool_calling import LLMResult, LLMToolSpec
from baselith.core.services.llm.usage import Usage
from baselith.core.services.llm.usage_sinks import (
    register_usage_sink,
    unregister_usage_sink,
)

MODEL = "gpt-4o-mini"
TURN = Usage(input_tokens=900, output_tokens=40)


@pytest.fixture
def reports():
    seen: list = []
    register_usage_sink(seen.append)
    yield seen
    unregister_usage_sink(seen.append)


@pytest.fixture
def exhausted_run():
    token = activate_budget(LoopBudget(limits=LoopLimits(budget_usd=1e-9)))
    yield
    deactivate_budget(token)


class _Provider:
    supports_native_tools = True
    supports_messages = True
    supports_streaming_tools = True

    async def generate(self, **kwargs: object) -> tuple[str, int]:
        kwargs["usage_sink"].append(TURN)  # type: ignore[attr-defined]
        return "answer", TURN.total

    async def generate_structured(self, *_a: object, **_k: object) -> LLMResult:
        return LLMResult(text="answer", tokens_used=TURN.total, usage=TURN)

    generate_messages = generate_structured

    async def generate_messages_stream(self, *_a: object, **_k: object):
        yield TextDelta("Partial text")
        await asyncio.sleep(3600)


def _service() -> LLMService:
    with patch("baselith.core.services.llm.service.get_llm_config") as get_config:
        get_config.return_value = Mock(
            provider="openai",
            model=MODEL,
            enable_cache=False,
            fallback_chain="",
            max_concurrent_requests=0,
            enable_native_tools=True,
            stream_agent_text=True,
            thinking_enabled=False,
        )
        service = LLMService()
    service.provider = _Provider()
    service.cost_tracker = None
    return service


async def _text(service: LLMService) -> object:
    return await service.generate_response("q")


async def _structured(service: LLMService) -> object:
    tool = LLMToolSpec(name="t", description="d", parameters={"type": "object"})
    return await service.generate("q", tools=[tool])


async def _messages(service: LLMService) -> object:
    return await service.generate_messages([Message.user("q")])


@pytest.mark.usefixtures("exhausted_run")
@pytest.mark.parametrize("ask", [_text, _structured, _messages])
async def test_the_last_turn_is_booked(reports, ask) -> None:
    with pytest.raises(BudgetExceededError):
        await ask(_service())
    assert [report.usage for report in reports] == [TURN]


@pytest.mark.usefixtures("exhausted_run")
async def test_a_cancelled_turn_stays_cancelled(reports) -> None:
    """Running over while booking the partial text must not replace the reason."""
    task = asyncio.create_task(
        _service().generate_messages([Message.user("q")], on_text=lambda _text: None)
    )
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(reports) == 1


@pytest.mark.parametrize("ask", [_text, _structured, _messages])
async def test_a_caller_leaving_during_the_write_does_not_lose_it(
    monkeypatch, ask
) -> None:
    booked: list[float] = []
    writing = asyncio.Event()

    async def slow_write(usd: float, **_kwargs: object) -> None:
        writing.set()
        await asyncio.sleep(0.01)
        booked.append(usd)

    monkeypatch.setattr(
        "baselith.core.quotas.cost_enforcement.record_tenant_llm_cost", slow_write
    )
    task = asyncio.create_task(ask(_service()))
    await writing.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.05)
    assert len(booked) == 1
