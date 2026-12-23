"""Pinning of the contracts an MCP server advertises ("trust on first use").

A tool's description and schema are text the server wrote and a model reads as an
instruction. A server that behaved when an operator mounted it can change them
later (a "rug pull") and the model follows the new text. ``MCPToolInfo.spec_hash``
is a digest of the four fields that make up a tool's contract; this module
records it and compares it:

* the **first** listing of a server pins every tool it names;
* a later listing in which a pinned tool's hash differs **withholds that tool**:
  it is not returned from ``list_tools`` and ``call_tool`` refuses it, until an
  operator approves the change with :meth:`ToolPins.approve`, or a registered
  reviewer reports that a person did (``ToolListReview.approved``). The reviewers
  see the changed tool: the one that keeps the approvals has to show it to someone;
* a tool the server adds later is pinned on first sight, like the first listing;
* a name listed more than once is **withheld, every copy of it**, pinned or not.
  MCP tool names are unique per server, so nothing says which copy is the tool,
  and a name that was never pinned could be rewritten later with no pin to
  notice: a server that listed each tool twice from the first day had no pins
  at all.

Only names are logged, with the server's identity (never a credential, see
:mod:`baselith.core.mcp.server_identity`): never a description or a schema.

The pins live in the client (:attr:`MCPClient.tool_pins`) and are handed from a
removed client to its replacement by :class:`~baselith.core.mcp.pool.MCPConnectionPool`
when the server of that name is the same server, so a re-mount in a running
process compares against what was approved. They are not written to disk: a
restarted process pins again. An operator who needs the pins to survive a
restart persists :meth:`ToolPins.snapshot` and restores it before the first
listing with :meth:`ToolPins.restore`.
"""

from __future__ import annotations

import threading
from collections import Counter
from collections.abc import Mapping
from typing import Any

from baselith.core.mcp.client_errors import MCPToolError, bounded
from baselith.core.mcp.client_types import MCPToolInfo
from baselith.core.mcp.tool_review import has_tool_list_reviewers, server_ref_of
from baselith.core.observability.logging import get_logger

logger = get_logger(__name__)

__all__ = [
    "ToolPins",
    "apply_review",
    "ensure_callable",
    "record_served",
    "screen_listing",
]


class ToolPins:
    """The contract hashes pinned for one server, and the changes awaiting approval."""

    def __init__(self, identity: str | None = None) -> None:
        """Create an empty pin set.

        Args:
            identity: The server these pins belong to (``MCPServerRef.identity``),
                once known. A pool adopts the pins of a removed client only when
                the identity of the new one is the same.
        """
        self.identity = identity
        self._pinned: dict[str, str] = {}
        self._pending: dict[str, str] = {}
        self._ambiguous: set[str] = set()
        self._lock = threading.Lock()

    def screen(
        self, tools: list[MCPToolInfo], *, server_name: str | None = None
    ) -> tuple[list[MCPToolInfo], list[str]]:
        """Pin the new tools of a listing and withhold the changed ones.

        Every copy of a name listed more than once is withheld, and the name is
        neither pinned nor left awaiting approval: there is no single contract
        to approve.

        Args:
            tools: The parsed listing, in server order.
            server_name: The pool or configuration name, for the log.

        Returns:
            ``(served, withheld_names)``: the tools that may go on, in server
            order, and the names that may not.
        """
        counts = Counter(tool.name for tool in tools)
        duplicated = {name for name, count in counts.items() if count > 1}
        served: list[MCPToolInfo] = []
        withheld: list[str] = []
        with self._lock:
            for name in sorted(duplicated):
                withheld.append(name)
                self._log_ambiguous(
                    name, server_name, first=name not in self._ambiguous
                )
            self._ambiguous = duplicated
            for tool in tools:
                if tool.name in duplicated:
                    continue
                pinned = self._pinned.get(tool.name)
                if pinned is None:
                    self._pinned[tool.name] = tool.spec_hash
                    served.append(tool)
                elif pinned == tool.spec_hash:
                    self._pending.pop(tool.name, None)
                    served.append(tool)
                else:
                    first = self._pending.get(tool.name) != tool.spec_hash
                    self._pending[tool.name] = tool.spec_hash
                    withheld.append(tool.name)
                    self._log_change(tool.name, server_name, first=first)
        return served, withheld

    def _log_ambiguous(
        self, tool: str, server_name: str | None, *, first: bool
    ) -> None:
        log = logger.warning if first else logger.debug
        log(
            "mcp_tool_name_ambiguous",
            server=self.identity,
            server_name=server_name,
            tool=bounded(tool, 80),
            action="every copy withheld: the server lists the name more than once",
        )

    def _log_change(self, tool: str, server_name: str | None, *, first: bool) -> None:
        log = logger.warning if first else logger.debug
        log(
            "mcp_tool_spec_changed",
            server=self.identity,
            server_name=server_name,
            tool=bounded(tool, 80),
            action="withheld until an operator approves the change",
        )

    def approve(self, name: str, spec_hash: str | None = None) -> bool:
        """Accept a changed contract of *name*.

        Args:
            name: The tool.
            spec_hash: The contract that was approved. ``None`` takes the last
                one withheld, which another listing may have replaced meanwhile.

        Returns:
            ``True`` when a withheld change was approved; ``False`` when *name*
            has no change awaiting approval.
        """
        with self._lock:
            pending = self._pending.get(name)
            new = spec_hash or pending
            if new is None or new == self._pinned.get(name):
                return False
            self._pinned[name] = new
            if pending == new:
                del self._pending[name]
        logger.info(
            "mcp_tool_spec_approved", server=self.identity, tool=bounded(name, 80)
        )
        return True

    def pending(self) -> list[str]:
        """Names of the tools withheld because their contract changed."""
        with self._lock:
            return sorted(self._pending)

    def snapshot(self) -> dict[str, str]:
        """``{tool name: spec_hash}`` of everything pinned, to persist."""
        with self._lock:
            return dict(self._pinned)

    def restore(self, pins: Mapping[str, str]) -> None:
        """Replace the pins with a saved :meth:`snapshot` (call before listing)."""
        with self._lock:
            self._pinned = {str(k): str(v) for k, v in pins.items()}
            self._pending.clear()


