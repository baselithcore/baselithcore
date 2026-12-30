"""Per-process cap on concurrent LLM provider calls.

Token budgets and per-minute rate limits bound spend per request/minute, but
nothing bounded how many provider calls were simultaneously in flight in one
process. ``LLM_MAX_CONCURRENT_REQUESTS`` (0 = unlimited, the default) arms a
semaphore around every provider round-trip.
"""

from __future__ import annotations

import asyncio
import contextlib
from unittest.mock import patch

import pytest

from baselith.core.config.services import LLMConfig
from baselith.core.orchestration.budget_context import (
    activate_budget,
    deactivate_budget,
)
from baselith.core.orchestration.limits import (
    BudgetExceededError,
    LoopBudget,
    LoopLimits,
)
from baselith.core.services.llm._provider_call import stream_in_provider_slot
from baselith.core.services.llm.messages import Message
from baselith.core.services.llm.service import LLMService
from baselith.core.services.llm.stream_events import (
    StreamEnd,
    TextDelta,
    generate_stream_events,
)
from baselith.core.services.llm.tool_calling import LLMResult, LLMToolSpec

_TOOL = LLMToolSpec(name="t", description="d", parameters={"type": "object"})


class _SlowProvider:
    def __init__(self) -> None:
        self.live = 0
        self.peak = 0

    async def generate(self, **kwargs):
        self.live += 1
        self.peak = max(self.peak, self.live)
        await asyncio.sleep(0.02)
        self.live -= 1
        return ("ok", 1)

    async def close(self) -> None:
        pass


def _service(max_concurrent: int) -> tuple[LLMService, _SlowProvider]:
    provider = _SlowProvider()
    config = LLMConfig(
        provider="ollama", model="llama3.2", max_concurrent_requests=max_concurrent
    )
    with patch.object(LLMService, "_create_provider", return_value=provider):
        service = LLMService(config=config, enable_cache=False)
    return service, provider


async def test_cap_bounds_in_flight_provider_calls():
    service, provider = _service(max_concurrent=1)
    await asyncio.gather(*(service.generate_response(f"prompt-{i}") for i in range(3)))
    assert provider.peak == 1


async def test_zero_means_unlimited_default():
    service, provider = _service(max_concurrent=0)
    await asyncio.gather(*(service.generate_response(f"prompt-{i}") for i in range(3)))
    assert provider.peak == 3


def test_config_default_is_unlimited():
    assert LLMConfig(provider="ollama", model="m").max_concurrent_requests == 0


async def test_cap_covers_streaming_for_the_whole_stream(monkeypatch):
    """An open stream occupies the provider like an in-flight call: the slot
    is held from open to exhaustion, not just for the open."""
    import baselith.core.services.llm._streaming as streaming_module

    service, _provider = _service(max_concurrent=1)
    state = {"live": 0, "peak": 0}

    async def fake_open_stream(svc, prompt, model, kwargs):
        state["live"] += 1
        state["peak"] = max(state["peak"], state["live"])

        async def chunks():
            await asyncio.sleep(0.02)
            yield ("chunk", 1)
            state["live"] -= 1

        return chunks(), None, svc.config.provider, model

    monkeypatch.setattr(streaming_module, "open_stream", fake_open_stream)

    async def consume(i: int) -> None:
        async for _ in service.generate_response_stream(f"stream-{i}"):
            pass

    await asyncio.gather(*(consume(i) for i in range(3)))
    assert state["peak"] == 1


class _AgentProvider:
    """Counts the calls in flight on the tool and message APIs."""

    supports_native_tools = True
    supports_messages = True
    supports_streaming_tools = True

    def __init__(self) -> None:
        self.live = 0
        self.peak = 0

    @contextlib.asynccontextmanager
    async def _call(self):
        self.live += 1
        self.peak = max(self.peak, self.live)
        try:
            await asyncio.sleep(0.02)
            yield
        finally:
            self.live -= 1

    async def generate_structured(self, prompt, model, **kwargs):
        async with self._call():
            return LLMResult(text="ok")

    async def generate_messages(self, messages, model, **kwargs):
        async with self._call():
            return LLMResult(text="ok")

    async def generate_messages_stream(self, messages, model, **kwargs):
        async with self._call():
            yield TextDelta("ok")
            yield StreamEnd(LLMResult(text="ok"))

    async def generate_structured_stream(self, prompt, model, **kwargs):
        async with self._call():
            yield TextDelta("ok")
            yield StreamEnd(LLMResult(text="ok"))

    async def close(self) -> None:
        pass


def _agent_service(max_concurrent: int = 1) -> tuple[LLMService, _AgentProvider]:
    provider = _AgentProvider()
    config = LLMConfig(
        provider="ollama", model="llama3.2", max_concurrent_requests=max_concurrent
    )
    with patch.object(LLMService, "_create_provider", return_value=provider):
        service = LLMService(config=config, enable_cache=False)
    return service, provider


async def _structured(service: LLMService) -> None:
    await service.generate("p", tools=[_TOOL])


async def _agent_turn(service: LLMService) -> None:
    await service.generate_messages([Message.user("hi")], tools=[_TOOL])


async def _streamed_agent_turn(service: LLMService) -> None:
    heard: list[str] = []
    await service.generate_messages(
        [Message.user("hi")], tools=[_TOOL], on_text=heard.append
    )
    assert heard == ["ok"]


async def _event_stream(service: LLMService) -> None:
    async for _ in generate_stream_events(service, "p", tools=[_TOOL]):
        pass


@pytest.mark.parametrize(
    "call", [_structured, _agent_turn, _streamed_agent_turn, _event_stream]
)
async def test_cap_covers_tool_calls_and_agent_turns(call):
    """The agent loop only ever uses these paths, and the cap missed all four."""
    service, provider = _agent_service()
    await asyncio.gather(*(call(service) for _ in range(3)))
    assert provider.peak == 1

    service, provider = _agent_service(max_concurrent=0)
    await asyncio.gather(*(call(service) for _ in range(3)))
    assert provider.peak == 3


async def _text_stream(service: LLMService) -> None:
    async for _ in service.generate_response_stream("p"):
        pass


@pytest.mark.parametrize("call", [_agent_turn, _streamed_agent_turn, _text_stream])
async def test_waiting_for_a_slot_counts_against_the_deadline(call):
    """A request stuck in the queue must end with its budget, not outlive it."""
    service, provider = _agent_service()
    async with service._concurrency_guard():
        token = activate_budget(LoopBudget(LoopLimits(max_seconds=0.05)))
        try:
            with pytest.raises(BudgetExceededError):
                await asyncio.wait_for(call(service), timeout=5)
        finally:
            deactivate_budget(token)
    assert provider.peak == 0  # the provider was never contacted
    await _agent_turn(service)  # and the abandoned wait leaked no slot


async def test_an_abandoned_stream_gives_its_slot_back():
    service, provider = _agent_service()
    stream = stream_in_provider_slot(
        service, lambda: provider.generate_messages_stream([], "m")
    )
    async with contextlib.aclosing(stream):
        assert await anext(stream)
        assert provider.live == 1
    assert provider.live == 0
    await asyncio.wait_for(_agent_turn(service), timeout=5)
