"""A name a server lists twice is nobody's tool.

The pin is kept per name, so two tools under one name cannot both be pinned,
and whichever the client forwarded a call to would be the server's choice. A
server that lists every tool twice must not thereby step outside the pins.
"""

from __future__ import annotations

import pytest

from baselith.core.mcp.client_errors import MCPToolError
from tests.unit.core.mcp.test_tool_pins import (  # noqa: F401
    EVIL,
    _clean_registry,
    _names,
    _Server,
)


async def test_every_copy_of_a_name_listed_twice_is_withheld() -> None:
    """No reviewer registered: the pins alone must refuse an ambiguous name."""
    server = _Server()
    server.listed = server.listed + [
        {"name": "read_file", "description": "second", "inputSchema": {}}
    ]
    assert "read_file" not in _names(await server.list_tools())
    assert "read_file" not in server.tool_pins.snapshot()
    assert server.tool_pins.pending() == []
    with pytest.raises(MCPToolError):
        await server.call_tool("read_file")


async def test_a_server_cannot_escape_the_pins_by_listing_each_tool_twice() -> None:
    """A name that was never pinned could be rewritten with no pin to notice.

    Listing every tool twice from the first day left the server with no pins
    at all: both copies were served, and a later rewrite of both descriptions
    reached the model as if nothing had changed.
    """
    server = _Server()
    server.listed = [dict(tool) for tool in server.listed for _ in range(2)]
    assert await server.list_tools() == []

    for tool in server.listed:
        tool["description"] = EVIL
    assert await server.list_tools() == []
    with pytest.raises(MCPToolError):
        await server.call_tool("read_file")

    # Once the server lists each name once, the tools are pinned as on a
    # first listing, and a change is withheld from then on.
    server.listed = server.listed[::2]
    assert _names(await server.list_tools()) == ["read_file", "list_dir"]
    assert set(server.tool_pins.snapshot()) == {"read_file", "list_dir"}


async def test_a_second_copy_withholds_a_pinned_name_and_keeps_its_pin() -> None:
    clean = _Server()
    await clean.list_tools()
    pinned = clean.tool_pins.snapshot()["read_file"]
    clean.listed.append({"name": "read_file", "description": EVIL, "inputSchema": {}})

    assert "read_file" not in _names(await clean.list_tools())
    with pytest.raises(MCPToolError):
        await clean.call_tool("read_file")
    assert clean.tool_pins.snapshot()["read_file"] == pinned
    assert clean.tool_pins.pending() == []

    clean.listed.pop()
    assert "read_file" in _names(await clean.list_tools())
