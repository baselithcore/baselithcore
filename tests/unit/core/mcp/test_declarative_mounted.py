"""The mounted pool as a source of ReAct tools: wire names, listing, close.

``mounted_tool_fns`` is what the reasoning handler falls back to when a ReAct
request names no tools. The names it produces must survive both transports of
the loop (the text action grammar and the providers' native tool APIs).
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Any

import pytest

import baselith.core.config.mcp as mcp_config_module
from baselith.core.config.mcp import MCPConfig
from baselith.core.mcp.client_types import MCPToolInfo
from baselith.core.mcp.declarative import (
    get_mounted_pool,
    make_mcp_tool_fns,
    mounted_tool_fns,
    set_mounted_pool,
    wire_tool_name,
)
from baselith.core.mcp.pool import MCPConnectionPool

#: What the text-mode action grammar and the main providers' tool APIs accept.
_PORTABLE = re.compile(r"[A-Za-z0-9_]{1,64}")


@pytest.fixture(autouse=True)
def _no_published_pool() -> Iterator[None]:
    set_mounted_pool(None)
    yield
    set_mounted_pool(None)


@pytest.fixture
def declared(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two declared servers with different categories."""
    config = MCPConfig(
        MCP_SERVERS={
            "weather": {"url": "https://w.example.com/mcp"},
            "files": {
                "url": "https://f.example.com/mcp",
                "autonomy_category": "destructive",
            },
        }
    )
    monkeypatch.setattr(mcp_config_module, "_mcp_config", config)


class _Pool:
    """Duck-typed pool: a fixed listing and a call log."""

    def __init__(self, listing: dict[str, list[MCPToolInfo]]) -> None:
        self._listing = listing
        self.calls: list[tuple[str, str, dict[str, Any] | None]] = []

    async def list_all_tools(self) -> dict[str, list[MCPToolInfo]]:
        return self._listing

    async def call_tool(
        self, server_name: str, tool_name: str, arguments: dict[str, Any] | None = None
    ) -> Any:
        self.calls.append((server_name, tool_name, arguments))
        return "ok"


def _tool(name: str) -> MCPToolInfo:
    return MCPToolInfo(name=name, description="d", input_schema={})


class TestWireToolName:
    def test_joins_server_and_tool_with_double_underscore(self) -> None:
        assert wire_tool_name("weather", "get_forecast") == "weather__get_forecast"

    @pytest.mark.parametrize(
        ("server", "tool", "expected"),
        [
            ("my-server", "get", "my_server__get"),
            ("s", "files.read", "s__files_read"),
            ("s", "a-b.c", "s__a_b_c"),
        ],
    )
    def test_unsafe_characters_become_underscores(
        self, server: str, tool: str, expected: str
    ) -> None:
        name = wire_tool_name(server, tool)
        assert name == expected
        assert _PORTABLE.fullmatch(name)

    def test_long_name_is_cut_unique_and_stable(self) -> None:
        a = wire_tool_name("s" * 64, "a" * 64)
        b = wire_tool_name("s" * 64, "a" * 63 + "b")
        assert len(a) == len(b) == 64
        assert a != b
        assert a == wire_tool_name("s" * 64, "a" * 64)
        assert _PORTABLE.fullmatch(a)


class TestMakeToolFnsWireNames:
    def test_default_naming_is_unchanged(self) -> None:
        [d] = make_mcp_tool_fns(
            _Pool({}),  # type: ignore[arg-type]
            "s",
            [_tool("files.read")],
            autonomy_category="read_only",
        )
        assert d.name == "s.files.read"

    def test_wire_names_replace_the_dotted_form(self) -> None:
        [d] = make_mcp_tool_fns(
            _Pool({}),  # type: ignore[arg-type]
            "s",
            [_tool("files.read")],
            autonomy_category="read_only",
            wire_names=True,
        )
        assert d.name == "s__files_read"

    async def test_the_call_still_goes_out_under_the_tools_own_name(self) -> None:
        pool = _Pool({})
        [d] = make_mcp_tool_fns(
            pool,  # type: ignore[arg-type]
            "s",
            [_tool("files.read")],
            autonomy_category="read_only",
            wire_names=True,
        )
        await d.fn(path="/x")
        assert pool.calls == [("s", "files.read", {"path": "/x"})]

    def test_names_that_collide_after_the_mapping_keep_the_first(self) -> None:
        defs = make_mcp_tool_fns(
            _Pool({}),  # type: ignore[arg-type]
            "s",
            [_tool("a.b"), _tool("a_b"), _tool("c")],
            autonomy_category="read_only",
            wire_names=True,
        )
        assert [d.name for d in defs] == ["s__a_b", "s__c"]


class TestMountedToolFns:
    async def test_nothing_published_means_no_tools(self) -> None:
        assert get_mounted_pool() is None
        assert await mounted_tool_fns() == []

    async def test_reads_the_published_pool(self, declared: None) -> None:
        pool = _Pool({"weather": [_tool("get_forecast")]})
        set_mounted_pool(pool)  # type: ignore[arg-type]
        assert get_mounted_pool() is pool
        [d] = await mounted_tool_fns()
        assert d.name == "weather__get_forecast"

    async def test_each_tool_keeps_its_servers_declared_category(
        self, declared: None
    ) -> None:
        defs = await mounted_tool_fns(
            _Pool(  # type: ignore[arg-type]
                {"weather": [_tool("a")], "files": [_tool("rm")]}
            )
        )
        assert {d.name: d.category for d in defs} == {
            "weather__a": "read_only",
            "files__rm": "destructive",
        }

    async def test_an_unusable_server_name_is_skipped_not_fatal(
        self, declared: None
    ) -> None:
        defs = await mounted_tool_fns(
            _Pool(  # type: ignore[arg-type]
                {"bad name": [_tool("a")], "weather": [_tool("b")]}
            )
        )
        assert [d.name for d in defs] == ["weather__b"]

    async def test_a_name_taken_by_an_earlier_server_is_not_reused(
        self, declared: None
    ) -> None:
        # ``weather`` + ``x__y`` and ``weather__x`` + ``y`` would both read
        # ``weather__x__y`` once the separator is flattened.
        defs = await mounted_tool_fns(
            _Pool(  # type: ignore[arg-type]
                {"weather": [_tool("x__y")], "weather__x": [_tool("y")]}
            )
        )
        assert [d.name for d in defs] == ["weather__x__y"]

    async def test_a_server_that_listed_nothing_adds_nothing(
        self, declared: None
    ) -> None:
        assert await mounted_tool_fns(_Pool({"weather": []})) == []  # type: ignore[arg-type]


class TestPoolCloseAll:
    async def test_one_failing_disconnect_does_not_leave_the_rest_open(self) -> None:
        closed: list[str] = []

        class _Client:
            def __init__(self, name: str, fail: bool) -> None:
                self._name = name
                self._fail = fail

            async def disconnect(self) -> None:
                closed.append(self._name)
                if self._fail:
                    raise RuntimeError("wedged")

        pool = MCPConnectionPool()
        pool._clients = {  # type: ignore[assignment]
            "a": _Client("a", True),
            "b": _Client("b", False),
        }
        await pool.close_all()
        assert closed == ["a", "b"]
        assert pool._clients == {}
