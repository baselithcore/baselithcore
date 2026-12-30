"""A turn that takes longer than the read timeout is read to its end.

The buffered call waited for a whole reply on a silent connection, so a turn
longer than ``LLM_REQUEST_TIMEOUT`` was cut off, billed, and sent again until the
retries ran out. These tests drive the real SDK client against a local server
that writes slowly: a mock would agree with whatever the provider does.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import pytest

from baselith.core.services.llm.errors import (
    LLMClientError,
    LLMConnectionError,
    LLMRateLimitError,
    LLMServerError,
    LLMTimeoutError,
    is_retryable,
)
from baselith.core.services.llm.exceptions import LLMProviderError
from baselith.core.services.llm.messages import Message
from baselith.core.services.llm.providers import _anthropic_create
from baselith.core.services.llm.providers.anthropic_provider import AnthropicProvider
from baselith.core.services.llm.usage import Usage

pytest.importorskip("anthropic")
pytestmark = pytest.mark.unit

MODEL = "claude-opus-5-6"
READ_TIMEOUT = 0.4

Write = Callable[[str, dict[str, Any]], Awaitable[None]]
Script = Callable[[Write], Awaitable[None]]


async def _open(write: Write) -> None:
    await write(
        "message_start",
        {
            "message": {
                "id": "msg_1",
                "type": "message",
                "role": "assistant",
                "model": MODEL,
                "content": [],
                "stop_reason": None,
                "stop_sequence": None,
                "usage": {"input_tokens": 100, "output_tokens": 1},
            }
        },
    )


async def _close(write: Write, stop_reason: str = "end_turn") -> None:
    await write(
        "message_delta",
        {
            "delta": {"stop_reason": stop_reason, "stop_sequence": None},
            "usage": {"output_tokens": 42},
        },
    )
    await write("message_stop", {})


async def _text(write: Write, text: str) -> None:
    await write(
        "content_block_start",
        {"index": 0, "content_block": {"type": "text", "text": ""}},
    )
    for word in text.split(" "):
        await write(
            "content_block_delta",
            {"index": 0, "delta": {"type": "text_delta", "text": word + " "}},
        )
    await write("content_block_stop", {"index": 0})


class _Server:
    """Answers every request with one scripted event stream, and counts them."""

    def __init__(self, script: Script) -> None:
        self.script = script
        self.requests: list[dict[str, Any]] = []

    async def handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        head = (await reader.readuntil(b"\r\n\r\n")).decode().lower()
        length = int(head.split("content-length: ")[1].split("\r\n")[0])
        self.requests.append(json.loads(await reader.readexactly(length)))
        writer.write(
            b"HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\n"
            b"connection: close\r\n\r\n"
        )

        async def write(event: str, data: dict[str, Any]) -> None:
            body = json.dumps({"type": event, **data})
            writer.write(f"event: {event}\ndata: {body}\n\n".encode())
            await writer.drain()

        try:
            await self.script(write)
        except (ConnectionError, asyncio.CancelledError):
            pass
        finally:
            writer.close()


Start = Callable[[Script], Awaitable[tuple[AnthropicProvider, _Server]]]


@pytest.fixture
async def start() -> AsyncIterator[Start]:
    import anthropic
    import httpx

    opened: list[Any] = []

    async def _start(script: Script) -> tuple[AnthropicProvider, _Server]:
        server = _Server(script)
        listener = await asyncio.start_server(server.handle, "127.0.0.1", 0)
        port = listener.sockets[0].getsockname()[1]
        provider = AnthropicProvider(api_key="k", request_timeout=READ_TIMEOUT)
        provider.client = anthropic.AsyncAnthropic(
            api_key="k",
            base_url=f"http://127.0.0.1:{port}",
            max_retries=0,
            timeout=httpx.Timeout(READ_TIMEOUT, connect=2.0),
        )
        opened.extend((provider, listener))
        return provider, server

    yield _start
    for item in opened:
        closed = item.close()
        if closed is not None:
            await closed


async def _thinks_for_longer_than_the_timeout(write: Write) -> None:
    await _open(write)
    for _ in range(6):
        await asyncio.sleep(READ_TIMEOUT / 3)
        await write("ping", {})
    await _text(write, "the long answer")
    await _close(write)


async def test_a_long_turn_is_sent_once_and_comes_back_whole(start: Start) -> None:
    provider, server = await start(_thinks_for_longer_than_the_timeout)
    sink: list[Usage] = []

    text, tokens = await provider.generate("q", MODEL, usage_sink=sink)

    assert text == "the long answer"
    assert (sink[0].input_tokens, sink[0].output_tokens) == (100, 42)
    assert tokens == 142
    assert [r["stream"] for r in server.requests] == [True]


async def test_a_long_tool_turn_is_parsed_and_can_be_replayed(start: Start) -> None:
    async def script(write: Write) -> None:
        await _open(write)
        await write(
            "content_block_start",
            {
                "index": 0,
                "content_block": {
                    "type": "tool_use",
                    "id": "toolu_1",
                    "name": "search",
                    "input": {},
                },
            },
        )
        for part in ('{"q": "a', ' b", "n"', ": 3}"):
            await asyncio.sleep(READ_TIMEOUT / 2)
            await write(
                "content_block_delta",
                {
                    "index": 0,
                    "delta": {"type": "input_json_delta", "partial_json": part},
                },
            )
        await write("content_block_stop", {"index": 0})
        await _close(write, "tool_use")

    provider, server = await start(script)
    history = [Message.user("find it")]

    result = await provider.generate_messages(history, MODEL)
    await provider.generate_messages([*history, result.message], MODEL)

    assert [(c.name, c.arguments) for c in result.tool_calls] == [
        ("search", {"q": "a b", "n": 3})
    ]
    assert server.requests[1]["messages"][1] == {
        "role": "assistant",
        "content": [
            {
                "type": "tool_use",
                "id": "toolu_1",
                "name": "search",
                "input": {"q": "a b", "n": 3},
            }
        ],
    }


async def test_a_server_that_goes_silent_times_out(start: Start) -> None:
    async def script(write: Write) -> None:
        await _open(write)
        await asyncio.sleep(READ_TIMEOUT * 4)

    provider, _ = await start(script)

    with pytest.raises(LLMTimeoutError):
        await provider.generate("q", MODEL)


async def test_half_an_answer_is_not_an_answer(start: Start) -> None:
    async def script(write: Write) -> None:
        await _open(write)
        await _text(write, "the first half")  # then the connection closes

    provider, _ = await start(script)

    with pytest.raises(LLMConnectionError, match="before the answer was complete"):
        await provider.generate("q", MODEL)
    with pytest.raises(LLMConnectionError, match="before the answer was complete"):
        async for _ in provider.generate_messages_stream([Message.user("q")], MODEL):
            pass


@pytest.mark.parametrize(
    ("kind", "expected", "retried"),
    [
        ("overloaded_error", LLMServerError, True),
        ("api_error", LLMServerError, True),
        ("rate_limit_error", LLMRateLimitError, True),
        ("invalid_request_error", LLMClientError, False),
        ("something_new", LLMProviderError, False),
    ],
)
async def test_an_error_inside_the_stream_keeps_its_meaning(
    start: Start, kind: str, expected: type[Exception], retried: bool
) -> None:
    async def script(write: Write) -> None:
        await _open(write)
        await write("error", {"error": {"type": kind, "message": "m"}})

    provider, _ = await start(script)

    with pytest.raises(expected) as caught:
        await provider.generate("q", MODEL)
    assert is_retryable(caught.value) is retried


async def test_a_turn_that_never_ends_is_given_up_and_not_repeated(
    start: Start, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_anthropic_create, "_turn_ceiling", lambda *_: 0.5)

    async def script(write: Write) -> None:
        await _open(write)
        while True:
            await asyncio.sleep(0.05)
            await write("ping", {})

    provider, _ = await start(script)

    with pytest.raises(LLMProviderError, match="time ran out") as caught:
        await provider.generate("q", MODEL)
    assert not isinstance(caught.value, LLMConnectionError)
    assert not is_retryable(caught.value)


@pytest.mark.parametrize(
    ("max_tokens", "timeout", "ceiling"),
    [(16_000, 120.0, 600.0), (64_000, 120.0, 1800.0), (None, 900.0, 900.0)],
)
def test_the_ceiling_grows_with_the_output(
    max_tokens: int | None, timeout: float, ceiling: float
) -> None:
    request = {} if max_tokens is None else {"max_tokens": max_tokens}
    assert _anthropic_create._turn_ceiling(request, timeout) == ceiling