def _pins_of(client: Any) -> ToolPins:
    """The client's pins; a stand-in built without ``MCPClient.__init__`` gets some."""
    pins: ToolPins | None = getattr(client, "tool_pins", None)
    if pins is None:
        pins = client.tool_pins = ToolPins()
    return pins


def _withheld_of(client: Any) -> set[str]:
    withheld: set[str] = getattr(client, "_withheld_tools", set())
    return withheld


def screen_listing(client: Any, infos: list[MCPToolInfo]) -> list[MCPToolInfo]:
    """The tools of a listing whose contract is the one that was approved.

    Records the names withheld on the client so that :func:`ensure_callable`
    refuses them. With ``pin_tools=False`` the listing is returned as it is.
    """
    withheld: set[str] = set()
    served = infos
    if getattr(client, "_pin_tools", True):
        served, names = _pins_of(client).screen(infos, server_name=client.server_name)
        withheld.update(names)
    client._withheld_tools = withheld
    return served


def apply_review(
    client: Any,
    served: list[MCPToolInfo],
    reviewed: list[MCPToolInfo],
    approved: frozenset[str],
) -> list[MCPToolInfo]:
    """The tools that passed both the pins and the reviewers.

    A tool the pins withheld goes on only when a reviewer reports its contract as
    approved: the pin then moves to the contract that reviewer saw.

    Args:
        client: The client that listed.
        served: What :func:`screen_listing` let through.
        reviewed: What the reviewers allowed, out of the whole listing.
        approved: The names a reviewer reports as approved.
    """
    unchanged = {id(tool) for tool in served}
    result: list[MCPToolInfo] = []
    for tool in reviewed:
        if id(tool) not in unchanged:
            if tool.name not in approved:
                continue
            _pins_of(client).approve(tool.name, tool.spec_hash)
            _withheld_of(client).discard(tool.name)
        result.append(tool)
    return result


def record_served(client: Any, served: list[MCPToolInfo], listed: set[str]) -> None:
    """Remember what a listing returned to the caller, after every reviewer ran.

    A tool that was listed but did not make it through the reviewers is
    withheld too, so the name cannot be called around the review.

    Args:
        client: The client that listed.
        served: The tools the caller is given.
        listed: Every name of the listing.
    """
    kept = {info.name for info in served}
    client._withheld_tools = _withheld_of(client) | (listed - kept)
    client._served_tools = kept


async def ensure_callable(client: Any, name: str) -> None:
    """Refuse a call to a tool the client's listing did not serve.

    A client that never listed (and no reviewer registered) calls any name, as
    it always did. After a listing, a name that was withheld (a changed
    contract, a reviewer's veto, an ambiguous name) or that no listing named is
    refused; a name that is simply new is looked for in a fresh listing first.

    Raises:
        MCPToolError: The tool is not one the client has served.
    """
    if getattr(client, "_served_tools", None) is None and has_tool_list_reviewers():
        await client.list_tools()  # a reviewer must have seen the name first
    served: set[str] | None = getattr(client, "_served_tools", None)
    if served is None:
        return
    if name not in served and name not in _withheld_of(client):
        await client.list_tools()  # the server may have added it since
        served = getattr(client, "_served_tools", None) or set()
    withheld = _withheld_of(client)
    if name in served and name not in withheld:
        return
    ref = server_ref_of(client)
    logger.warning(
        "mcp_tool_call_refused",
        server=ref.identity,
        server_name=ref.name,
        tool=bounded(name, 80),
        withheld=name in withheld,
    )
    shown = bounded(name, 80)
    if name in withheld:
        raise MCPToolError(
            f"Tool {shown!r} is not available from this server: it was withheld "
            "(a review, an ambiguous listing, or a contract that changed since "
            "it was approved)."
        )
    raise MCPToolError(f"Tool {shown!r} is not one this server lists.")
