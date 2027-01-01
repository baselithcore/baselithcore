"""Integration test: an agent job served by the worker an operator starts.

Runs only against a reachable Redis, and only with the real-service opt-in::

    docker compose up -d redis
    BASELITH_TEST_REAL_REDIS=1 python -m pytest tests/integration/test_worker_bootstrap_redis.py

Nothing of the worker is replaced: the command is ``baselith queue worker``, and
the two services it talks to besides Redis, a model and a trace collector, are
reached over HTTP. A test that put its own function in place of the one that runs
the agent stayed green while the shipped worker could not complete a single run.
"""

from __future__ import annotations

import json
import os
import signal
import sqlite3
import subprocess
import sys
import textwrap
import threading
import time
import uuid
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
import yaml
from redis import Redis
from rq import Queue
from rq.job import Job

from baselith.core.services.llm.usage_outbox import OUTBOX_KEY, drain_records
from baselith.core.task_queue.dead_letter import DeadLetterQueue
from baselith.core.task_queue.status import TaskStatus, TaskTracker

pytestmark = [pytest.mark.integration]

REDIS_URL = os.environ.get("BASELITH_TEST_REDIS_URL", "redis://localhost:6379/0")
REPO_ROOT = Path(__file__).resolve().parents[2]
ANSWER = "Parcel 12 leaves today."
#: A W3C trace id, as the request that enqueued the job would have left it.
TRACE_ID = "4bf92f3577b34da6a3ce929d0e0e4736"

#: Serves one intent: asks the model, then runs a tool through the chokepoint
#: every agent's tools go through. It also keeps a diary of its own life.
PLUGIN = """
import os
from pathlib import Path
from baselith.core.lifecycle import process_role
from baselith.core.observability.logging import get_logger
from baselith.core.orchestration.enforcement import enforce_tool_invocation
from baselith.core.plugins import Plugin
from baselith.core.services.llm import get_llm_service, register_usage_sink

DIARY = Path(__file__).with_name("diary.txt")
logger = get_logger("courier")

def note(line):
    with DIARY.open("a") as diary:
        diary.write(line + "\\n")

def on_usage(report):
    note("usage")

class Handler:
    async def handle(self, query, context):
        answer = await get_llm_service().generate_response(query)
        await enforce_tool_invocation(context, "weigh_parcel", args={"parcel": 12})
        logger.warning("parcel_weighed")
        return {"response": answer}

class Courier(Plugin):
    async def initialize(self, config):
        await super().initialize(config)
        register_usage_sink(on_usage)
        note(f"start {process_role()}")

    async def shutdown(self):
        note("stop")
        await super().shutdown()

    def get_intent_patterns(self):
        return [{"name": "track_parcel", "patterns": ["parcel"], "priority": 100}]

    def get_flow_handlers(self):
        return {"track_parcel": Handler()}
"""


class _Services(BaseHTTPRequestHandler):
    """A model that always gives the same answer, and a trace collector."""

    traces: list[bytes]

    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if self.path == "/v1/traces":
            self.traces.append(body)
            self._answer(b"", "application/x-protobuf")
            return
        reply = {
            "model": "fake",
            "created_at": "2027-01-01T00:00:00Z",
            "message": {"role": "assistant", "content": ANSWER},
            "response": ANSWER,
            "done": True,
            "done_reason": "stop",
            "prompt_eval_count": 11,
            "eval_count": 7,
        }
        self._answer(json.dumps(reply).encode() + b"\n", "application/x-ndjson")

    def _answer(self, body: bytes, content_type: str) -> None:
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:
        """Keep the test output to what the worker says."""


@pytest.fixture
def services() -> Iterator[tuple[str, list[bytes]]]:
    """The base URL of the fake services, and the traces they received."""
    traces: list[bytes] = []
    handler = type("Services", (_Services,), {"traces": traces})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", traces
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
def queue() -> Iterator[Queue]:
    if os.environ.get("BASELITH_TEST_REAL_REDIS") != "1":
        pytest.skip("set BASELITH_TEST_REAL_REDIS=1 (and run a Redis) to enable")
    connection = Redis.from_url(REDIS_URL)
    try:
        connection.ping()
    except Exception as exc:
        connection.close()
        pytest.skip(f"Redis not reachable at {REDIS_URL}: {exc}")
    queue = Queue(f"itest-{uuid.uuid4().hex[:8]}", connection=connection)
    connection.delete(OUTBOX_KEY)
    try:
        yield queue
    finally:
        queue.delete(delete_jobs=True)
        connection.delete(OUTBOX_KEY)
        connection.close()


@pytest.fixture
def host(tmp_path: Path) -> Path:
    """A deployment directory with one plugin, enabled."""
    plugin = tmp_path / "plugins" / "courier"
    plugin.mkdir(parents=True)
    (plugin / "manifest.yaml").write_text("name: courier\nversion: 1.0.0\n")
    (plugin / "plugin.py").write_text(textwrap.dedent(PLUGIN))
    (tmp_path / "configs").mkdir()
    (tmp_path / "configs" / "plugins.yaml").write_text(
        yaml.safe_dump({"courier": {"enabled": True}})
    )
    # rq names the forked process with setproctitle when it can, which crashes it
    # on macOS: make the import fail.
    (tmp_path / "shims").mkdir()
    (tmp_path / "shims" / "setproctitle.py").write_text("raise ImportError\n")
    return tmp_path


