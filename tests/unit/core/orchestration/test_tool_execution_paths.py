"""One gate and one audit record, whichever way a tool is run.

Every surface of ``_tool_surfaces`` is held to the same four promises: a hook
that forbids a call stops it there too; a call leaves exactly one record of how it
ended, how long it took and the run it belongs to, and one written before it when it
can have an effect; a tool that raises or
returns a failure is never recorded as a success; an answer that was lost is
recorded as unknown.
"""

from __future__ import annotations

from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlparse

import pytest

import baselith.core.observability.audit as audit_module
from baselith.core.orchestration.hooks import (
    get_tool_hook_registry,
    reset_tool_hook_registry,
)
from baselith.core.workflows import nodes_http
from tests.unit.core.orchestration._tool_surfaces import ANSWERS, SURFACES, Surface

pytestmark = [pytest.mark.unit]

every_surface = pytest.mark.parametrize("surface", SURFACES, ids=lambda s: s.name)
#: Reads have no effect to lose, and no record before the call.
READS = ("swarm", "mcp_plugin_tool")
effectful = pytest.mark.parametrize(
    "surface",
    [s for s in SURFACES if s.name not in READS],
    ids=lambda s: s.name,
)


class _Sink:
    def __init__(self) -> None:
        self.events: list[Any] = []

    async def write(self, event: Any) -> None:
        self.events.append(event)

    @property
    def calls(self) -> list[Any]:
        return [e for e in self.events if e.event_type.value.startswith("tool.")]

    def one(self, surface: Surface) -> Any:
        """The only record of how a call ended, after the one that announced it.

        Two endings for one call is a failure, and so is a start that is missing,
        repeated, left by a refused call or by a read, or not linked to the end.
        """
        *before, last = self.calls
        refused = last.event_type == "tool.blocked"
        announced = 0 if refused or surface.name in READS else 1
        names = [(e.event_type.value, e.resource) for e in before]
        assert names == [("tool.start", surface.tool)] * announced
        for start in before:
            for key in ("call_id", "run_id", "args_digest", "agent_id"):
                assert start.details.get(key) == last.details.get(key)
            assert start.details["call_id"]
            assert "outcome" not in start.details
        return last


@pytest.fixture
def audit(monkeypatch: pytest.MonkeyPatch) -> _Sink:
    sink = _Sink()
    logger = audit_module.AuditLogger(sinks=[sink])
    monkeypatch.setattr(audit_module, "_audit_logger", logger)
    monkeypatch.setattr(audit_module, "get_audit_logger", lambda: logger)
    monkeypatch.setattr(
        "baselith.core.connectors.tools.get_audit_logger", lambda: logger
    )
    return sink


@pytest.fixture(autouse=True)
def _world(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(
        nodes_http,
        "resolve_pinned_target",
        lambda url, policy: (url, urlparse(url).hostname),
    )
    config = SimpleNamespace(
        code_enabled=True,
        autonomy_level="",
        http_allow_internal=False,
        http_allowed_hosts="",
    )
    monkeypatch.setattr(
        "baselith.core.config.workflows.get_workflows_config", lambda: config
    )
    reset_tool_hook_registry()
    yield
    reset_tool_hook_registry()


def _answer(surface: Surface) -> Any:
    return ANSWERS.get(surface.name, {"n": 1})


@every_surface
async def test_a_veto_stops_the_call_from_every_surface(
    surface: Surface, audit: _Sink
) -> None:
    ran: list[str] = []

    async def effect() -> Any:
        ran.append(surface.name)
        return _answer(surface)

    async def veto(event: Any) -> None:
        raise PermissionError(f"{event.tool_name} is forbidden")

    get_tool_hook_registry().register("pre", surface.tool, veto)

    await surface.run(effect)

    assert ran == []
    event = audit.one(surface)
    assert (event.event_type, event.resource) == ("tool.blocked", surface.tool)
    assert event.success is False
    assert event.details["outcome"] == "refused"
    assert "is forbidden" in event.details["reason"]
    assert event.details["run_id"]


@every_surface
async def test_a_call_leaves_one_complete_record_and_one_post_event(
    surface: Surface, audit: _Sink
) -> None:
    seen: list[Any] = []

    async def effect() -> Any:
        announced = [] if surface.name in READS else ["tool.start"]
        assert [e.event_type for e in audit.calls] == announced, "before the call"
        return _answer(surface)

    async def observe(event: Any) -> None:
        seen.append(event)

    get_tool_hook_registry().register("post", surface.tool, observe)

    await surface.run(effect)

    event = audit.one(surface)
    assert (event.event_type, event.resource) == ("tool.invoke", surface.tool)
    assert event.success is True
    assert event.details["outcome"] == "success"
    assert event.details["duration_ms"] >= 0
    assert event.details["run_id"]
    (post,) = seen
    assert post.metadata["ok"] is True


@every_surface
async def test_a_tool_that_raises_is_recorded_as_a_failure(
    surface: Surface, audit: _Sink
) -> None:
    async def effect() -> Any:
        raise ValueError("no such account")

    await surface.run(effect)

    event = audit.one(surface)
    assert event.success is False
    assert event.details["outcome"] == "failure"


@pytest.mark.parametrize(
    "surface", [s for s in SURFACES if s.refusal is not None], ids=lambda s: s.name
)
async def test_a_tool_that_returns_an_error_is_recorded_as_a_failure(
    surface: Surface, audit: _Sink
) -> None:
    async def effect() -> Any:
        return surface.refusal

    await surface.run(effect)

    event = audit.one(surface)
    assert event.success is False
    assert event.details["outcome"] == "failure"


@effectful
async def test_a_lost_answer_is_recorded_as_unknown(
    surface: Surface, audit: _Sink
) -> None:
    attempts: list[int] = []

    async def effect() -> Any:
        attempts.append(1)
        raise ConnectionResetError("connection reset")

    await surface.run(effect)

    assert attempts == [1], "a call that may have landed is never repeated"
    event = audit.one(surface)
    assert event.success is False
    assert event.details["outcome"] == "unknown"


async def test_a_connector_action_keeps_its_details_on_the_one_record(
    audit: _Sink,
) -> None:
    (surface,) = [s for s in SURFACES if s.name == "connector"]

    async def effect() -> Any:
        return surface.refusal

    await surface.run(effect)

    details = audit.one(surface).details
    assert (details["connector"], details["connector_action"]) == ("crm", "act")
    assert details["error"] == "no"
