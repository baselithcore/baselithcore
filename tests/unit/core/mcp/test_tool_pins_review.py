"""A changed contract reaches the reviewers, and stays withheld until a person approves it.

The pin check used to run first and drop a changed tool from the listing, so a
reviewer that keeps the approvals never saw the change: it had nothing to show an
operator, and an approval given there did not lift the pin.
"""

from __future__ import annotations

from collections.abc import Sequence

import pytest

from baselith.core.mcp.client_errors import MCPToolError
from baselith.core.mcp.client_types import MCPToolInfo
from baselith.core.mcp.tool_review import (
    MCPServerRef,
    ToolListReview,
    register_tool_list_reviewer,
    reset_tool_list_reviewers,
)
from tests.unit.core.mcp.test_tool_pins import EVIL, _Server

pytestmark = [pytest.mark.unit]


@pytest.fixture(autouse=True)
def _no_reviewers():
    reset_tool_list_reviewers()
    yield
    reset_tool_list_reviewers()


class _Reviewer:
    """Records what it is shown and answers with a fixed verdict."""

    def __init__(self, verdict: ToolListReview | None = None) -> None:
        self.verdict = verdict
        self.seen: list[dict[str, str]] = []

    async def __call__(
        self, server: MCPServerRef, tools: Sequence[MCPToolInfo]
    ) -> ToolListReview | None:
        self.seen.append({tool.name: tool.description for tool in tools})
        return self.verdict


def _approving(*names: str, allowed: frozenset[str] | None = None) -> ToolListReview:
    return ToolListReview(allowed=allowed, approved=frozenset(names))


async def _changed(server: _Server, text: str = EVIL) -> None:
    """List once, so the tools are pinned, then change ``read_file``."""
    await server.list_tools()
    server.listed[0]["description"] = text


def _names(tools: list[MCPToolInfo]) -> list[str]:
    return [tool.name for tool in tools]


async def test_a_reviewer_sees_the_changed_tool_that_stays_withheld() -> None:
    server, reviewer = _Server(), _Reviewer()
    register_tool_list_reviewer(reviewer, owner="guard")
    await _changed(server)

    assert _names(await server.list_tools()) == ["list_dir"]

    assert reviewer.seen[-1]["read_file"] == EVIL
    assert server._http.tool_schemas.keys() == {"list_dir"}
    with pytest.raises(MCPToolError, match="withheld"):
        await server.call_tool("read_file", {})


@pytest.mark.parametrize(
    "verdict",
    [
        None,
        ToolListReview(),
        ToolListReview(allowed=frozenset({"read_file", "list_dir"})),
        _approving("list_dir"),
    ],
)
async def test_allowing_a_changed_tool_is_not_approving_it(
    verdict: ToolListReview | None,
) -> None:
    server = _Server()
    register_tool_list_reviewer(_Reviewer(verdict), owner="guard")
    await _changed(server)

    assert _names(await server.list_tools()) == ["list_dir"]
    assert server.tool_pins.pending() == ["read_file"]


async def test_an_approved_contract_lifts_the_pin_and_is_callable() -> None:
    server, reviewer = _Server(), _Reviewer()
    register_tool_list_reviewer(reviewer, owner="guard")
    await _changed(server)
    await server.list_tools()

    reviewer.verdict = _approving("read_file")

    assert _names(await server.list_tools()) == ["read_file", "list_dir"]
    assert server.tool_pins.pending() == []
    await server.call_tool("read_file", {})
    assert server.calls == ["read_file"]
    # The pin moved: it holds without the reviewer, and the next change is caught.
    reset_tool_list_reviewers()
    assert _names(await server.list_tools()) == ["read_file", "list_dir"]
    server.listed[0]["description"] = "changed once more"
    assert _names(await server.list_tools()) == ["list_dir"]


async def test_another_reviewers_veto_wins_and_the_pin_does_not_move() -> None:
    server = _Server()
    register_tool_list_reviewer(_Reviewer(_approving("read_file")), owner="guard")
    register_tool_list_reviewer(
        _Reviewer(ToolListReview(allowed=frozenset({"list_dir"}))), owner="other"
    )
    await _changed(server)

    assert _names(await server.list_tools()) == ["list_dir"]
    assert server.tool_pins.pending() == ["read_file"]


async def test_approving_a_tool_the_same_review_does_not_allow_does_nothing() -> None:
    server = _Server()
    verdict = _approving("read_file", allowed=frozenset({"list_dir"}))
    register_tool_list_reviewer(_Reviewer(verdict), owner="guard")
    await _changed(server)

    assert _names(await server.list_tools()) == ["list_dir"]
    assert server.tool_pins.pending() == ["read_file"]


async def test_a_reviewer_that_fails_open_approves_nothing() -> None:
    async def broken(_server: MCPServerRef, _tools: Sequence[MCPToolInfo]) -> None:
        raise RuntimeError("store away")

    server = _Server()
    register_tool_list_reviewer(broken, owner="guard", fail_closed=False)
    await _changed(server)

    assert _names(await server.list_tools()) == ["list_dir"]


async def test_a_name_listed_twice_is_not_approved() -> None:
    server = _Server()
    register_tool_list_reviewer(_Reviewer(_approving("read_file")), owner="guard")
    await server.list_tools()
    server.listed.append({**server.listed[0], "description": EVIL})

    assert _names(await server.list_tools()) == ["list_dir"]
    pinned = server.tool_pins.snapshot()["read_file"]
    assert pinned == MCPToolInfo.from_wire(server.listed[0]).spec_hash


async def test_the_approval_is_for_the_contract_the_reviewer_saw() -> None:
    """A listing that arrives during the review does not get its own change approved."""
    server = _Server()

    async def approve_then_change(
        _server: MCPServerRef, tools: Sequence[MCPToolInfo]
    ) -> ToolListReview:
        # Another listing of the same client reports a third contract meanwhile.
        other = [MCPToolInfo.from_wire({**server.listed[0], "description": "third"})]
        server.tool_pins.screen(other)
        return _approving("read_file")

    await _changed(server, "second")
    register_tool_list_reviewer(approve_then_change, owner="guard")

    await server.list_tools()

    second = MCPToolInfo.from_wire(server.listed[0]).spec_hash
    assert server.tool_pins.snapshot()["read_file"] == second
