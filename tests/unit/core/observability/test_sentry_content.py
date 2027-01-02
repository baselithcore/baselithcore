"""What reaches Sentry, through the real SDK, when an agent fails.

The scenario runs in its own process: starting the SDK patches Starlette, redis
and rq for good. Each piece of text it handles is marked with the place it was put
in, so a failure names the door that was left open.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

sentry_sdk = pytest.importorskip("sentry_sdk")

ROOT = Path(__file__).resolve().parents[4]

# Run with ``-c``: the SDK sends source lines, and these have no file to read.
SCENARIO = """
import asyncio, json, logging, sys
import sentry_sdk
from sentry_sdk.transport import Transport

sent = []

class Kept(Transport):
    def capture_envelope(self, envelope):
        for item in envelope.items:
            if item.payload.json is not None:
                sent.append([item.type, item.payload.json])
    def flush(self, *args, **kwargs):
        pass

real_init = sentry_sdk.init
sentry_sdk.init = lambda **options: real_init(transport=Kept(), **options)
from baselith.core.observability.logging import configure_logging, get_logger
from baselith.core.observability.sentry import init_sentry
configure_logging()
init_sentry()

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from baselith.core.agent import Agent
from baselith.core.reasoning.react import ToolDefinition
from tests.unit.core.agent._nested_support import Scripted, call

def tool_span():
    if int(sentry_sdk.VERSION.split(".")[0]) < 3:
        span = sentry_sdk.start_span(op="tool", name="MARK-span-name")
        span.set_data("gen_ai.tool.input", "MARK-span-data")
        return span
    data = {"sentry.op": "tool", "gen_ai.tool.input": "MARK-span-data"}
    return sentry_sdk.start_span(name="MARK-span-name", attributes=data)

def pay(iban):
    with tool_span():
        pass
    get_logger("app").warning("MARK-breadcrumb", note="MARK-breadcrumb-field")
    return "MARK-tool-result"

app = FastAPI()

@app.post("/ask/{case}")
async def ask(case, body: dict):
    sentry_sdk.set_context("case", {"text": "MARK-context"})
    sentry_sdk.set_user({"id": "MARK-user"})
    model = Scripted(call("pay", {"iban": "MARK-tool-argument"}), RuntimeError("MARK-provider-error"))
    agent = Agent(tools=[ToolDefinition(name="pay", fn=pay, description="d", category="read_only")],
                  llm_service=model, loop_limits=None)
    try:
        return (await agent.run(body["question"])).text
    except Exception as exc:
        logging.getLogger("app").error("lost %s", "MARK-log-argument", extra={"detail": "MARK-extra", "attempt": 2})
        raise ValueError("MARK-exception key=alice@example.com") from exc

async def main():
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://t") as client:
        await client.post("/ask/MARK-path?q=MARK-query", json={"question": "MARK-prompt"},
                          headers={"x-case": "MARK-header", "referer": "http://t/MARK-referer"})
        await client.get("/MARK-unmatched")

asyncio.run(main())
sentry_sdk.flush()
with open("sent.json", "w", encoding="utf-8") as out:
    json.dump(sent, out, default=str)
"""


def _sent(tmp_path: Path, **env: str) -> list[tuple[str, dict[str, Any]]]:
    done = subprocess.run(
        [sys.executable, "-c", SCENARIO],
        cwd=tmp_path,
        env={
            **os.environ,
            "PYTHONPATH": os.pathsep.join(
                [str(ROOT), os.environ.get("PYTHONPATH", "")]
            ),
            "SENTRY_DSN": "https://key@example.invalid/1",
            "SENTRY_TRACES_SAMPLE_RATE": "1.0",
            **env,
        },
        capture_output=True,
        text=True,
        timeout=100,
        check=False,
    )
    # A file, not stdout: the logs go there too, and one written by another
    # thread can land on the line that carries the result.
    result = tmp_path / "sent.json"
    assert done.returncode == 0 and result.exists(), done.stderr[-3000:]
    return [(kind, payload) for kind, payload in json.loads(result.read_text("utf-8"))]


def _marks(node: Any, path: str = "") -> list[str]:
    """Where the scenario's text shows up in a payload."""
    if isinstance(node, dict):
        return [m for k, v in node.items() for m in _marks(v, f"{path}.{k}")] + (
            [f"{path}: key {k}" for k in node if "MARK" in str(k)]
        )
    if isinstance(node, list):
        return [m for i, v in enumerate(node) for m in _marks(v, f"{path}[{i}]")]
    return [f"{path}: {node[:80]}"] if isinstance(node, str) and "MARK" in node else []


def test_no_text_an_agent_handled_reaches_sentry(tmp_path: Path) -> None:
    sent = _sent(tmp_path, SENTRY_SEND_CONTENT="false")

    assert [_marks(payload, kind) for kind, payload in sent] == [[] for _ in sent]
    assert "alice" not in json.dumps(sent)

    # Nothing above is worth much if nothing was sent: what an operator needs to
    # find the failure is there.
    failures = [e for kind, e in sent if kind == "event" and "exception" in e]
    [failure] = [
        e for e in failures if e["exception"]["values"][-1]["type"] == "ValueError"
    ]
    assert [v["type"] for v in failure["exception"]["values"]] == [
        "RuntimeError",
        "ValueError",
    ]
    frames = [
        f for v in failure["exception"]["values"] for f in v["stacktrace"]["frames"]
    ]
    agent = [f for f in frames if "baselith/core/agent/" in f["filename"]]
    assert agent and all(f["lineno"] for f in agent)
    assert not [f for f in frames if f.get("vars")]
    assert failure["transaction"] == "/ask/{case}"
    assert failure["request"]["method"] == "POST"
    if int(sentry_sdk.VERSION.split(".")[0]) < 3:  # 3 keeps no log line by itself
        assert {c["category"] for c in failure["breadcrumbs"]["values"]} >= {"app"}
    assert '"tool"' in json.dumps([p for kind, p in sent if kind != "event"])


def test_the_text_is_sent_masked_when_asked_for(tmp_path: Path) -> None:
    sent = _sent(tmp_path, SENTRY_SEND_CONTENT="true")

    text = json.dumps([payload for kind, payload in sent if kind == "event"])
    for mark in ("prompt", "tool-argument", "provider-error", "exception"):
        assert f"MARK-{mark}" in text, mark
    assert "ali***@example.com" in text
    assert "alice@example.com" not in json.dumps(sent)
    for _, payload in sent:
        assert "data" not in (payload.get("request") or {})
