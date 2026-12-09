"""``AnthropicProvider.generate_messages_stream``: the agent's text, token by token.

The buffered message turn (``generate_messages``) waits for the whole reply; a
typed agent on Anthropic therefore wrote its answer out in one piece at the end
while the same agent on OpenAI streamed. This is the streaming twin: the same
request (so the prompt cache sees the same prefix), text deltas as they arrive,
tool calls whole on the final result, usage booked once.

Events and the final message are the SDK's own types, not hand-built doubles.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from anthropic.types import (
    InputJSONDelta,
    RawContentBlockDeltaEvent,
    RawContentBlockStartEvent,
    TextBlock,
    TextDelta,
    ToolUseBlock,
)
from anthropic.types import Message as AnthropicMessage
from anthropic.types import Usage as AnthropicUsage

from baselith.core.services.llm._message_stream import can_stream_turn
from baselith.core.services.llm.messages import Message
from baselith.core.services.llm.stream_events import StreamEnd
from baselith.core.services.llm.stream_events import TextDelta as TextEvent
from baselith.core.services.llm.tool_calling import LLMToolSpec

MODEL = "claude-sonnet-4-5"
HISTORY = [Message.user("what time is it?")]
TOOL = LLMToolSpec(name="clock", description="time", parameters={"type": "object"})


def text_delta(text: str, index: int = 0) -> RawContentBlockDeltaEvent:
    return RawContentBlockDeltaEvent(
        type="content_block_delta",
        index=index,
        delta=TextDelta(type="text_delta", text=text),
    )


def final_message(
    content: list[Any], *, stop: str = "end_turn", **usage: int
) -> AnthropicMessage:
    return AnthropicMessage(
        id="msg_1",
        type="message",
        role="assistant",
        model=MODEL,
        content=content,
        stop_reason=stop,
        stop_sequence=None,
        usage=AnthropicUsage(
            **{"input_tokens": 10, "output_tokens": 5, **usage},
        ),
    )


class _Stream:
    def __init__(self, events: list[Any], final: Any, fail: Exception | None = None):
        self._events, self._final, self._fail = events, final, fail

    def __aiter__(self) -> _Stream:
        self._it = iter(self._events)
        return self

    async def __anext__(self) -> Any:
        if self._fail is not None:
            raise self._fail
        try:
            return next(self._it)
        except StopIteration:
            raise StopAsyncIteration from None

    async def get_final_message(self) -> Any:
        return self._final


def _provider(turns: list[_Stream]):
    client = MagicMock()
    managers = []
    for turn in turns:
        manager = MagicMock()
        manager.__aenter__ = AsyncMock(return_value=turn)
        manager.__aexit__ = AsyncMock(return_value=False)
        managers.append(manager)
    client.messages.stream.side_effect = managers
    client.messages.create = AsyncMock(return_value=turns[0]._final)
    with patch(
        "baselith.core.services.llm.providers.anthropic_provider.anthropic"
    ) as mock_anthropic:
        mock_anthropic.AsyncAnthropic.return_value = client
        mock_anthropic.NOT_GIVEN = "not_given"
        from baselith.core.services.llm.providers.anthropic_provider import (
            AnthropicProvider,
        )

        provider = AnthropicProvider(api_key="sk-ant-test")
        provider._ensure_client()
        return provider, client


async def _collect(provider: Any, **kwargs: Any) -> list[Any]:
    return [
        e
        async for e in provider.generate_messages_stream(
            HISTORY, MODEL, system="be brief", **kwargs
        )
    ]


@pytest.mark.asyncio
async def test_text_arrives_as_deltas_then_one_final_result() -> None:
    final = final_message([TextBlock(type="text", text="It is noon.")])
    provider, _ = _provider(
        [_Stream([text_delta("It is "), text_delta("noon.")], final)]
    )

    events = await _collect(provider)

    assert [e.text for e in events if isinstance(e, TextEvent)] == ["It is ", "noon."]
    end = events[-1]
    assert isinstance(end, StreamEnd) and events.count(end) == 1
    assert end.result.text == "It is noon."
    assert end.result.stop_reason == "end_turn"
    assert end.result.message is not None  # the assistant turn, for replay
    assert end.result.usage.input_tokens == 10 and end.result.usage.output_tokens == 5


@pytest.mark.asyncio
async def test_tool_calls_are_delivered_whole_never_as_text() -> None:
    call = ToolUseBlock(type="tool_use", id="tu_1", name="clock", input={"tz": "UTC"})
    events_in = [
        RawContentBlockStartEvent(
            type="content_block_start",
            index=0,
            content_block=ToolUseBlock(
                type="tool_use", id="tu_1", name="clock", input={}
            ),
        ),
        RawContentBlockDeltaEvent(
            type="content_block_delta",
            index=0,
            delta=InputJSONDelta(type="input_json_delta", partial_json='{"tz":'),
        ),
    ]
    provider, _ = _provider(
        [_Stream(events_in, final_message([call], stop="tool_use"))]
    )

    events = await _collect(provider, tools=[TOOL])

    assert not any(isinstance(e, TextEvent) for e in events)
    result = events[-1].result
    assert [(c.id, c.name, c.arguments) for c in result.tool_calls] == [
        ("tu_1", "clock", {"tz": "UTC"})
    ]
    assert result.stop_reason == "tool_use"


@pytest.mark.asyncio
async def test_the_request_is_the_one_the_buffered_turn_sends() -> None:
    """Same messages, system, tools and cache markers: one prompt prefix."""
    final = final_message([TextBlock(type="text", text="ok")])
    provider, client = _provider([_Stream([text_delta("ok")], final)])
    # A tool block large enough to earn its own cache breakpoint.
    big_tool = LLMToolSpec(
        name="clock", description="x" * 5000, parameters={"type": "object"}
    )

    await _collect(provider, tools=[big_tool])
    await provider.generate_messages(
        HISTORY, MODEL, tools=[big_tool], system="be brief"
    )

    streamed = client.messages.stream.call_args.kwargs
    buffered = client.messages.create.call_args.kwargs
    for key in ("model", "messages", "system", "tools", "tool_choice"):
        assert streamed[key] == buffered[key], key
    assert streamed["tools"][-1]["cache_control"] == {"type": "ephemeral"}


@pytest.mark.asyncio
async def test_usage_is_published_once_to_the_sink() -> None:
    final = final_message(
        [TextBlock(type="text", text="ok")], cache_read_input_tokens=7
    )
    provider, _ = _provider([_Stream([text_delta("ok")], final)])
    sink: list[Any] = []

    await _collect(provider, usage_sink=sink)

    assert len(sink) == 1 and sink[0].cache_read_tokens == 7


@pytest.mark.asyncio
async def test_a_paused_turn_is_continued_and_the_text_keeps_streaming() -> None:
    first = _Stream(
        [text_delta("part one, ")],
        final_message(
            [TextBlock(type="text", text="part one, ")],
            stop="pause_turn",
            input_tokens=10,
            output_tokens=4,
        ),
    )
    second = _Stream(
        [text_delta("part two")],
        final_message(
            [TextBlock(type="text", text="part two")], input_tokens=12, output_tokens=3
        ),
    )
    provider, client = _provider([first, second])

    events = await _collect(provider)

    assert "".join(e.text for e in events if isinstance(e, TextEvent)) == (
        "part one, part two"
    )
    result = events[-1].result
    assert result.text == "part one, part two"
    assert result.stop_reason == "end_turn"
    assert result.usage.input_tokens == 22 and result.usage.output_tokens == 7
    resumed = client.messages.stream.call_args_list[1].kwargs["messages"]
    assert resumed[-1]["role"] == "assistant"


@pytest.mark.asyncio
async def test_a_failure_before_any_text_is_a_mapped_provider_error() -> None:
    from baselith.core.services.llm.exceptions import LLMProviderError

    provider, _ = _provider(
        [_Stream([], None, fail=ConnectionError("connection reset"))]
    )

    with pytest.raises(LLMProviderError):
        await _collect(provider)


def test_the_provider_advertises_streamed_message_turns() -> None:
    provider, _ = _provider(
        [_Stream([], final_message([TextBlock(type="text", text="x")]))]
    )
    service = MagicMock()
    service.provider = provider
    service.config.stream_agent_text = True

    assert can_stream_turn(service, {}) is True
    assert can_stream_turn(service, {"response_format": object()}) is False
