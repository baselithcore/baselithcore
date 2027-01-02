"""What a queue worker sets up before a job, around it and after it.

The whole chain on a real Redis, with the real command, is in
``tests/integration/test_worker_bootstrap_redis.py``.
"""

from __future__ import annotations

import subprocess
import sys
import textwrap
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

import baselith.core.chat.service as chat_service
from baselith.core.bootstrap import worker
from baselith.core.lifecycle import ProcessRole, process_role, set_process_role
from baselith.core.observability import otel
from baselith.core.services.llm import register_usage_sink, unregister_usage_sink
from baselith.core.services.llm import usage_outbox as outbox
from baselith.core.services.llm.usage import Usage
from baselith.core.services.llm.usage_sinks import UsageReport, emit_usage_report
from baselith.core.task_queue.job_loop import run_in_job_loop
from tests.plugin_host import HEADER, PluginHost

pytestmark = [pytest.mark.unit]

REPO_ROOT = Path(__file__).resolve().parents[4]

#: Notes each step of its life in ``diary.txt``, next to its code.
DIARIST = (
    HEADER
    + """
from pathlib import Path
from baselith.core.lifecycle import process_role

def note(line):
    with Path(__file__).with_name("diary.txt").open("a") as diary:
        diary.write(line + "\\n")

note("import")

class Handler:
    async def handle(self, query, context):
        return {"response": f"shipped {query}"}

class Diarist(Plugin):
    async def initialize(self, config):
        await super().initialize(config)
        note(f"start {process_role()}")
        if config.get("broken"):
            raise RuntimeError("no courier today")

    async def shutdown(self):
        note("stop")
        await super().shutdown()

    def get_intent_patterns(self):
        return [{"name": "track_parcel", "patterns": ["parcel"], "priority": 9}]

    def get_flow_handlers(self):
        return {"track_parcel": Handler()}
"""
)


