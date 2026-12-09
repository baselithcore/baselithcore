"""The measurement harness itself (benchmarks/).

A harness nobody tests drifts into measuring something else. These cover the
parts that decide whether a number can be trusted: the in-process ASGI driver
(who is the clock), the stub model (deterministic or the TTFT means nothing), the
Redis stand-in (the round-trip count is built on it), and the probes' isolation
from the machine they run on. Everything here is offline; nothing patches a
process-global seam, because the counters install themselves only in a child.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from benchmarks import _async_cases, _counters, _env, _fake_redis
from benchmarks._asgi import call, percentile
from benchmarks._lifespan_trace import StepRecorder
from benchmarks.fake_llm import FakeLLM, StubConfig

REPO_ROOT = Path(__file__).resolve().parents[2]


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


class TestAsgiDriver:
    def test_it_reports_status_headers_and_the_first_sse_frame(self) -> None:
        async def app(scope: Any, receive: Any, send: Any) -> None:
            await receive()
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [(b"content-type", b"text/event-stream")],
                }
            )
            await send(
                {
                    "type": "http.response.body",
                    "body": b": keepalive\n\n",
                    "more_body": True,
                }
            )
            await asyncio.sleep(0.02)
            await send(
                {
                    "type": "http.response.body",
                    "body": b"data: a\n\ndata: b\n\n",
                    "more_body": True,
                }
            )
            await send(
                {
                    "type": "http.response.body",
                    "body": b"data: [DONE]\n\n",
                    "more_body": False,
                }
            )

        out = _run(call(app, "POST", "/x", {"X-Test": "1"}, b"{}"))

        assert out.status == 200 and out.headers == {
            "content-type": "text/event-stream"
        }
        assert out.data_frames == 3
        assert out.first_data > out.first_byte, (
            "a keepalive comment is not the first token"
        )
        assert out.ttft_ms >= 15 and out.total_ms >= out.ttft_ms

    def test_a_request_carries_its_body_and_headers(self) -> None:
        seen: dict[str, Any] = {}

        async def app(scope: Any, receive: Any, send: Any) -> None:
            seen["headers"] = dict(scope["headers"])
            seen["body"] = (await receive())["body"]
            await send({"type": "http.response.start", "status": 204, "headers": []})
            await send({"type": "http.response.body", "body": b""})

        _run(call(app, "POST", "/p", {"X-API-Key": "k"}, b'{"a":1}'))

        assert seen["body"] == b'{"a":1}'
        assert seen["headers"][b"x-api-key"] == b"k"
        assert seen["headers"][b"content-type"] == b"application/json"

    def test_percentile_is_nearest_rank(self) -> None:
        assert percentile([], 99) == 0.0
        assert percentile([5.0], 50) == 5.0
        assert percentile(list(map(float, range(1, 101))), 99) == 99.0
        assert percentile(list(map(float, range(1, 101))), 50) == 50.0


class TestFakeLlm:
    def _post(self, app: FakeLLM, body: dict[str, Any]) -> Any:
        return _run(
            call(app, "POST", "/v1/chat/completions", {}, json.dumps(body).encode())
        )

    def test_a_stream_is_deterministic_openai_sse(self) -> None:
        app = FakeLLM(StubConfig(tokens=5, delay_ms=0, first_token_ms=0))

        out = self._post(
            app,
            {"stream": True, "stream_options": {"include_usage": True}, "messages": []},
        )

        assert out.status == 200 and out.headers["content-type"] == "text/event-stream"
        # role frame + 5 tokens + finish + usage + [DONE]
        assert out.data_frames == 9

    def test_the_same_request_gets_the_same_tokens(self) -> None:
        app = FakeLLM(StubConfig(tokens=4, delay_ms=0, first_token_ms=0))

        first = self._post(app, {"messages": []})
        second = self._post(app, {"messages": []})

        assert first.body_head == second.body_head
        assert b"tok0 tok1 tok2 tok3" in first.body_head

    def test_it_counts_what_it_served_and_answers_models(self) -> None:
        app = FakeLLM(StubConfig(tokens=2, delay_ms=0, first_token_ms=0))
        self._post(app, {"stream": True, "messages": []})
        self._post(app, {"messages": []})

        assert (app.stats.requests, app.stats.streams, app.stats.tokens_sent) == (
            2,
            1,
            4,
        )
        assert _run(call(app, "GET", "/v1/models")).status == 200
        assert _run(call(app, "GET", "/nope")).status == 404


class TestRedisStandIn:
    def setup_method(self) -> None:
        _fake_redis.reset_store()

    def test_it_answers_the_commands_the_app_uses(self) -> None:
        run = _fake_redis._run

        assert run((b"SET", "k", "v")) is True
        assert run((b"GET", "k")) == "v"
        assert run((b"INCR", "n")) == 1 and run((b"INCR", "n")) == 2
        assert (
            run((b"EXISTS", "k")) == 1
            and run((b"DEL", "k")) == 1
            and run((b"EXISTS", "k")) == 0
        )
        assert run((b"SET", "lock", "1", b"NX")) is True
        assert run((b"SET", "lock", "2", b"NX")) is None

    def test_a_script_it_does_not_model_is_reported_not_guessed(self) -> None:
        _fake_redis.SCRIPTS["abc"] = "return redis.call('SOMETHING_NEW')"
        before = set(_fake_redis.UNKNOWN_SCRIPTS)

        assert _fake_redis._script("abc", 0, ()) is None
        assert _fake_redis.UNKNOWN_SCRIPTS - before == {
            "return redis.call('SOMETHING_NEW')"
        }
        _fake_redis.UNKNOWN_SCRIPTS.clear()

    def test_a_trip_is_one_round_trip_whatever_it_carries(self) -> None:
        before = _fake_redis.snapshot()

        _fake_redis._note("PIPELINE[GET+PTTL]", "", trips=1, count=2, sync=False)

        after = _fake_redis.snapshot()
        assert after["redis_round_trips"] - before["redis_round_trips"] == 1
        assert after["redis_commands"] - before["redis_commands"] == 2
        _fake_redis.callers.clear()


class TestCounters:
    def test_delta_is_per_counter_and_names_the_module_change(self) -> None:
        before = {"log_records": 3, "spans": 1, "modules": 100}
        after = {"log_records": 5, "spans": 1, "modules": 130}

        assert _counters.delta(before, after) == {
            "log_records": 2,
            "spans": 0,
            "modules_imported": 30,
        }


class TestSteps:
    def test_sync_and_async_steps_are_timed_with_their_depth_and_imports(self) -> None:
        recorder = StepRecorder()

        async def inner() -> None:
            import colorsys  # noqa: F401 - any module not yet imported will do

        wrapped_inner = recorder.wrap("inner", inner)

        async def outer() -> None:
            await wrapped_inner()

        _run(recorder.wrap("outer", outer)())

        steps = {s["step"]: s for s in recorder.steps}
        assert steps["outer"]["depth"] == 0 and steps["inner"]["depth"] == 1
        assert steps["outer"]["ms"] >= steps["inner"]["ms"] >= 0
        assert {s["step"] for s in recorder.report(min_ms=0)} == {"outer", "inner"}


class TestProbeIsolation:
    def test_the_environment_is_scrubbed_of_the_machine(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("OPENAI_API_KEY", "sk-leak")
        monkeypatch.setenv("LLM_PROVIDER", "anthropic")
        monkeypatch.setenv("BASELITH_REQUIRE_SIGNED_PLUGINS", "true")

        env = _env.base_environment(tmp_path)

        assert (
            "OPENAI_API_KEY" not in env and "BASELITH_REQUIRE_SIGNED_PLUGINS" not in env
        )
        assert env["LLM_PROVIDER"] == "ollama" and env["POSTGRES_ENABLED"] == "false"
        assert env["CACHE_REDIS_URL"] == "" and env["APP_ENV"] == "development"
        assert env["HOME"] == str(tmp_path)

    def test_another_tree_can_be_measured_while_the_harness_stays_put(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv(_env.TREE_ENV, "/some/other/checkout")

        paths = _env.base_environment(tmp_path)["PYTHONPATH"].split(":")

        assert paths[0] == "/some/other/checkout" and str(_env.REPO_ROOT) in paths

    def test_import_counts_are_taken_in_a_fresh_interpreter_above_the_bare_floor(
        self,
    ) -> None:
        from benchmarks.imports import measure_imports

        got = measure_imports({"json": "import json", "plain": "pass"})

        assert got["plain"]["modules"] == 0
        assert got["json"]["modules"] >= 0 and got["json"]["heavy"] == []

    def test_entry_scripts_run_by_path_without_shadowing_the_standard_library(
        self,
    ) -> None:
        """A file named like a stdlib module (http.py) would break `python benchmarks/x.py`."""
        for script in (
            "fake_llm.py",
            "http_bench.py",
            "startup.py",
            "imports.py",
            "serve.py",
        ):
            done = subprocess.run(
                [sys.executable, str(REPO_ROOT / "benchmarks" / script), "--help"],
                capture_output=True,
                text=True,
                check=False,
                timeout=60,
                cwd="/",
            )
            assert done.returncode == 0, f"{script}: {done.stderr[-300:]}"
        assert not any(
            (REPO_ROOT / "benchmarks" / f"{name}.py").exists()
            for name in ("http", "json", "logging", "queue", "email", "types")
        )


class TestMicrobenchCases:
    def test_the_queue_and_workflow_cases_run_and_complete(self) -> None:
        for build in (
            _async_cases.outbox_case,
            lambda: _async_cases.workflow_case(durable=False),
            lambda: _async_cases.workflow_case(durable=True),
        ):
            op, units = build()
            _async_cases.sync_case(op)()
            assert units in (_async_cases.QUEUE_BATCH, _async_cases.WORKFLOW_NODES)

    def test_run_py_keeps_its_markdown_table(self) -> None:
        done = subprocess.run(
            [
                sys.executable,
                str(REPO_ROOT / "benchmarks" / "run.py"),
                "--markdown",
                "--only",
                "scope match",
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
            cwd="/",
        )

        assert done.returncode == 0, done.stderr[-300:]
        lines = done.stdout.strip().splitlines()
        assert (
            lines[0].startswith("| Operation |")
            and "scope match (wildcard)" in lines[2]
        )

    def test_run_py_json_is_machine_readable(self) -> None:
        done = subprocess.run(
            [
                sys.executable,
                str(REPO_ROOT / "benchmarks" / "run.py"),
                "--json",
                "--only",
                "scope match",
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
            cwd="/",
        )

        rows = json.loads(done.stdout)
        assert (
            rows[0]["name"] == "scope match (wildcard)" and rows[0]["ops_per_sec"] > 0
        )