def _command(host: Path, queue: str, services: str, **env: str) -> dict[str, Any]:
    """``subprocess`` arguments for the worker as an operator runs it."""
    return {
        "args": [sys.executable, "-m", "baselith.core.cli", "queue", "worker"],
        "cwd": host,
        "env": {
            **{k: v for k, v in os.environ.items() if not k.startswith("LLM_")},
            "PYTHONPATH": os.pathsep.join([str(host / "shims"), str(REPO_ROOT)]),
            "OBJC_DISABLE_INITIALIZE_FORK_SAFETY": "YES",
            "APP_ENV": "development",
            "TASK_QUEUE_REDIS_URL": REDIS_URL,
            "TASK_QUEUE_QUEUES": queue,
            "PLUGIN_PLUGINS_PATH": str(host / "plugins"),
            "BASELITH_DISABLE_PLUGIN_ENTRY_POINTS": "true",
            "POSTGRES_ENABLED": "false",
            "GRAPH_DB_ENABLED": "false",
            "CACHE_BACKEND": "memory",
            "ORCHESTRATOR_CHECKPOINT_BACKEND": "memory",
            "LLM_PROVIDER": "ollama",
            "LLM_MODEL": "fake",
            "LLM_OLLAMA_API_BASE": services,
            "TELEMETRY_ENABLED": "true",
            "TELEMETRY_OTEL_ENDPOINT": services,
            "OTEL_EXPORTER_OTLP_PROTOCOL": "http/protobuf",
            "AUDIT_ENABLED": "true",
            "AUDIT_DB_PATH": str(host / "audit.db"),
            **env,
        },
    }


def _serve_one_job(
    queue: Queue, tracker: TaskTracker, job: Job, command: dict[str, Any]
) -> tuple[dict[str, Any], str]:
    """Run the worker until it has dealt with ``job``; return its record and log."""
    worker = subprocess.Popen(
        **command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
    )
    killer = threading.Timer(90, worker.kill)
    killer.start()
    try:
        over = {TaskStatus.COMPLETED.value, TaskStatus.FAILED.value}
        while worker.poll() is None:
            record = tracker.get_status(job.id) or {}
            # Both: the job's process still has to leave after the task is over.
            if record.get("status") in over and not queue.connection.exists(
                f"rq:executions:{job.id}"
            ):
                break
            time.sleep(0.1)
        worker.send_signal(signal.SIGTERM)
        log = worker.communicate()[0]
    finally:
        killer.cancel()
    return tracker.get_status(job.id) or {}, log[-6000:]


def _enqueue_agent_run(queue: Queue, tracker: TaskTracker) -> Job:
    job: Job = queue.enqueue(
        "baselith.core.task_queue.jobs.agent_run.run_agent_task",
        "where is my parcel?",
        meta={"tenant_id": "acme", "traceparent": f"00-{TRACE_ID}-00f067aa0ba902b7-01"},
    )
    tracker.set_status(job.id, TaskStatus.QUEUED, tenant_id="acme")
    return job


def test_an_agent_job_runs_with_what_the_api_runs_with(
    queue: Queue, host: Path, services: tuple[str, list[bytes]]
) -> None:
    url, traces = services
    tracker = TaskTracker(queue.connection)
    job = _enqueue_agent_run(queue, tracker)

    record, log = _serve_one_job(queue, tracker, job, _command(host, queue.name, url))

    DeadLetterQueue(queue.connection).purge(job.id)
    queue.connection.delete(f"{tracker.PREFIX}{job.id}")
    # The plugin's handler answered, with the model's text.
    assert record.get("status") == "completed", log
    assert record["result"]["answer"] == ANSWER
    # The job's span left the process, inside the trace of who enqueued it.
    assert any(bytes.fromhex(TRACE_ID) in body for body in traces), log
    # The tool call is in the durable trail, under the job's tenant.
    with sqlite3.connect(host / "audit.db") as trail:
        rows = trail.execute(
            "SELECT tenant_id FROM audit_log WHERE event_type = 'tool.invoke'"
        ).fetchall()
    assert rows == [("acme",)], log
    # What the plugin logged in the job's process was written.
    assert "parcel_weighed" in log
    # Started once, as a worker, and stopped. Its usage sink stayed quiet: the
    # turn is in the outbox, and the API delivers it there.
    diary = (host / "plugins" / "courier" / "diary.txt").read_text().split("\n")
    assert diary == ["start worker", "stop", ""]
    [turn] = drain_records(queue.connection)
    assert (turn.input_tokens, turn.output_tokens) == (11, 7)
    assert turn.tenant_id == "acme"


def test_a_worker_refuses_to_start_without_the_key_its_trail_needs(
    queue: Queue, host: Path, services: tuple[str, list[bytes]]
) -> None:
    command = _command(host, queue.name, services[0], AUDIT_CHAIN_REQUIRE_KEY="true")
    command["env"].pop("AUDIT_CHAIN_HMAC_KEY", None)
    command["args"] = [*command["args"], "--concurrency", "2"]

    worker = subprocess.run(
        **command, capture_output=True, text=True, timeout=60, check=False
    )

    assert worker.returncode != 0
    assert "AUDIT_CHAIN_HMAC_KEY" in worker.stdout + worker.stderr
