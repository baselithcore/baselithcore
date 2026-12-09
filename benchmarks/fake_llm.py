"""A stub OpenAI-compatible LLM server for benchmarks and load smoke runs.

``BaselithCore`` reaches a model through its real provider path (the OpenAI SDK
over HTTP). To measure the framework and not the model, this stub answers the
``chat/completions`` protocol with a **deterministic** reply: ``--tokens``
tokens (``tok0 tok1 ...``), one every ``--delay-ms`` after ``--first-token-ms``.
Point a deployment at it through configuration only::

    LLM_PROVIDER=openai LLM_API_KEY=bench LLM_API_BASE=http://127.0.0.1:<port>/v1

Endpoints: ``POST /v1/chat/completions`` (JSON or ``stream: true`` SSE, with the
``stream_options.include_usage`` chunk and ``[DONE]``), ``GET /v1/models`` (so a
preflight probe succeeds), ``GET /_stats`` (requests served and tokens sent -
the number of model calls one chat request makes is itself a deterministic
count) and ``POST /_reset``.

    python -m benchmarks.fake_llm --port 8099 --tokens 64 --delay-ms 5

Pure ASGI under uvicorn; no dependency beyond what the application already has.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import socket
import subprocess
import sys
import time
from collections.abc import Awaitable, Callable, Iterator, MutableMapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

if not __package__:  # run by path: `python benchmarks/fake_llm.py`
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from benchmarks._env import REPO_ROOT

Scope = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[MutableMapping[str, Any]]]
Send = Callable[[MutableMapping[str, Any]], Awaitable[None]]

MODEL = "bench-model"


@dataclass
class StubConfig:
    """What the stub replies with."""

    tokens: int = 48
    delay_ms: float = 5.0
    first_token_ms: float = 20.0


@dataclass
class StubStats:
    """What the stub has served since the last reset."""

    requests: int = 0
    streams: int = 0
    tokens_sent: int = 0
    paths: dict[str, int] = field(default_factory=dict)


def _token(i: int) -> str:
    return f"tok{i} "


def _chunk(
    content: str | None, *, role: bool = False, finish: str | None = None
) -> bytes:
    delta: dict[str, str] = {}
    if role:
        delta["role"] = "assistant"
    if content is not None:
        delta["content"] = content
    body = {
        "id": "chatcmpl-bench",
        "object": "chat.completion.chunk",
        "created": 0,
        "model": MODEL,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }
    return b"data: " + json.dumps(body, separators=(",", ":")).encode() + b"\n\n"


class FakeLLM:
    """The ASGI application. One instance per server process."""

    def __init__(self, config: StubConfig | None = None) -> None:
        self.config = config or StubConfig()
        self.stats = StubStats()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            while True:
                message = await receive()
                if message["type"] == "lifespan.startup":
                    await send({"type": "lifespan.startup.complete"})
                elif message["type"] == "lifespan.shutdown":
                    await send({"type": "lifespan.shutdown.complete"})
                    return
        if scope["type"] != "http":
            return
        path, method = scope["path"], scope["method"]
        if method == "GET" and path in {"/v1/models", "/models"}:
            await self._json(
                send, {"object": "list", "data": [{"id": MODEL, "object": "model"}]}
            )
        elif method == "GET" and path == "/_stats":
            await self._json(send, vars(self.stats))
        elif method == "POST" and path == "/_reset":
            self.stats = StubStats()
            await self._json(send, {"ok": True})
        elif method == "POST" and path.endswith("/chat/completions"):
            await self._completions(scope, receive, send)
        else:
            await self._json(
                send, {"error": {"message": f"no route {method} {path}"}}, 404
            )

    @staticmethod
    async def _json(send: Send, payload: Any, status: int = 200) -> None:
        body = json.dumps(payload).encode()
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})

    @staticmethod
    async def _read(receive: Receive) -> bytes:
        body = b""
        while True:
            message = await receive()
            body += message.get("body", b"")
            if not message.get("more_body"):
                return body

    async def _completions(self, scope: Scope, receive: Receive, send: Send) -> None:
        raw = await self._read(receive)
        try:
            request = json.loads(raw or b"{}")
        except ValueError:
            await self._json(send, {"error": {"message": "invalid JSON"}}, 400)
            return
        cfg = self.config
        stream = bool(request.get("stream"))
        include_usage = bool((request.get("stream_options") or {}).get("include_usage"))
        self.stats.requests += 1
        self.stats.paths[scope["path"]] = self.stats.paths.get(scope["path"], 0) + 1
        prompt_tokens = max(1, len(raw) // 4)
        usage = {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": cfg.tokens,
            "total_tokens": prompt_tokens + cfg.tokens,
        }
        await asyncio.sleep(cfg.first_token_ms / 1000)
        if not stream:
            await asyncio.sleep(cfg.delay_ms * cfg.tokens / 1000)
            self.stats.tokens_sent += cfg.tokens
            await self._json(
                send,
                {
                    "id": "chatcmpl-bench",
                    "object": "chat.completion",
                    "created": 0,
                    "model": MODEL,
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": "".join(
                                    _token(i) for i in range(cfg.tokens)
                                ).strip(),
                            },
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": usage,
                },
            )
            return
        self.stats.streams += 1
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [
                    (b"content-type", b"text/event-stream"),
                    (b"cache-control", b"no-cache"),
                ],
            }
        )
        await send(
            {
                "type": "http.response.body",
                "body": _chunk("", role=True),
                "more_body": True,
            }
        )
        for i in range(cfg.tokens):
            if i:
                await asyncio.sleep(cfg.delay_ms / 1000)
            await send(
                {
                    "type": "http.response.body",
                    "body": _chunk(_token(i)),
                    "more_body": True,
                }
            )
            self.stats.tokens_sent += 1
        tail = _chunk(None, finish="stop")
        if include_usage:
            tail += (
                b"data: "
                + json.dumps(
                    {
                        "id": "chatcmpl-bench",
                        "object": "chat.completion.chunk",
                        "created": 0,
                        "model": MODEL,
                        "choices": [],
                        "usage": usage,
                    },
                    separators=(",", ":"),
                ).encode()
                + b"\n\n"
            )
        await send(
            {
                "type": "http.response.body",
                "body": tail + b"data: [DONE]\n\n",
                "more_body": False,
            }
        )


def serve(config: StubConfig, host: str = "127.0.0.1", port: int = 0) -> None:
    """Run the stub until killed; print ``READY <port>`` once it is listening."""
    import uvicorn

    sock = socket.socket()
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((host, port))
    sock.listen(128)
    server = uvicorn.Server(
        uvicorn.Config(
            FakeLLM(config), log_level="error", lifespan="on", access_log=False
        )
    )

    async def run() -> None:
        task = asyncio.create_task(server.serve([sock]))
        while not server.started:  # noqa: ASYNC110 - uvicorn exposes a flag, not an event
            await asyncio.sleep(0.01)
        print(f"READY {sock.getsockname()[1]}", flush=True)
        await task

    asyncio.run(run())


@dataclass(frozen=True)
class Stub:
    """A running stub: where it listens and how a deployment is pointed at it."""

    port: int
    config: StubConfig

    @property
    def api_base(self) -> str:
        return f"http://127.0.0.1:{self.port}/v1"

    def environment(self) -> dict[str, str]:
        """The configuration that routes the real OpenAI provider to this stub."""
        return {
            "LLM_PROVIDER": "openai",
            "LLM_API_KEY": "sk-bench-stub",
            "LLM_API_BASE": self.api_base,
            "LLM_MODEL": MODEL,
        }

    def stats(self) -> dict[str, Any]:
        import urllib.request

        with urllib.request.urlopen(
            f"http://127.0.0.1:{self.port}/_stats", timeout=5
        ) as resp:
            data: dict[str, Any] = json.loads(resp.read())
        return data


@contextmanager
def running_stub(
    config: StubConfig | None = None, *, startup_timeout: float = 30.0
) -> Iterator[Stub]:
    """Start the stub in a subprocess (its own event loop) and stop it on exit."""
    cfg = config or StubConfig()
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "benchmarks.fake_llm",
            "--tokens",
            str(cfg.tokens),
            "--delay-ms",
            str(cfg.delay_ms),
            "--first-token-ms",
            str(cfg.first_token_ms),
        ],
        cwd=REPO_ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    try:
        deadline = time.monotonic() + startup_timeout
        port = 0
        while time.monotonic() < deadline and proc.stdout is not None:
            line = proc.stdout.readline()
            if line.startswith("READY "):
                port = int(line.split()[1])
                break
            if not line and proc.poll() is not None:
                break
        if not port:
            raise RuntimeError("the fake LLM server did not start")
        yield Stub(port=port, config=cfg)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=0, help="0 picks a free port")
    parser.add_argument("--tokens", type=int, default=StubConfig.tokens)
    parser.add_argument("--delay-ms", type=float, default=StubConfig.delay_ms)
    parser.add_argument(
        "--first-token-ms", type=float, default=StubConfig.first_token_ms
    )
    args = parser.parse_args(argv)
    serve(
        StubConfig(args.tokens, args.delay_ms, args.first_token_ms),
        args.host,
        args.port,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
