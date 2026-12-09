"""Call an ASGI app in-process: no socket, no server, one coroutine.

The request goes straight through the middleware stack the way uvicorn would
hand it over, so what is measured is the application and nothing around it. The
``send`` side timestamps the first byte and the first SSE ``data:`` frame, which
is how time-to-first-token is read.
"""

from __future__ import annotations

import asyncio
import math
import time
from collections.abc import Awaitable, Callable, Mapping, MutableMapping
from dataclasses import dataclass
from typing import Any

Message = MutableMapping[str, Any]
App = Callable[
    [
        MutableMapping[str, Any],
        Callable[[], Awaitable[Message]],
        Callable[[Message], Awaitable[None]],
    ],
    Awaitable[None],
]


@dataclass
class Response:
    """What came back, with the timings a streaming client cares about."""

    status: int = 0
    headers: dict[str, str] | None = None
    size: int = 0
    body_head: bytes = b""
    started: float = 0.0
    first_byte: float = 0.0
    first_data: float = 0.0
    ended: float = 0.0
    data_frames: int = 0
    #: Model tokens seen in the body (the stub's tokens are the words ``tokN``)
    #: and how many of them arrived in the same chunk as the first frame.
    tokens: int = 0
    first_frame_tokens: int = 0

    @property
    def total_ms(self) -> float:
        return (self.ended - self.started) * 1000

    @property
    def tokens_per_s(self) -> float:
        """Tokens delivered after the first frame, per second of streaming."""
        after = self.tokens - self.first_frame_tokens
        span = self.ended - self.first_data
        return after / span if self.first_data and after > 0 and span > 0 else 0.0

    @property
    def ttfb_ms(self) -> float:
        return (self.first_byte - self.started) * 1000 if self.first_byte else 0.0

    @property
    def ttft_ms(self) -> float:
        """Time to the first SSE ``data:`` frame (0.0 when none was sent)."""
        return (self.first_data - self.started) * 1000 if self.first_data else 0.0


def make_scope(method: str, path: str, headers: Mapping[str, str]) -> dict[str, Any]:
    """A minimal, valid HTTP ASGI scope for a request from a remote client."""
    raw = [
        (b"host", b"testserver"),
        (b"user-agent", b"bench/1"),
        (b"accept", b"*/*"),
        (b"accept-encoding", b"gzip, deflate"),
    ]
    raw += [(k.lower().encode(), v.encode()) for k, v in headers.items()]
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": raw,
        "client": ("203.0.113.9", 50000),
        "server": ("testserver", 80),
        "state": {},
    }


async def call(
    app: App,
    method: str,
    path: str,
    headers: Mapping[str, str] | None = None,
    body: bytes = b"",
) -> Response:
    """Send one request through ``app`` and collect the response."""
    scope = make_scope(method, path, headers or {})
    if body:
        scope["headers"].append((b"content-length", str(len(body)).encode()))
        scope["headers"].append((b"content-type", b"application/json"))
    out = Response(headers={})
    sent = False

    async def receive() -> Message:
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        await asyncio.sleep(3600)  # the client stays connected until cancelled
        return {"type": "http.disconnect"}

    async def send(message: Message) -> None:
        now = time.perf_counter()
        if message["type"] == "http.response.start":
            out.status = message["status"]
            out.first_byte = now
            out.headers = {
                k.decode().lower(): v.decode() for k, v in message.get("headers", [])
            }
        elif message["type"] == "http.response.body":
            chunk = message.get("body", b"")
            out.size += len(chunk)
            if len(out.body_head) < 512:
                out.body_head += chunk[: 512 - len(out.body_head)]
            if chunk and not out.first_byte:
                out.first_byte = now
            frames = chunk.count(b"data:")
            out.tokens += chunk.count(b"tok")
            if frames:
                out.data_frames += frames
                if not out.first_data:
                    out.first_data = now
                    out.first_frame_tokens = out.tokens

    out.started = time.perf_counter()
    await app(scope, receive, send)
    out.ended = time.perf_counter()
    return out


def percentile(values: list[float], pct: float) -> float:
    """Nearest-rank percentile of ``values`` (0.0 for an empty list)."""
    if not values:
        return 0.0
    ordered = sorted(values)
    rank = math.ceil(pct / 100 * len(ordered))
    index = min(len(ordered) - 1, max(0, rank - 1))
    return ordered[index]
