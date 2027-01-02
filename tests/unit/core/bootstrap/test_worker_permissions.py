"""A plugin's declaration holds in the worker, whether or not it was started there.

A queued job runs under the identity of the plugin that queued it and starts no
plugin. The guards looked the declaration up among the *started* ones, found
none, and read that as "declared nothing": under ``enforce`` the job reached
what the same plugin was refused in the API. Each case goes through
``prepare_worker`` and the worker's own ``perform_job``.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from rq import Worker

from baselith.core.bootstrap import plugin_host as host_module
from baselith.core.bootstrap import worker
from baselith.core.lifecycle import process_role, set_process_role
from baselith.core.plugins.access import (
    SecretNotPermittedError,
    ToolNotPermittedError,
    check_tool_permitted,
)
from baselith.core.plugins.egress import EgressNotPermittedError
from baselith.core.security.secrets import get_secret
from baselith.core.security.ssrf import SsrfPolicy, assert_url_safe
from baselith.core.task_queue.worker import TenantAwareWorker
from tests.plugin_host import PluginHost

DECLARED = {
    "permissions": {
        "network": {"egress": ["api.github.com"]},
        "tools": ["weigh"],
        "secrets": ["COURIER_TOKEN"],
    }
}


def _reach(url: str) -> None:
    """Screen ``url`` as an outbound call would, without resolving its name."""
    assert_url_safe(url, SsrfPolicy(allow_internal=True))


@pytest.fixture(autouse=True)
def _a_new_worker(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    role = process_role()
    monkeypatch.setattr(worker, "_runtime", None)
    # It freezes the garbage collector of the process, which is pytest's here.
    monkeypatch.setattr("baselith.core.task_queue.jobs.preload", lambda: None)
    monkeypatch.setenv("BASELITH_PLUGIN_PERMISSIONS", "enforce")
    monkeypatch.setenv("UNDECLARED_TOKEN", "x")
    yield
    set_process_role(role)


def _run_as(plugin: str, body: Callable[[], Any]) -> Any:
    """Run ``body`` as a job ``plugin`` queued, on the worker's own path."""
    queue_worker = object.__new__(TenantAwareWorker)
    job = SimpleNamespace(
        id="j", origin="default", meta={"plugin": plugin, "tenant_id": "t"}
    )
    outcome: list[Any] = []
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(Worker, "perform_job", lambda *_: outcome.append(body()) or True)
        queue_worker.perform_job(job, SimpleNamespace(name="default"))
    return outcome[0]


def _is_held_to_its_declaration(plugin: str) -> None:
    for refused, call in [
        (ToolNotPermittedError, lambda: check_tool_permitted("charge_card")),
        (SecretNotPermittedError, lambda: get_secret("UNDECLARED_TOKEN")),
        (EgressNotPermittedError, lambda: _reach("https://evil.test/")),
    ]:
        with pytest.raises(refused):
            _run_as(plugin, call)


@pytest.mark.parametrize("config", [{}, {"worker": False}, {"enabled": False}])
def test_a_job_is_held_to_the_declaration_of_its_plugin(
    plugin_host: PluginHost, config: dict[str, Any]
) -> None:
    plugin_host.add("courier", manifest=DECLARED, config=config)
    worker.prepare_worker()

    _is_held_to_its_declaration("courier")
    _run_as("courier", lambda: check_tool_permitted("weigh"))
    _run_as("courier", lambda: _reach("https://api.github.com/x"))


def test_a_plugin_that_declared_nothing_is_left_alone(plugin_host: PluginHost) -> None:
    plugin_host.add("courier")
    plugin_host.add("porter", config={"worker": False})
    worker.prepare_worker()

    for name in ("courier", "porter"):
        _run_as(name, lambda: check_tool_permitted("charge_card"))
        _run_as(name, lambda: _reach("https://evil.test/"))


def test_a_worker_that_could_not_read_its_plugins_refuses(
    plugin_host: PluginHost, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It still takes jobs, and cannot tell what their plugin declared."""
    plugin_host.add("courier", manifest=DECLARED)

    def broken(*_: Any) -> None:
        raise RuntimeError("unreadable configuration")

    monkeypatch.setattr(host_module, "declare_resources", broken)
    worker.prepare_worker()

    _is_held_to_its_declaration("courier")
    check_tool_permitted("charge_card")  # core traffic is never gated


def test_a_plugin_this_worker_does_not_have_is_refused(
    plugin_host: PluginHost,
) -> None:
    plugin_host.add("courier", manifest=DECLARED)
    worker.prepare_worker()
    _is_held_to_its_declaration("left_over")
