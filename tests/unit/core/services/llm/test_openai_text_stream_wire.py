"""The OpenAI-protocol text stream, driven by the real SDK over recorded bytes.

The other tests of this path fake the SDK seam. Here the SDK is the installed
one and only the network is replaced: ``httpx.MockTransport`` serves recorded
server-sent events. What is pinned is the contract between the providers and
the SDK — the shape a chunk arrives in, where a refused request and a failing
stream raise, and that a stream nobody finishes reading is closed.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import subprocess
import sys
from collections.abc import AsyncIterator
from typing import Any

import httpx
import openai
import pytest

from baselith.core.resilience.circuit_breaker import (
    CircuitState,
    CircuitStats,
    get_circuit_breaker,
)
from baselith.core.services.llm.errors import (
    LLMClientError,
    LLMRateLimitError,
    LLMServerError,
)
from baselith.core.services.llm.exceptions import LLMProviderError
from baselith.core.services.llm.providers._openai_request import stream_chat_chunks
from baselith.core.services.llm.providers.openai_provider import OpenAIProvider
from baselith.core.services.llm.providers.vllm_provider import VLLMProvider
from baselith.core.services.llm.usage import Usage

KINDS = ["openai", "vllm"]
_HANG = object()
_DONE = b"data: [DONE]\n\n"
_USAGE = {
    "prompt_tokens": 1000,
    "completion_tokens": 50,
    "total_tokens": 1050,
    "prompt_tokens_details": {"cached_tokens": 800},
}


def _event(payload: Any) -> bytes:
    return b"data: " + json.dumps(payload).encode() + b"\n\n"


def _chunk(delta: Any, finish: str | None = None) -> dict[str, Any]:
    return {
        "id": "chatcmpl-1",
        "object": "chat.completion.chunk",
        "created": 0,
        "model": "m",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }


def _text(content: str | None, **extra: Any) -> bytes:
    return _event(_chunk({"content": content, **extra}))


def _recorded(*texts: str, usage: dict[str, Any] | None = _USAGE) -> list[bytes]:
    """A whole stream as a server sends it: role, text, finish, usage, DONE."""
    pieces = [_event(_chunk({"role": "assistant", "content": ""}))]
    pieces += [_text(text) for text in texts]
    pieces.append(_event(_chunk({}, finish="stop")))
    if usage is not None:
        pieces.append(_event({"id": "chatcmpl-1", "choices": [], "usage": usage}))
    return [*pieces, _DONE]


class _Body(httpx.AsyncByteStream):
    """A response body served one piece at a time, recording how it was read."""

    def __init__(self, pieces: list[bytes], then: Any = None) -> None:
        self._pieces = pieces
        self._then = then
        self.served = 0
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for piece in self._pieces:
            self.served += 1
            yield piece
        if isinstance(self._then, Exception):
            raise self._then
        if self._then is _HANG:
            await asyncio.Event().wait()

    async def aclose(self) -> None:
        self.closed = True


class _Server:
    """The network stand-in: answers every request, keeps what it was sent."""

    def __init__(self, body: _Body | None = None, *, status: int = 200) -> None:
        self.body = body
        self.status = status
        self.requests: list[httpx.Request] = []
        self.client = openai.AsyncOpenAI(
            api_key="sk-test",
            base_url="http://llm.test/v1",
            max_retries=0,
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(self._answer)),
        )

    def _answer(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.body is None:
            error = {"message": "refused", "type": "test", "code": None}
            return httpx.Response(
                self.status, json={"error": error}, headers={"retry-after": "7"}
            )
        return httpx.Response(
            self.status, headers={"content-type": "text/event-stream"}, stream=self.body
        )

    @property
    def sent(self) -> dict[str, Any]:
        """The JSON body of the one request made."""
        (request,) = self.requests
        sent: dict[str, Any] = json.loads(request.content)
        return sent

    def provider(self, kind: str) -> Any:
        """A real provider whose SDK client talks to this server."""
        if kind == "vllm":
            vllm = VLLMProvider(api_base="http://gpu.test:8000")
            vllm._clients[vllm.endpoints[0]] = self.client
            return vllm
        provider = OpenAIProvider(api_key="sk-test")
        provider.client = self.client
        return provider


def _live(kind: str) -> dict[str, Any]:
    """Kwargs that make the stream piece-by-piece on either provider.

    vLLM holds text back until it knows it is not inline reasoning; a request
    with the template's thinking off has none to wait for.
    """
    if kind == "vllm":
        return {"extra_body": {"chat_template_kwargs": {"enable_thinking": False}}}
    return {}


@pytest.fixture(autouse=True)
def _fresh_breakers():
    def _close() -> None:
        for name in ("vllm_provider", "openai_provider"):
            breaker = get_circuit_breaker(name)
            breaker._state = CircuitState.CLOSED
            breaker._stats = CircuitStats()
            breaker._half_open_attempts = 0

    _close()
    yield
    _close()


async def _settle(body: _Body) -> None:
    """Give generators that were dropped, not closed, their turn to finalize."""
    for _ in range(50):
        if body.closed:
            return
        await asyncio.sleep(0)


class TestWhatArrives:
    @pytest.mark.parametrize("kind", KINDS)
    async def test_tokens_come_in_order_and_the_response_is_closed(self, kind):
        server = _Server(_Body(_recorded("Hel", "lo", " wor", "ld")))

        pieces = [
            p
            async for p in server.provider(kind).generate_stream(
                "hi", "m", **_live(kind)
            )
        ]

        assert [text for text, _ in pieces] == ["Hel", "lo", " wor", "ld", ""]
        counts = [tokens for _, tokens in pieces]
        assert counts[:-1] == sorted(counts[:-1])  # the running estimate only grows
        assert counts[-1] == 1050  # then the server's own total replaces it
        assert server.body.served == len(_recorded("Hel", "lo", " wor", "ld"))
        assert server.body.closed

    async def test_exact_usage_from_the_terminal_chunk_reaches_the_sink(self):
        server = _Server(_Body(_recorded("ok")))
        sink: list[Usage] = []

        pieces = [
            p
            async for p in server.provider("openai").generate_stream(
                "hi", "gpt-5", usage_sink=sink
            )
        ]

        assert pieces[-1] == ("", 1050)
        assert sink == [
            Usage(input_tokens=200, output_tokens=50, cache_read_tokens=800)
        ]

    @pytest.mark.parametrize("kind", KINDS)
    async def test_a_stream_without_usage_ends_on_its_last_token(self, kind):
        server = _Server(_Body(_recorded("a", "b", usage=None)))
        sink: list[Usage] = []

        pieces = [
            p
            async for p in server.provider(kind).generate_stream(
                "hi", "m", usage_sink=sink, **_live(kind)
            )
        ]

        assert [text for text, _ in pieces] == ["a", "b"]
        assert sink == []

    @pytest.mark.parametrize("kind", KINDS)
    async def test_an_event_split_across_reads_is_one_chunk(self, kind):
        whole = b"".join(_recorded("Hel", "lo"))
        cut = len(whole) // 2
        server = _Server(_Body([whole[:7], whole[7:cut], whole[cut:]]))

        pieces = [
            p
            async for p in server.provider(kind).generate_stream(
                "hi", "m", **_live(kind)
            )
        ]

        assert [text for text, _ in pieces] == ["Hel", "lo", ""]

    @pytest.mark.parametrize("kind", KINDS)
    async def test_the_request_asks_for_a_stream_with_usage(self, kind):
        server = _Server(_Body(_recorded("ok")))
        provider = server.provider(kind)

        _ = [
            p
            async for p in provider.generate_stream(
                "hi",
                "m",
                system="be brief",
                max_tokens=64,
                effort="high",
                **_live(kind),
            )
        ]

        sent = server.sent
        assert sent["stream"] is True
        assert sent["stream_options"] == {"include_usage": True}
        assert sent["model"] == "m"
        assert sent["messages"] == [
            {"role": "system", "content": "be brief"},
            {"role": "user", "content": "hi"},
        ]
        assert sent["max_completion_tokens"] == 64
        assert "max_tokens" not in sent and "effort" not in sent
        if kind == "vllm":  # ``extra_body`` is merged into the body by the SDK
            assert sent["chat_template_kwargs"] == {"enable_thinking": False}


class TestVLLMReasoning:
    async def test_a_separate_reasoning_field_lets_the_answer_stream_live(self):
        pieces = [
            _text(None, reasoning_content="weighing it"),
            _text(None, reasoning="still weighing"),
            _text("ci"),
            _text("ao"),
            _event({"choices": [], "usage": {"total_tokens": 12}}),
            _DONE,
        ]
        server = _Server(_Body(pieces))

        out = [p async for p in server.provider("vllm").generate_stream("hi", "qwen")]

        assert [text for text, _ in out] == ["ci", "ao", ""]
        assert out[-1][1] == 12

    async def test_inline_reasoning_never_reaches_the_text(self):
        pieces = [_text("a plan\n</thi"), _text("nk>\n\nci"), _text("ao"), _DONE]
        server = _Server(_Body(pieces))

        out = [p async for p in server.provider("vllm").generate_stream("hi", "qwen")]

        assert "".join(text for text, _ in out) == "ciao"


class TestMalformedChunks:
    #: Shapes no well-behaved server sends; none carries text, none may raise.
    ODD = [
        None,
        7,
        "text",
        [1, 2],
        {},
        {"choices": None},
        {"choices": []},
        {"choices": "oops"},
        {"choices": [None]},
        {"choices": [{}]},
        {"choices": [{"delta": None}]},
        {"choices": [{"delta": "oops"}]},
        {"choices": [{"delta": {}}]},
        {"choices": [{"delta": {"content": None}}]},
        {"choices": [{"delta": {"content": ""}}]},
        {"choices": [], "usage": None},
        {"choices": [], "usage": "n/a"},
        {"choices": [], "usage": {}},
        {"choices": [], "usage": {"total_tokens": None}},
        {"choices": [], "usage": {"total_tokens": "12"}},
        {"choices": [], "usage": {"total_tokens": 0}},
    ]

    @pytest.mark.parametrize("kind", KINDS)
    async def test_they_are_skipped(self, kind):
        pieces = [_text("a")]
        for odd in self.ODD:
            pieces += [_event(odd), _text("b")]
        server = _Server(_Body([*pieces, _DONE]))
        sink: list[Usage] = []

        out = [
            p
            async for p in server.provider(kind).generate_stream(
                "hi", "m", usage_sink=sink, **_live(kind)
            )
        ]

        assert [text for text, _ in out] == ["a"] + ["b"] * len(self.ODD)
        assert sink == []

    async def test_the_helper_yields_only_decoded_objects(self):
        server = _Server(_Body([_event(None), _event([1]), _text("a"), _DONE]))

        chunks = [
            c async for c in stream_chat_chunks(server.client, model="m", messages=[])
        ]

        assert [type(c) for c in chunks] == [dict]
        assert chunks[0]["choices"][0]["delta"] == {"content": "a"}


class TestFailures:
    @pytest.mark.parametrize("kind", KINDS)
    @pytest.mark.parametrize(
        ("status", "expected"),
        [(429, LLMRateLimitError), (500, LLMServerError), (401, LLMClientError)],
    )
    async def test_a_refused_request_maps_to_the_neutral_class(
        self, kind, status, expected
    ):
        server = _Server(status=status)
        provider = server.provider(kind)

        with pytest.raises(expected) as caught:
            async for _ in provider.generate_stream("hi", "m"):
                pass

        assert caught.value.status_code == status
        assert f"{provider.provider_label} streaming error" in str(caught.value)
        if status == 429:
            assert caught.value.retry_after == 7

    @pytest.mark.parametrize("kind", KINDS)
    async def test_an_error_event_mid_stream_maps_and_closes(self, kind):
        failure = _event({"error": {"message": "engine overloaded", "type": "server"}})
        server = _Server(
            _Body([_text("a"), _text("b"), failure, _text("never"), _DONE])
        )
        provider = server.provider(kind)
        seen: list[str] = []

        with pytest.raises(LLMProviderError) as caught:
            async for text, _ in provider.generate_stream("hi", "m", **_live(kind)):
                seen.append(text)

        assert seen == ["a", "b"]  # delivered before the failure, never after
        assert f"{provider.provider_label} streaming error" in str(caught.value)
        assert "engine overloaded" not in str(caught.value)
        assert server.body.closed
        breaker = "vllm_provider" if kind == "vllm" else "openai_provider"
        assert get_circuit_breaker(breaker)._stats.failures == 1

    @pytest.mark.parametrize("kind", KINDS)
    async def test_a_dropped_connection_maps_and_closes(self, kind):
        body = _Body([_text("a")], then=httpx.ReadError("connection reset"))
        server = _Server(body)
        seen: list[str] = []

        with pytest.raises(LLMProviderError, match="streaming error"):
            async for text, _ in server.provider(kind).generate_stream(
                "hi", "m", **_live(kind)
            ):
                seen.append(text)

        assert seen == ["a"]
        assert body.closed


class TestStoppingEarly:
    async def test_closing_the_helper_closes_the_response(self):
        server = _Server(_Body(_recorded("a", "b", "c", "d")))
        chunks = stream_chat_chunks(server.client, model="m", messages=[])

        await anext(chunks)
        await anext(chunks)
        assert not server.body.closed
        await chunks.aclose()

        assert server.body.closed
        assert server.body.served < len(_recorded("a", "b", "c", "d"))  # not drained

    @pytest.mark.parametrize("kind", KINDS)
    async def test_closing_the_provider_stream_closes_the_response(self, kind):
        """The provider's own generator, without the breaker wrapper around it."""
        server = _Server(_Body(_recorded("a", "b", "c", "d")))
        cls = VLLMProvider if kind == "vllm" else OpenAIProvider
        stream = inspect.unwrap(cls.generate_stream)(
            server.provider(kind), "hi", "m", **_live(kind)
        )

        assert (await anext(stream))[0] == "a"
        assert not server.body.closed
        await stream.aclose()

        assert server.body.closed
        assert server.body.served < len(_recorded("a", "b", "c", "d"))

    @pytest.mark.parametrize("kind", KINDS)
    async def test_closing_the_public_stream_closes_the_response(self, kind):
        """Through the breaker wrapper, which drops the generator it iterates
        rather than closing it: the close follows on the loop's next turns."""
        server = _Server(_Body(_recorded("a", "b", "c", "d")))
        stream = server.provider(kind).generate_stream("hi", "m", **_live(kind))

        assert (await anext(stream))[0] == "a"
        await stream.aclose()
        await _settle(server.body)

        assert server.body.closed
        assert server.body.served < len(_recorded("a", "b", "c", "d"))

    @pytest.mark.parametrize("kind", KINDS)
    async def test_cancelling_the_consumer_closes_the_response(self, kind):
        body = _Body([_text("a"), _text("b")], then=_HANG)
        server = _Server(body)
        seen: list[str] = []
        both_seen = asyncio.Event()

        async def consume() -> None:
            async for text, _ in server.provider(kind).generate_stream(
                "hi", "m", **_live(kind)
            ):
                seen.append(text)
                if len(seen) == 2:
                    both_seen.set()

        # Waited for, not counted in turns of the loop: the first request of a
        # process does some of its work in a thread.
        task = asyncio.create_task(consume())
        async with asyncio.timeout(10):
            await both_seen.wait()
        assert seen == ["a", "b"]

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert body.closed


def test_shaping_a_request_does_not_import_the_sdk():
    """Callers that never open a stream must not pay for the SDK import."""
    module = "baselith.core.services.llm.providers._openai_request"
    code = f"import sys, {module}; sys.exit('openai' in sys.modules)"

    done = subprocess.run([sys.executable, "-c", code], capture_output=True, timeout=60)

    assert done.returncode == 0, done.stderr.decode()
