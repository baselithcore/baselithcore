"""A provider that hangs must leave time for the one behind it.

Every path through the funnel has one time budget for the whole chain. The
tests use a budget of a few tenths of a second in place of the two minutes a
deployment has by default; the arithmetic is the same.
"""

from __future__ import annotations

import asyncio
import sys
from collections.abc import AsyncIterator
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from baselith.core.config.services import LLMConfig
from baselith.core.orchestration.budget_context import (
    activate_budget,
    deactivate_budget,
)
from baselith.core.orchestration.limits import LoopBudget, LoopLimits
from baselith.core.resilience.circuit_breaker import CircuitState, get_circuit_breaker
from baselith.core.services.llm.errors import (
    LLMConnectionError,
    LLMRateLimitError,
    LLMTimeoutError,
)
from baselith.core.services.llm.exceptions import LLMProviderError
from baselith.core.services.llm.messages import Message
from baselith.core.services.llm.service import LLMService
from baselith.core.services.llm.stream_events import StreamEnd, TextDelta
from baselith.core.services.llm.tool_calling import LLMResult, LLMToolSpec

BUDGET = 0.4
TOOL = LLMToolSpec(name="t", description="d", parameters={"type": "object"})


def _service(
    provider: object, *, name: str = "ollama", chain: str = "openai:gpt-4o-mini", **cfg
) -> LLMService:
    config = LLMConfig(
        provider=name,
        model="m",
        fallback_chain=chain,
        **{"fallback_total_timeout": BUDGET, **cfg},
    )
    with patch.object(LLMService, "_create_provider", return_value=provider):
        return LLMService(config=config, enable_cache=False)


@contextmanager
def _behind(*services: LLMService):
    """Serve the fallback stages with *services*, in order."""
    stages = iter(services)
    served: dict[tuple, LLMService] = {}

    def clone(_base: object, provider: str, model: str) -> LLMService:
        return served.setdefault((provider, model), next(stages, services[-1]))

    with (
        patch("baselith.core.services.llm.fallback_runtime._clone_service", clone),
        patch("baselith.core.services.llm._stream_fallback._clone_service", clone),
    ):
        yield


class _Fake:
    """A provider with every API, which hangs when *hangs* is set."""

    supports_native_tools = True
    supports_messages = True

    def __init__(self, name: str, *, hangs: bool = False) -> None:
        self.hangs = hangs
        self.calls = 0
        # As the real providers are: behind the breaker of their name.
        guard = get_circuit_breaker(f"{name}_provider")
        self.generate = guard(self._generate)
        self.generate_structured = guard(self._result)
        self.generate_messages = guard(self._result)
        self.generate_stream = guard(self._stream)

    async def _work(self) -> None:
        self.calls += 1
        if self.hangs:
            await asyncio.sleep(3600)

    async def _generate(self, **_kwargs: object) -> tuple[str, int]:
        await self._work()
        return "answer", 5

    async def _result(self, *_args: object, **_kwargs: object) -> LLMResult:
        await self._work()
        return LLMResult(text="answer", tokens_used=5)

    async def _stream(self, **_kwargs: object) -> AsyncIterator[tuple[str, int]]:
        await self._work()
        yield "answer", 5


async def _text(service: LLMService) -> str:
    return await service.generate_response("q")


async def _structured(service: LLMService) -> str:
    return (await service.generate("q", tools=[TOOL])).text or ""


async def _messages(service: LLMService) -> str:
    return (await service.generate_messages([Message.user("q")])).text or ""


async def _stream(service: LLMService) -> str:
    return "".join([chunk async for chunk in service.generate_response_stream("q")])


EVERY_PATH = pytest.mark.parametrize(
    "ask", [_text, _structured, _messages, _stream], ids=lambda ask: ask.__name__[1:]
)


@EVERY_PATH
async def test_the_second_provider_answers_within_the_deadline(ask) -> None:
    service = _service(_Fake("ollama", hangs=True))
    started = asyncio.get_running_loop().time()
    with _behind(_service(_Fake("openai"), name="openai", chain="")):
        answer = await asyncio.wait_for(ask(service), timeout=5)
    assert answer == "answer"
    assert asyncio.get_running_loop().time() - started < BUDGET


@EVERY_PATH
async def test_a_hung_provider_opens_its_breaker(ask, monkeypatch) -> None:
    """Later requests then skip it instead of waiting for it again."""
    breaker = get_circuit_breaker("ollama_provider")
    monkeypatch.setattr(breaker, "fail_max", 2)
    primary = _Fake("ollama", hangs=True)
    service = _service(primary)
    with _behind(_service(_Fake("openai"), name="openai", chain="")):
        for _ in range(3):
            assert await ask(service) == "answer"
    assert breaker.state == CircuitState.OPEN
    assert primary.calls == 2


@EVERY_PATH
async def test_a_caller_who_leaves_does_not_open_the_breaker(ask, monkeypatch) -> None:
    breaker = get_circuit_breaker("ollama_provider")
    monkeypatch.setattr(breaker, "fail_max", 1)
    service = _service(_Fake("ollama", hangs=True), fallback_total_timeout=60)
    task = asyncio.create_task(ask(service))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert breaker.state == CircuitState.CLOSED


@EVERY_PATH
async def test_an_explicit_stage_timeout_wins(ask) -> None:
    """The operator asked for more than half: the primary gets to finish."""
    primary = _Fake("ollama")
    slow = primary._work

    async def work() -> None:
        await slow()
        await asyncio.sleep(0.25)

    primary._work = work  # type: ignore[method-assign]
    service = _service(primary, fallback_stage_timeout=0.35)
    secondary = _Fake("openai")
    with _behind(_service(secondary, name="openai", chain="")):
        assert await ask(service) == "answer"
    assert secondary.calls == 0


