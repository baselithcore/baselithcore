"""Text-only streaming on the Responses provider, and what is not streamed.

Events are built with the SDK's own event models, so the attribute access the
stream reader performs is the one the live stream exposes.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from openai.types.responses import (
    ResponseCompletedEvent,
    ResponseErrorEvent,
    ResponseFailedEvent,
    ResponseIncompleteEvent,
    ResponseTextDeltaEvent,
)

from baselith.core.services.llm._message_stream import can_stream_turn
from baselith.core.services.llm._message_types import Message
from baselith.core.services.llm.errors import (
    LLMRateLimitError,
    LLMRefusalError,
    LLMServerError,
)
from baselith.core.services.llm.exceptions import LLMProviderError
from baselith.core.services.llm.usage import Usage
from tests.unit.core.services.llm.openai_responses_support import (
    MODEL,
    make_provider,
    raw,
    sent,
)

pytestmark = pytest.mark.unit


def _delta(text: str, seq: int) -> ResponseTextDeltaEvent:
    return ResponseTextDeltaEvent.model_validate(
        {
            "type": "response.output_text.delta",
            "content_index": 0,
            "delta": text,
            "item_id": "msg_1",
            "logprobs": [],
            "output_index": 0,
            "sequence_number": seq,
        }
    )


def _final(kind: str, fixture: str, seq: int = 99) -> Any:
    event_type = {
        "response.completed": ResponseCompletedEvent,
        "response.incomplete": ResponseIncompleteEvent,
        "response.failed": ResponseFailedEvent,
    }[kind]
    return event_type.model_validate(
        {"type": kind, "sequence_number": seq, "response": raw(fixture)}
    )


class _Stream:
    """An async-iterable event stream with a ``close`` that records its call."""

    def __init__(self, events: list[Any]) -> None:
        self._events = events
        self.close = AsyncMock()

    def __aiter__(self):
        async def _gen():
            for event in self._events:
                yield event

        return _gen()


def _provider(events: list[Any]):
    provider, client = make_provider()
    stream = _Stream(events)
    client.responses.create.side_effect = None
    client.responses.create.return_value = stream
    return provider, client, stream


async def _collect(provider, **kwargs):
    return [c async for c in provider.generate_stream("hello", MODEL, **kwargs)]


@pytest.mark.asyncio
class TestTextStream:
    async def test_deltas_stream_then_the_billed_total_replaces_the_estimate(self):
        provider, client, stream = _provider(
            [
                _delta("Paris is ", 1),
                _delta("the capital ", 2),
                _delta("of France.", 3),
                _final("response.completed", "text_only"),
            ]
        )

        chunks = await _collect(provider)

        assert [c for c, _ in chunks[:-1]] == [
            "Paris is ",
            "the capital ",
            "of France.",
        ]
        running = [t for _, t in chunks[:-1]]
        assert running == sorted(running)
        assert chunks[-1] == ("", 29)  # input 20 + output 9, as metered
        assert sent(client)["stream"] is True
        assert sent(client)["store"] is False
        stream.close.assert_awaited()

    async def test_the_final_usage_is_published_once(self):
        provider, _, _ = _provider(
            [_delta("x", 1), _final("response.completed", "reasoning_function_call")]
        )
        sink: list[Usage] = []

        await _collect(provider, usage_sink=sink)

        assert sink == [Usage(input_tokens=20, output_tokens=64, cache_read_tokens=100)]

    async def test_an_incomplete_response_still_ends_the_stream_with_its_usage(self):
        provider, _, _ = _provider(
            [
                _delta("par", 1),
                _final("response.incomplete", "incomplete_content_filter"),
            ]
        )

        with pytest.raises(LLMRefusalError):
            await _collect(provider)

        provider, _, _ = _provider(
            [
                _delta("par", 1),
                _final("response.incomplete", "incomplete_content_filter"),
            ]
        )
        chunks = await _collect(provider, allow_refusal=True)
        assert chunks[-1][1] == 34

    async def test_a_truncated_stream_is_logged_not_raised(self):
        from unittest.mock import patch

        provider, _, _ = _provider(
            [_final("response.incomplete", "incomplete_max_output_tokens")]
        )

        with patch(
            "baselith.core.services.llm.providers._openai_responses_stream.logger"
        ) as log:
            chunks = await _collect(provider)

        assert chunks == [("", 46)]
        assert log.warning.call_args.args[0] == "llm_response_truncated"

    async def test_a_refusal_raises_unless_allowed(self):
        provider, _, _ = _provider([_final("response.completed", "refusal")])

        with pytest.raises(LLMRefusalError):
            await _collect(provider)

    async def test_the_effort_hint_reaches_the_streamed_request(self):
        provider, client, _ = _provider([_final("response.completed", "text_only")])

        await _collect(provider, effort="high", system="be brief", max_tokens=50)

        request = sent(client)
        assert request["reasoning"] == {"effort": "high"}
        assert request["instructions"] == "be brief"
        assert request["max_output_tokens"] == 50


@pytest.mark.asyncio
class TestStreamFailures:
    async def test_a_failed_event_is_raised_as_the_neutral_error(self):
        provider, _, stream = _provider(
            [_delta("a", 1), _final("response.failed", "failed_rate_limit")]
        )

        with pytest.raises(LLMRateLimitError):
            await _collect(provider)

        stream.close.assert_awaited()

    async def test_an_error_event_is_raised_by_its_code(self):
        event = ResponseErrorEvent.model_validate(
            {
                "type": "error",
                "code": "server_error",
                "message": "upstream hiccup",
                "param": None,
                "sequence_number": 2,
            }
        )
        provider, _, _ = _provider([_delta("a", 1), event])

        with pytest.raises(LLMServerError):
            await _collect(provider)

    async def test_a_stream_with_no_final_event_is_an_error(self):
        provider, _, _ = _provider([_delta("a", 1)])

        with pytest.raises(LLMProviderError, match="without a final event"):
            await _collect(provider)

    async def test_a_dead_stream_that_refuses_to_close_does_not_mask_the_result(self):
        provider, _, stream = _provider(
            [_delta("a", 1), _final("response.completed", "text_only")]
        )
        stream.close.side_effect = RuntimeError("already closed")

        chunks = await _collect(provider)

        assert chunks[-1][0] == ""


@pytest.mark.asyncio
class TestStreamingWithToolsIsNotAvailable:
    async def test_the_provider_declares_it_and_the_agent_loop_stays_buffered(self):
        provider, _ = make_provider()
        service = SimpleNamespace(
            config=SimpleNamespace(stream_agent_text=True), provider=provider
        )

        assert provider.supports_streaming_tools is False
        assert can_stream_turn(service, {}) is False

    async def test_a_direct_call_says_so_instead_of_returning_nothing(self):
        provider, client = make_provider()

        with pytest.raises(NotImplementedError, match="LLM_OPENAI_API=chat"):
            provider.generate_messages_stream([Message.user("hi")], MODEL)

        client.responses.create.assert_not_called()
        client.chat.completions.create.assert_not_called()
