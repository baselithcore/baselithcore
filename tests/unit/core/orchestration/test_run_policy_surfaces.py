"""No way of running a tool is looser than the run's policy.

Every surface of ``_tool_surfaces`` against every kind of restriction. Each surface
carries the most permissive settings of its own (an autonomy policy that approves
everything, where it takes one), so what stops the call can only be the policy.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlparse

import pytest

from baselith.core.orchestration.run_policy import LOCKED, RunPolicy
from baselith.core.orchestration.run_policy_scope import RunPolicyScope
from baselith.core.workflows import nodes_http
from tests.unit.core.orchestration._run_policy_support import (
    SECURE,
    SUPERVISED,
    clean_levels,
    deployment,
    run_under,
)
from tests.unit.core.orchestration._tool_surfaces import ANSWERS, SURFACES, Surface

pytestmark = pytest.mark.unit

every_surface = pytest.mark.parametrize("surface", SURFACES, ids=lambda s: s.name)
#: Surfaces whose tool only reads: no approval level asks about them.
READS = frozenset({"swarm", "mcp_plugin_tool"})

#: What is refused whatever the tool does.
FORBIDS: dict[str, Callable[[str], RunPolicy]] = {
    "denied": lambda tool: RunPolicy(denied_tools=frozenset({tool})),
    "not_on_the_list": lambda _tool: RunPolicy(allowed_tools=frozenset({"other"})),
    "an_empty_list": lambda _tool: RunPolicy(allowed_tools=frozenset()),
    "denied_and_listed": lambda tool: RunPolicy(
        allowed_tools=frozenset({tool}), denied_tools=frozenset({tool})
    ),
    "locked": lambda _tool: LOCKED,
}


@pytest.fixture(autouse=True)
def _world(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(
        nodes_http,
        "resolve_pinned_target",
        lambda url, policy: (url, urlparse(url).hostname),
    )
    config = SimpleNamespace(
        code_enabled=True,
        autonomy_level="fully_autonomous",
        http_allow_internal=False,
        http_allowed_hosts="",
    )
    monkeypatch.setattr(
        "baselith.core.config.workflows.get_workflows_config", lambda: config
    )
    with clean_levels():
        yield


async def _ran(surface: Surface) -> bool:
    ran: list[str] = []

    async def effect() -> Any:
        ran.append(surface.name)
        return ANSWERS.get(surface.name, {"n": 1})

    try:
        await surface.run(effect)
    except PermissionError:
        pass  # how some surfaces report a refusal
    return bool(ran)


@every_surface
async def test_it_runs_where_nothing_forbids_it(surface: Surface) -> None:
    """The other half of every refusal below: this surface does run its tool."""
    assert await _ran(surface)
    with run_under(RunPolicy(allowed_tools=frozenset({surface.tool}))):
        assert await _ran(surface)


@every_surface
@pytest.mark.parametrize("rule", FORBIDS)
async def test_a_forbidden_tool_runs_from_no_surface(
    surface: Surface, rule: str
) -> None:
    with run_under(FORBIDS[rule](surface.tool)):
        assert not await _ran(surface)


@every_surface
async def test_an_autonomy_ceiling_holds_on_every_surface(surface: Surface) -> None:
    """With nobody to ask, what needs approval does not run; a read still does."""
    with run_under(RunPolicy(autonomy=SUPERVISED)):
        assert await _ran(surface) is (surface.name in READS)


@every_surface
async def test_the_secure_profile_holds_with_no_run_started(surface: Surface) -> None:
    """An agent in a script has no run, and is still in this deployment."""
    with deployment(SECURE):
        assert await _ran(surface) is (surface.name in READS)


@every_surface
async def test_a_run_inside_a_run_keeps_the_outer_policy(surface: Surface) -> None:
    outer = RunPolicy(denied_tools=frozenset({surface.tool}))
    with run_under(outer), run_under(RunPolicy()), RunPolicyScope():
        assert not await _ran(surface)
    assert await _ran(surface), "and the scope ends with the run"