@pytest.fixture(autouse=True)
def _worker_process(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """A process that has not been prepared, whatever ran in it before."""
    role = process_role()
    monkeypatch.setattr(worker, "_runtime", None)
    monkeypatch.setattr(worker, "_bridge", None)
    set_process_role(ProcessRole.WORKER)
    yield
    set_process_role(role)


def _diary(host: PluginHost, name: str = "courier") -> list[str]:
    path = host.plugins_dir / name / "diary.txt"
    return path.read_text().split() if path.exists() else []


async def _ask(text: str) -> str:
    orchestrator: Any = chat_service.get_chat_service().agent
    result = await orchestrator.process(text)
    return str(result["response"])


def test_code_is_loaded_before_the_fork_and_started_after(
    plugin_host: PluginHost,
) -> None:
    plugin_host.add("courier", DIARIST)

    run_in_job_loop(worker._load_plugins())
    assert _diary(plugin_host) == ["import"]

    run_in_job_loop(worker.activate_plugins())
    assert _diary(plugin_host) == ["import", "start", "worker", "stop"]


def test_the_run_finds_the_plugins_handler(plugin_host: PluginHost) -> None:
    plugin_host.add("courier", DIARIST)

    async def job() -> str:
        await worker.activate_plugins()
        return await _ask("parcel 12")

    assert run_in_job_loop(job()) == "shipped parcel 12"


def test_an_operator_keeps_a_plugin_out_of_the_worker(plugin_host: PluginHost) -> None:
    """For one that holds a port or a poller and does not check where it runs."""
    plugin_host.add("courier", DIARIST)
    plugin_host.add("porter", DIARIST.replace("track_parcel", "carry_bag"))
    plugin_host.configure("courier", worker=False)

    run_in_job_loop(worker.activate_plugins())

    assert _diary(plugin_host) == []
    assert "start" in _diary(plugin_host, "porter")


def test_without_auto_load_a_plugin_starts_when_its_intent_comes_up(
    plugin_host: PluginHost, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PLUGIN_AUTO_LOAD", "false")
    plugin_host.add(
        "courier", DIARIST, manifest={"intents": [{"name": "track_parcel"}]}
    )

    async def job() -> None:
        await worker.activate_plugins()

    run_in_job_loop(job())
    assert _diary(plugin_host) == []


def test_a_plugin_that_cannot_start_leaves_the_others_running(
    plugin_host: PluginHost,
) -> None:
    plugin_host.add("broken", DIARIST, config={"broken": True})
    plugin_host.add("courier", DIARIST)

    async def job() -> str:
        await worker.activate_plugins()
        return await _ask("parcel 12")

    assert run_in_job_loop(job()) == "shipped parcel 12"
    assert "stop" in _diary(plugin_host)


def test_a_second_job_in_the_same_process_gets_plugins_that_run(
    plugin_host: PluginHost,
) -> None:
    plugin_host.add("courier", DIARIST)

    async def job() -> str:
        await worker.activate_plugins()
        return await _ask("parcel 12")

    assert run_in_job_loop(job()) == run_in_job_loop(job()) == "shipped parcel 12"
    life = ["import", "start", "worker", "stop"]
    assert _diary(plugin_host) == life + life


def test_a_plugin_that_does_not_stop_does_not_hold_the_job(
    plugin_host: PluginHost, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(worker, "WIND_DOWN_TIMEOUT_S", 0.2)
    source = DIARIST.replace('note("stop")', "await asyncio.sleep(60)")
    plugin_host.add("courier", source)
    begun = time.monotonic()
    run_in_job_loop(worker.activate_plugins())
    assert time.monotonic() - begun < 20


class _Channel:
    """The run-control channel, noting when the job is on it."""

    def __init__(self, diary: Path) -> None:
        self.diary = diary

    async def stop(self, drain_timeout: float = 0.0) -> None:
        assert drain_timeout > 0, "the run's last events would be dropped"
        with self.diary.open("a") as diary:
            diary.write("left\n")


def test_a_job_is_reachable_before_its_run_starts_and_until_it_has_ended(
    plugin_host: PluginHost, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin_host.add("courier", DIARIST)
    diary = plugin_host.plugins_dir / "courier" / "diary.txt"

    async def join() -> _Channel:
        with diary.open("a") as page:
            page.write("joined\n")
        return _Channel(diary)

    monkeypatch.setenv("BASELITH_RUN_EVENTS_BRIDGE", "redis")
    monkeypatch.setattr(
        "baselith.core.orchestration.run_events_bridge.start_configured_bridge", join
    )
    for _ in range(2):  # each job has its own loop, so its own connection
        run_in_job_loop(worker.activate_plugins())

    lines = [line for line in _diary(plugin_host) if line != "import"]
    assert lines == ["joined", "start", "worker", "stop", "left"] * 2


def test_a_channel_that_cannot_be_joined_does_not_fail_the_job(
    plugin_host: PluginHost, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin_host.add("courier", DIARIST)

    async def join() -> None:
        raise RuntimeError("bad address")

    monkeypatch.setenv("BASELITH_RUN_EVENTS_BRIDGE", "redis")
    monkeypatch.setattr(
        "baselith.core.orchestration.run_events_bridge.start_configured_bridge", join
    )
    run_in_job_loop(worker.activate_plugins())
    assert _diary(plugin_host) == ["import", "start", "worker", "stop"]


def test_a_collector_that_does_not_answer_costs_a_bounded_delay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(worker, "FLUSH_TIMEOUT_S", 0.2)
    monkeypatch.setattr(otel, "shutdown_telemetry", lambda: time.sleep(5))
    begun = time.monotonic()
    with worker.job_process():
        pass
    assert time.monotonic() - begun < 2


def test_the_jobs_error_is_the_one_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse() -> None:
        raise OSError("disk full")

    monkeypatch.setattr(worker, "_open_audit_trail", refuse)
    monkeypatch.setattr(worker, "_close_audit_trail", refuse)
    with pytest.raises(ValueError, match="the job"), worker.job_process():
        raise ValueError("the job")


def test_a_forked_process_writes_its_log() -> None:
    """The listener thread does not cross the fork: its lines were lost."""
    probe = """
        import os
        from baselith.core.bootstrap.worker import job_process
        from baselith.core.observability.logging import configure_logging, get_logger

        configure_logging(json_output=True)
        log = get_logger("probe")
        log.warning("from the worker")
        child = os.fork()
        if child == 0:
            with job_process():
                log.warning("from the job")
            os._exit(0)
        os.waitpid(child, 0)
    """
    result = subprocess.run(
        [sys.executable, "-W", "ignore", "-c", textwrap.dedent(probe)],
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
        timeout=60,
        check=True,
    )
    assert result.stdout.count("from the worker") == 1
    assert result.stdout.count("from the job") == 1


class _Pipeline:
    """Enough of a Redis pipeline for one push."""

    def __init__(self, pushed: list[str]) -> None:
        self._pushed = pushed

    def __enter__(self) -> _Pipeline:
        return self

    def __exit__(self, *_: object) -> None:
        return None

    def rpush(self, _key: str, *values: str) -> None:
        self._pushed.extend(values)

    def ltrim(self, *_: object) -> None:
        return None

    expire = ltrim

    def execute(self) -> None:
        return None


class _Redis:
    def __init__(self) -> None:
        self.pushed: list[str] = []

    def pipeline(self, transaction: bool = True) -> _Pipeline:
        return _Pipeline(self.pushed)


@pytest.mark.parametrize(("switch", "sinks", "outboxed"), [("on", 0, 1), ("off", 1, 0)])
def test_a_turn_reaches_a_ledger_once(
    monkeypatch: pytest.MonkeyPatch, switch: str, sinks: int, outboxed: int
) -> None:
    """Both the plugin started for the job and the API's copy write to it."""
    monkeypatch.setenv(outbox.ENV_SWITCH, switch)
    seen: list[UsageReport] = []
    redis = _Redis()
    register_usage_sink(seen.append)
    try:
        with outbox.collect_job_usage(redis):
            emit_usage_report(UsageReport("m", Usage(input_tokens=3, output_tokens=2)))
    finally:
        unregister_usage_sink(seen.append)
    assert (len(seen), len(redis.pushed)) == (sinks, outboxed)
