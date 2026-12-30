"""Every pre-call token estimate must name the model it is estimating for.

``estimate_tokens_async(text, model)`` applies the Claude tokenizer factor and,
when ``BASELITH_EXACT_TOKEN_COUNTING`` is on, the exact count — both keyed on
the model id. The five generation paths called it with the text alone, so
neither ever applied: a Claude prompt was budgeted at the uncalibrated
OpenAI-tokenizer count and the exact-counting switch did nothing.

Each test drives one path, lets the spy record the call and stops the path
there (the provider is never reached).
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from baselith.core.services.llm.exceptions import StreamInterruptedError
from baselith.core.services.llm.message_runtime import generate_messages
from baselith.core.services.llm.messages import Message
from baselith.core.services.llm.service import LLMService
from baselith.core.services.llm.stream_events import generate_stream_events
from baselith.core.services.llm.structured import generate_structured

pytestmark = [pytest.mark.unit]

MODEL = "claude-opus-5"


class _Stop(Exception):
    """Raised by the spy: the estimate is all these tests need."""


@pytest.fixture(autouse=True)
def _isolated_token_ledger():
    """Keep token reports out of the process-wide cost context."""
    from baselith.core.middleware.cost_control import _cost_context

    token = _cost_context.set(None)
    try:
        yield
    finally:
        _cost_context.reset(token)


def _service(*, native: bool = False, messages: bool = False) -> LLMService:
    with patch("baselith.core.services.llm.service.get_llm_config") as config:
        config.return_value = Mock(
            # The provider is replaced below; only the model id matters here.
            provider="openai",
            model=MODEL,
            enable_cache=False,
            fallback_chain="",
            max_concurrent_requests=0,
            enable_native_tools=native or messages,
            thinking_enabled=False,
            max_tokens=None,
        )
        service = LLMService()
    service.semantic_cache = None
    service.provider = SimpleNamespace(
        supports_native_tools=native or messages,
        supports_messages=messages,
    )
    service.cost_tracker = None
    return service


def _spy() -> AsyncMock:
    return AsyncMock(side_effect=_Stop)


async def test_the_text_path_passes_the_model():
    spy = _spy()
    with patch("baselith.core.services.llm._generation.estimate_tokens_async", spy):
        # The text path wraps any failure in LLMProviderError.
        with pytest.raises(Exception):
            await _service().generate_response("q", model=MODEL)
    spy.assert_awaited_once_with("q", MODEL)


async def test_the_streaming_path_passes_the_model():
    spy = _spy()
    with patch("baselith.core.services.llm._streaming.estimate_tokens_async", spy):
        with pytest.raises(_Stop):
            _ = [c async for c in _service().generate_response_stream("q", MODEL)]
    spy.assert_awaited_once_with("q", MODEL)


async def test_the_structured_path_passes_the_model():
    spy = _spy()
    with patch("baselith.core.services.llm.structured.estimate_tokens_async", spy):
        with pytest.raises(_Stop):
            await generate_structured(_service(), "q", model=MODEL)
    spy.assert_awaited_once_with("q", MODEL)


async def test_the_event_stream_path_passes_the_model():
    service = _service(native=True)

    async def _stream(*args, **kwargs):  # pragma: no cover - never reached
        yield None

    service.provider.generate_structured_stream = _stream  # type: ignore[attr-defined]
    spy = _spy()
    with patch("baselith.core.services.llm.stream_events.estimate_tokens_async", spy):
        with pytest.raises(_Stop):
            _ = [e async for e in generate_stream_events(service, "q", model=MODEL)]
    spy.assert_awaited_once_with("q", MODEL)


async def test_the_message_path_passes_the_model():
    spy = _spy()
    with patch("baselith.core.services.llm.message_runtime.estimate_tokens_async", spy):
        with pytest.raises(_Stop):
            await generate_messages(
                _service(messages=True), [Message.user("q")], model=MODEL
            )
    args = spy.await_args.args
    assert args[1] == MODEL


async def test_an_interrupted_stream_estimates_its_partial_for_the_model():
    spy = AsyncMock(return_value=7)
    interrupted = AsyncMock(
        side_effect=StreamInterruptedError("broken", partial_text="par")
    )
    with (
        patch("baselith.core.services.llm.message_runtime.estimate_tokens_async", spy),
        patch(
            "baselith.core.services.llm.fallback_runtime."
            "maybe_run_messages_with_fallback",
            interrupted,
        ),
        pytest.raises(StreamInterruptedError),
    ):
        await generate_messages(
            _service(messages=True), [Message.user("q")], model=MODEL
        )
    # The pre-call prompt estimate, then the estimate of what was streamed.
    assert len(spy.await_args_list) == 2
    assert all(call.args[1] == MODEL for call in spy.await_args_list)
