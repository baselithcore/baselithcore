"""The servers behind ``provider_conformance_harness``: what they say and saw.

Each class speaks one vendor's wire format, both ways: it reads a request into
neutral terms and writes the answer, whole or streamed.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field
from typing import Any

import httpx

INPUT_TOKENS, OUTPUT_TOKENS = 11, 7
#: The model every server says it answered with.
ANSWERED_BY = "the-model-that-answered"


@dataclass
class Sent:
    """One request, in neutral terms."""

    system: str | None = None
    prompt: str | None = None
    temperature: float | None = None
    max_tokens: int | None = None
    top_p: float | None = None
    seed: int | None = None
    raw: str = ""


@dataclass
class World:
    """What the other side does, and what it saw."""

    texts: tuple[str, ...] = ("Hel", "lo")
    #: An HTTP status to refuse with, or what the connection raises.
    failure: int | Exception | None = None
    #: Chunks that carry the model's reasoning and no answer, sent first.
    thinking: int = 0
    #: Keep sending text until the reader goes away.
    endless: bool = False
    pause: float = 0.0
    sent: list[Sent] = field(default_factory=list)
    released: bool = False
    thought: int = 0

    def thoughts(self) -> Iterator[str]:
        for _ in range(self.thinking):
            self.thought += 1
            yield "hm"

    def text(self) -> Iterator[str]:
        yield from self.texts
        while self.endless:
            yield "more"


class _Body(httpx.AsyncByteStream, httpx.SyncByteStream):
    """A response body that records when its connection is let go."""

    def __init__(self, world: World, pieces: Iterator[bytes]) -> None:
        self._world = world
        self._pieces = pieces

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for piece in self._pieces:
            yield piece
            await asyncio.sleep(self._world.pause)

    def __iter__(self) -> Iterator[bytes]:
        for piece in self._pieces:
            yield piece
            time.sleep(self._world.pause)

    def close(self) -> None:
        self._world.released = True

    async def aclose(self) -> None:
        self.close()


def _sse(data: dict[str, Any], event: str = "") -> bytes:
    head = f"event: {event}\n" if event else ""
    return f"{head}data: {json.dumps(data)}\n\n".encode()


class Chat:
    """Chat Completions: OpenAI, vLLM and the HuggingFace router."""

    usage = {
        "prompt_tokens": INPUT_TOKENS,
        "completion_tokens": OUTPUT_TOKENS,
        "total_tokens": INPUT_TOKENS + OUTPUT_TOKENS,
    }

    def read(self, body: dict[str, Any]) -> Sent:
        said = {m["role"]: m["content"] for m in body.get("messages", [])}
        return Sent(
            system=said.get("system"),
            prompt=said.get("user"),
            temperature=body.get("temperature"),
            max_tokens=body.get("max_completion_tokens", body.get("max_tokens")),
            top_p=body.get("top_p"),
            seed=body.get("seed"),
        )

    def _chunk(self, **choice: Any) -> dict[str, Any]:
        head = {"id": "c1", "object": "chat.completion.chunk", "created": 0}
        choices = [{"index": 0, "finish_reason": None, **choice}] if choice else []
        return {**head, "model": ANSWERED_BY, "choices": choices}

    def stream(self, world: World) -> Iterator[bytes]:
        yield _sse(self._chunk(delta={"role": "assistant", "content": ""}))
        for hm in world.thoughts():
            yield _sse(self._chunk(delta={"content": None, "reasoning_content": hm}))
        for text in world.text():
            yield _sse(self._chunk(delta={"content": text}))
        yield _sse(self._chunk(delta={}, finish_reason="stop"))
        yield _sse({**self._chunk(), "usage": self.usage})
        yield b"data: [DONE]\n\n"

    def whole(self, text: str) -> dict[str, Any]:
        message = {"role": "assistant", "content": text}
        return {
            "id": "c1",
            "object": "chat.completion",
            "created": 0,
            "model": ANSWERED_BY,
            "choices": [{"index": 0, "finish_reason": "stop", "message": message}],
            "usage": self.usage,
        }

    def error(self) -> dict[str, Any]:
        return {"error": {"message": "refused", "type": "test", "code": None}}


class Responses(Chat):
    """The OpenAI Responses API."""

    def read(self, body: dict[str, Any]) -> Sent:
        content = body["input"][0]["content"]
        return Sent(
            system=body.get("instructions"),
            prompt=content if isinstance(content, str) else content[0]["text"],
            temperature=body.get("temperature"),
            max_tokens=body.get("max_output_tokens"),
            top_p=body.get("top_p"),
            seed=body.get("seed"),
        )

    def _delta(self, kind: str, text: str) -> bytes:
        place = {"item_id": "i", "output_index": 0, "content_index": 0}
        data = {"type": kind, "delta": text, "sequence_number": 0, **place}
        return _sse({**data, "logprobs": [], "summary_index": 0}, kind)

    def stream(self, world: World) -> Iterator[bytes]:
        for hm in world.thoughts():
            yield self._delta("response.reasoning_summary_text.delta", hm)
        for text in world.text():
            yield self._delta("response.output_text.delta", text)
        done = {"type": "response.completed", "sequence_number": 9}
        whole = self.whole("".join(world.texts))
        yield _sse({**done, "response": whole}, "response.completed")

    def whole(self, text: str) -> dict[str, Any]:
        part = {"type": "output_text", "text": text, "annotations": [], "logprobs": []}
        return {
            "id": "r1",
            "object": "response",
            "created_at": 0,
            "model": ANSWERED_BY,
            "status": "completed",
            "parallel_tool_calls": True,
            "tool_choice": "auto",
            "tools": [],
            "output": [
                {
                    "id": "m1",
                    "type": "message",
                    "status": "completed",
                    "role": "assistant",
                    "content": [part],
                }
            ],
            "usage": {
                "input_tokens": INPUT_TOKENS,
                "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
                "output_tokens": OUTPUT_TOKENS,
                "output_tokens_details": {"reasoning_tokens": 0},
                "total_tokens": INPUT_TOKENS + OUTPUT_TOKENS,
            },
        }


class Messages(Chat):
    """The Anthropic Messages API; the provider streams every call."""

    def read(self, body: dict[str, Any]) -> Sent:
        system = body.get("system")
        if isinstance(system, list):
            system = "".join(block["text"] for block in system)
        content = body["messages"][0]["content"]
        return Sent(
            system=system,
            prompt=content if isinstance(content, str) else content[0]["text"],
            temperature=body.get("temperature"),
            max_tokens=body.get("max_tokens"),
            top_p=body.get("top_p"),
            seed=body.get("seed"),
        )

    def _block(self, index: int, start: dict[str, Any], deltas: Any) -> Iterator[bytes]:
        def event(kind: str, **data: Any) -> bytes:
            return _sse({"type": kind, "index": index, **data}, kind)

        yield event("content_block_start", content_block=start)
        for delta in deltas:
            yield event("content_block_delta", delta=delta)
        yield event("content_block_stop")

    def stream(self, world: World) -> Iterator[bytes]:
        message = {
            "id": "m1",
            "type": "message",
            "role": "assistant",
            "model": ANSWERED_BY,
            "content": [],
            "stop_reason": None,
            "stop_sequence": None,
            "usage": {"input_tokens": INPUT_TOKENS, "output_tokens": 1},
        }
        yield _sse({"type": "message_start", "message": message}, "message_start")
        if world.thinking:
            start = {"type": "thinking", "thinking": "", "signature": ""}
            deltas = (
                {"type": "thinking_delta", "thinking": hm} for hm in world.thoughts()
            )
            yield from self._block(0, start, deltas)
        said = ({"type": "text_delta", "text": text} for text in world.text())
        place = 1 if world.thinking else 0
        yield from self._block(place, {"type": "text", "text": ""}, said)
        end = {"stop_reason": "end_turn", "stop_sequence": None}
        usage = {"output_tokens": OUTPUT_TOKENS}
        yield _sse(
            {"type": "message_delta", "delta": end, "usage": usage}, "message_delta"
        )
        yield _sse({"type": "message_stop"}, "message_stop")

    def error(self) -> dict[str, Any]:
        return {"type": "error", "error": {"type": "test", "message": "refused"}}


class Ollama(Chat):
    """Ollama's ``/api/chat``: one JSON object per line."""

    def read(self, body: dict[str, Any]) -> Sent:
        sent = super().read(body)
        options = body.get("options") or {}
        sent.temperature = options.get("temperature")
        sent.max_tokens = options.get("num_predict")
        sent.top_p = options.get("top_p")
        sent.seed = options.get("seed")
        return sent

    def _line(self, done: bool = False, **message: Any) -> dict[str, Any]:
        said = {"role": "assistant", "content": "", **message}
        line = {
            "model": ANSWERED_BY,
            "created_at": "2026-01-01T00:00:00Z",
            "message": said,
        }
        counts = {"prompt_eval_count": INPUT_TOKENS, "eval_count": OUTPUT_TOKENS}
        ending = {"done_reason": "stop", **counts} if done else {}
        return {**line, "done": done, **ending}

    def stream(self, world: World) -> Iterator[bytes]:
        for hm in world.thoughts():
            yield json.dumps(self._line(thinking=hm)).encode() + b"\n"
        for text in world.text():
            yield json.dumps(self._line(content=text)).encode() + b"\n"
        yield json.dumps(self._line(done=True)).encode() + b"\n"

    def whole(self, text: str) -> dict[str, Any]:
        return self._line(done=True, content=text)

    def error(self) -> dict[str, Any]:
        return {"error": "refused"}


def transport(world: World, protocol: Chat) -> httpx.MockTransport:
    def answer(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        sent = protocol.read(body)
        sent.raw = json.dumps(body)
        world.sent.append(sent)
        if isinstance(world.failure, Exception):
            raise world.failure
        if world.failure is not None:
            return httpx.Response(
                world.failure, json=protocol.error(), headers={"retry-after": "7"}
            )
        if not body.get("stream"):
            return httpx.Response(200, json=protocol.whole("".join(world.texts)))
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=_Body(world, protocol.stream(world)),
        )

    return httpx.MockTransport(answer)
