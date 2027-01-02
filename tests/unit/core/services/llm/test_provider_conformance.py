"""One contract, every provider.

What the funnel hands a provider must reach the model, and what the model or
its server answers must come back in the shared terms: text, token counts and
error classes. What a provider cannot do is in the table of
``provider_conformance_exceptions``; the rest is checked here for all of them.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any
from unittest.mock import patch

import httpx
import pytest

from baselith.core.config.services import LLMConfig
from baselith.core.resilience.circuit_breaker import CircuitState, get_circuit_breaker
from baselith.core.resilience.dependency_timeout import dependency_timeout
from baselith.core.services.llm.errors import (
    LLMClientError,
    LLMConnectionError,
    LLMRateLimitError,
    LLMServerError,
    LLMTimeoutError,
)
from baselith.core.services.llm.exceptions import LLMProviderError
from baselith.core.services.llm.providers import _unsupported
from baselith.core.services.llm.service import LLMService
from baselith.core.services.llm.tool_calling import LLMToolSpec, ResponseFormat
from baselith.core.services.llm.usage import CallUsage, Usage
from tests.unit.core.services.llm.provider_conformance_exceptions import EXCEPTIONS
from tests.unit.core.services.llm.provider_conformance_harness import (
    FAMILIES,
    TARGETS,
    Target,
)
from tests.unit.core.services.llm.provider_conformance_wire import (
    ANSWERED_BY,
    INPUT_TOKENS,
    OUTPUT_TOKENS,
    Sent,
    World,
)

pytestmark = pytest.mark.unit

SAMPLING = {"temperature": 0.3, "max_tokens": 321, "top_p": 0.8, "seed": 42}
CAPABILITIES = {
    *SAMPLING,
    "http_errors",
    "release",
    "response_model",
    "retry_after",
    "silence",
    "structured",
    "usage",
}
TOTAL = INPUT_TOKENS + OUTPUT_TOKENS
SCHEMA = {"type": "object", "properties": {"city": {"type": "string"}}}


@contextmanager
def conforms(target: Target, capability: str) -> Iterator[None]:
    """A check that passes, unless the table says it cannot; then it must not."""
    reason = EXCEPTIONS.get((target.name, capability))
    if reason is None:
        yield
        return
    try:
        yield
    except AssertionError:
        return
    pytest.fail(f"{target.name} does {capability}: drop it from the table ({reason})")


@dataclass
class Call:
    """A provider on a prepared world, and the calls a test makes."""

    target: Target
    provider: Any
    world: World
    sink: list[Usage] = field(default_factory=list)

    def _kwargs(self, kwargs: dict[str, Any]) -> dict[str, Any]:
        return {"usage_sink": self.sink, **self.target.extra, **kwargs}

    def stream(self, **kwargs: Any) -> Any:
        return self.provider.generate_stream(
            "the question", self.target.model, **self._kwargs(kwargs)
        )

    async def run(self, mode: str, **kwargs: Any) -> tuple[str, int]:
        """The whole answer and its token total, by any of the three calls."""
        if mode == "stream":
            pieces = [piece async for piece in self.stream(**kwargs)]
            return "".join(text for text, _ in pieces), pieces[-1][1]
        if mode == "structured":
            kwargs.setdefault("tools", [LLMToolSpec("find", "finds", SCHEMA)])
            result = await self.provider.generate_structured(
                "the question", self.target.model, **self._kwargs(kwargs)
            )
            return result.text, result.tokens_used
        answer: tuple[str, int] = await self.provider.generate(
            "the question", self.target.model, **self._kwargs(kwargs)
        )
        return answer

    @property
    def sent(self) -> Sent:
        (sent,) = self.world.sent
        return sent


@pytest.fixture
def warned(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Parameters reported as not supported, in order."""
    names: list[str] = []

    class _Logger:
        def warning(self, event: str, *, extra: dict[str, str]) -> None:
            assert event == "llm_parameter_not_supported"
            names.append(extra["parameter"])

    monkeypatch.setattr(_unsupported, "logger", _Logger())
    monkeypatch.setattr(_unsupported, "_reported", set())
    return names