def test_the_default_limits() -> None:
    """Two minutes in all, so one for a primary with one provider behind it."""
    from baselith.core.services.llm._fallback_support import stage_clock

    service = _service(_Fake("ollama"), fallback_total_timeout=None)
    assert stage_clock(service, 2).seconds_for(2) == pytest.approx(60, abs=0.1)
    assert stage_clock(service, 3).seconds_for(3) == pytest.approx(40, abs=0.1)
    assert stage_clock(service, 2).seconds_for(1) == pytest.approx(120, abs=0.1)


@pytest.mark.parametrize(
    ("deadline", "expected"),
    [
        (600, 60),  # the request has more time than the chain
        (80, 40),  # the request ends first: its time is what is divided
        (20, 60),  # too little to divide; the deadline ends the turn
    ],
)
def test_the_deadline_of_the_request_is_divided_too(
    deadline: float, expected: float
) -> None:
    from baselith.core.services.llm._fallback_support import stage_clock

    service = _service(_Fake("ollama"), fallback_total_timeout=None)
    token = activate_budget(LoopBudget(limits=LoopLimits(max_seconds=deadline)))
    try:
        clock = stage_clock(service, 2)
        assert clock.seconds_for(2) == pytest.approx(expected, abs=0.1)
    finally:
        deactivate_budget(token)


class TestAStreamThatIsProducing:
    async def test_is_not_cut_off_by_the_chain_limits(self) -> None:
        async def slow(**_kwargs: object) -> AsyncIterator[tuple[str, int]]:
            for index in range(4):
                yield str(index), index
                await asyncio.sleep(BUDGET / 2)

        service = _service(SimpleNamespace(generate_stream=slow))
        assert await _stream(service) == "0123"

    async def test_an_agent_turn_is_not_restarted_elsewhere(self) -> None:
        """Its text is on screen: another provider would write it twice."""

        async def slow(*_args: object, **_kwargs: object) -> AsyncIterator[object]:
            for index in range(4):
                yield TextDelta(str(index))
                await asyncio.sleep(BUDGET / 2)
            yield StreamEnd(LLMResult(text="0123", tokens_used=9))

        primary = _Fake("ollama")
        primary.supports_streaming_tools = True  # type: ignore[attr-defined]
        primary.generate_messages_stream = slow  # type: ignore[attr-defined]
        secondary = _Fake("openai")
        shown: list[str] = []
        with _behind(_service(secondary, name="openai", chain="")):
            result = await _service(primary).generate_messages(
                [Message.user("q")], on_text=shown.append
            )
        assert result.text == "0123"
        assert shown == ["0", "1", "2", "3"]
        assert secondary.calls == 0


@pytest.fixture
def waits(monkeypatch) -> list[float]:
    """Backoff delays, recorded instead of slept."""
    delays: list[float] = []

    async def sleep(seconds: float) -> None:
        delays.append(seconds)

    # By module object: the package exports the decorator under the same name.
    module = sys.modules["baselith.core.resilience.retry"]
    monkeypatch.setattr(module, "asyncio", SimpleNamespace(sleep=sleep))
    return delays


class TestOpeningAStream:
    @staticmethod
    def _refusing(*failures: Exception) -> tuple[SimpleNamespace, AsyncMock]:
        """Fails once per exception given, then answers."""
        remaining = list(failures)
        opened = AsyncMock()

        async def stream(**_kwargs: object) -> AsyncIterator[tuple[str, int]]:
            await opened()
            if remaining:
                raise remaining.pop(0)
            yield "answer", 5

        return SimpleNamespace(generate_stream=stream), opened

    async def test_is_retried_on_a_rate_limit(self, waits) -> None:
        provider, opened = self._refusing(
            LLMRateLimitError("429", retry_after=7.0), LLMRateLimitError("429")
        )
        assert await _stream(_service(provider, chain="")) == "answer"
        assert opened.await_count == 3
        assert waits[0] == 7.0, "the provider said how long to wait"

    async def test_recognises_a_rate_limit_by_its_text(self, waits) -> None:
        provider, opened = self._refusing(RuntimeError("HTTP 429: too many requests"))
        assert await _stream(_service(provider, chain="")) == "answer"
        assert opened.await_count == 2

    async def test_gives_up_after_three_attempts(self, waits) -> None:
        provider, opened = self._refusing(*[LLMRateLimitError("429")] * 5)
        with pytest.raises(LLMProviderError, match="429"):
            await _stream(_service(provider, chain=""))
        assert opened.await_count == 3

    @pytest.mark.parametrize("failure", [LLMTimeoutError, LLMConnectionError])
    async def test_does_not_make_the_reader_wait_twice(self, waits, failure) -> None:
        provider, opened = self._refusing(failure("no answer"))
        with _behind(_service(_Fake("openai"), name="openai", chain="")):
            assert await _stream(_service(provider)) == "answer"
        assert opened.await_count == 1
        assert waits == []

    async def test_an_interrupted_wait_gives_the_probe_slot_back(self) -> None:
        """A client that disconnects during the probe of a half-open circuit."""
        breaker = get_circuit_breaker("ollama_provider")
        breaker._state = CircuitState.HALF_OPEN
        primary = _Fake("ollama", hangs=True)
        service = _service(primary, chain="")
        for _ in range(breaker.half_open_max + 1):
            task = asyncio.create_task(_stream(service))
            await asyncio.sleep(0.01)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        primary.hangs = False
        assert await _stream(service) == "answer"
        assert breaker.state == CircuitState.CLOSED