def _ids(target: Target) -> str:
    return target.name


@pytest.fixture(params=TARGETS, ids=_ids)
def call(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Call:
    world = World()
    return Call(request.param, request.param.build(world, monkeypatch), world)


def _modes(call: Call) -> list[str]:
    native = ["structured"] if call.provider.supports_native_tools else []
    return ["generate", "stream", *native]


@pytest.fixture(params=["generate", "stream", "structured"])
def mode(request: pytest.FixtureRequest, call: Call) -> str:
    if request.param not in _modes(call):
        pytest.skip("no native structured call; see TestStructured")
    return str(request.param)


async def test_the_instructions_and_the_prompt_arrive(call: Call, mode: str) -> None:
    await call.run(mode, system="answer in French")

    assert call.sent.system == "answer in French"
    assert call.sent.prompt == "the question"


async def test_no_instructions_send_no_system_prompt(call: Call, mode: str) -> None:
    await call.run(mode)

    assert not call.sent.system
    assert call.sent.prompt == "the question"


@pytest.mark.parametrize("name", SAMPLING)
@pytest.mark.parametrize("target", [*TARGETS, *FAMILIES], ids=_ids)
async def test_a_sampling_parameter_arrives_or_is_reported(
    target: Target, name: str, warned: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    listed = (target.name, name) in EXCEPTIONS
    call = Call(target, target.build(world := World(), monkeypatch), world)

    for mode in _modes(call):
        world.sent.clear()
        await call.run(mode, **{name: SAMPLING[name]})
        with conforms(target, name):
            assert getattr(call.sent, name) == SAMPLING[name], mode

    assert warned == ([name] if listed else [])  # once, not once per call


class TestErrors:
    @pytest.mark.parametrize(
        ("status", "expected"),
        [(429, LLMRateLimitError), (500, LLMServerError), (404, LLMClientError)],
    )
    async def test_a_status_has_one_class(
        self, call: Call, mode: str, status: int, expected: type[Exception]
    ) -> None:
        call.world.failure = status
        with conforms(call.target, "http_errors"):
            error = await _error(call, mode)
            assert type(error) is expected
            assert getattr(error, "status_code", None) == status

    async def test_a_rate_limit_says_when_to_come_back(
        self, call: Call, mode: str
    ) -> None:
        call.world.failure = 429
        with conforms(call.target, "retry_after"):
            assert getattr(await _error(call, mode), "retry_after", None) == 7

    @pytest.mark.parametrize(
        ("failure", "expected"),
        [
            (httpx.ConnectError("refused"), LLMConnectionError),
            (httpx.ReadTimeout("slow"), LLMTimeoutError),
        ],
    )
    async def test_a_broken_connection_is_told_from_a_slow_one(
        self, call: Call, mode: str, failure: Exception, expected: type[Exception]
    ) -> None:
        call.world.failure = failure
        assert type(await _error(call, mode)) is expected

    async def test_an_unknown_failure_is_still_a_provider_error(
        self, call: Call, mode: str
    ) -> None:
        call.world.failure = RuntimeError("boom")
        assert isinstance(await _error(call, mode), LLMProviderError)


async def _error(call: Call, mode: str) -> Exception | None:
    """What the call raises, or ``None``."""
    try:
        await asyncio.wait_for(call.run(mode), timeout=5)
    except Exception as exc:
        return exc
    return None


class TestBreaker:
    async def test_an_outage_opens_it(self, call: Call, mode: str) -> None:
        breaker = get_circuit_breaker(call.target.breaker)
        call.world.failure = httpx.ConnectError("refused")
        for _ in range(breaker.fail_max):
            assert breaker.state == CircuitState.CLOSED
            await _error(call, mode)
        assert breaker.state == CircuitState.OPEN

    async def test_a_refused_request_is_not_an_outage(
        self, call: Call, mode: str
    ) -> None:
        breaker = get_circuit_breaker(call.target.breaker)
        call.world.failure = 404
        with conforms(call.target, "http_errors"):
            for _ in range(breaker.fail_max):
                assert await _error(call, mode) is not None
        assert breaker.state == CircuitState.CLOSED


async def test_the_reported_usage_is_the_count(call: Call, mode: str) -> None:
    _, total = await call.run(mode)

    with conforms(call.target, "usage"):
        assert total == TOTAL
        assert call.sink[-1].input_tokens == INPUT_TOKENS
        assert call.sink[-1].output_tokens == OUTPUT_TOKENS
        assert len(call.sink) == 1


async def test_the_model_that_answered_is_told(call: Call, mode: str) -> None:
    call.sink = sink = CallUsage()
    await call.run(mode)

    with conforms(call.target, "response_model"):
        assert sink.response_model == ANSWERED_BY


class TestStreaming:
    async def test_the_text_comes_whole_with_a_running_count(self, call: Call) -> None:
        call.world.texts = ("Hel", "lo ", "world")
        pieces = [piece async for piece in call.stream()]

        assert "".join(text for text, _ in pieces) == "Hello world"
        running = [count for text, count in pieces if text]
        assert running == sorted(running)
        assert running[0] > 0

    async def test_closed_early_it_lets_the_server_go(self, call: Call) -> None:
        call.world.endless = call.target.name != "huggingface_local"
        stream = call.stream()
        await anext(stream)
        await stream.aclose()

        with conforms(call.target, "release"):
            for _ in range(200):
                if call.world.released:
                    break
                await asyncio.sleep(0.005)
            assert call.world.released

    async def test_reasoning_without_text_is_a_sign_of_life(self, call: Call) -> None:
        await call.run("stream")  # what loads on first use is not the model's time
        call.world.thinking, call.world.pause, limit = 10, 0.06, 0.4
        assert call.world.thinking * call.world.pause > limit
        with conforms(call.target, "silence"):
            async with dependency_timeout(limit):
                text, _ = await anext(call.stream())
            assert text == "Hel"
            assert call.world.thought == call.world.thinking


class TestStructured:
    async def test_a_schema_reaches_the_server_or_the_call_raises(
        self, call: Call
    ) -> None:
        call.world.texts = ('{"city": "Rome"}',)
        try:
            await call.run(
                "structured",
                tools=None,
                response_format=ResponseFormat(schema=SCHEMA, name="Place"),
            )
        except NotImplementedError:
            assert not call.provider.supports_native_tools
            assert (call.target.name, "structured") in EXCEPTIONS
            return
        assert (call.target.name, "structured") not in EXCEPTIONS
        assert '"city"' in call.sent.raw

    async def test_without_a_native_call_the_service_puts_it_in_the_instructions(
        self, call: Call
    ) -> None:
        if call.provider.supports_native_tools:
            pytest.skip("the schema goes in a field of its own")
        call.world.texts = ('{"city": "Rome"}',)
        config = LLMConfig(provider="huggingface", model=call.target.model)
        with patch.object(LLMService, "_create_provider", return_value=call.provider):
            service = LLMService(config=config, enable_cache=False)

        result = await service.generate(
            "the question",
            system_prompt="answer in French",
            tools=[LLMToolSpec("find_it", "finds", SCHEMA)],
            response_format=ResponseFormat(schema=SCHEMA, name="Place"),
        )

        assert result.text == '{"city": "Rome"}'
        for instruction in ("answer in French", "find_it", '"city"'):
            assert instruction in (call.world.sent[0].system or "")


def test_the_table_names_what_is_checked() -> None:
    names = {target.name for target in [*TARGETS, *FAMILIES]}
    assert {target for target, _ in EXCEPTIONS} <= names
    assert {capability for _, capability in EXCEPTIONS} <= CAPABILITIES
    assert all(EXCEPTIONS.values())
