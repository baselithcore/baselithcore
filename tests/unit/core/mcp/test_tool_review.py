"""Reviewers see, and can filter, a server's tool list before a model does.

A tool a reviewer withholds must be gone from everything ``list_tools`` hands
on: the returned descriptors and the HTTP transport's schema mirror. With no
reviewer registered, nothing changes.
"""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Sequence
from types import SimpleNamespace
from typing import Any

import pytest

from baselith.core.mcp import tool_review
from baselith.core.mcp.client import MCPClient, MCPServerInfo
from baselith.core.mcp.client_operations import OperationsMixin
from baselith.core.mcp.client_types import MCPToolInfo
from baselith.core.mcp.pool import MCPConnectionPool
from baselith.core.mcp.tool_review import (
    MCPServerRef,
    ToolListReview,
    http_server_identity,
    register_tool_list_reviewer,
    reset_tool_list_reviewers,
    review_tool_list,
    stdio_server_identity,
)

pytestmark = [pytest.mark.unit]

_RAW = [
    {"name": "a", "description": "first", "inputSchema": {"type": "object"}},
    {"name": "b", "description": "second", "inputSchema": {"x-b": True}},
    {"name": "c", "description": "third", "inputSchema": {"x-c": True}},
]
_SERVER = MCPServerRef(identity="url:https://mcp.example.com/mcp", transport="http")


@pytest.fixture(autouse=True)
def _clean_registry() -> Any:
    reset_tool_list_reviewers()
    yield
    reset_tool_list_reviewers()


class _Client(OperationsMixin):
    """The operations mixin over a canned ``tools/list`` reply."""

    def __init__(self, *, http: bool = True) -> None:
        self.input_provider = None
        self.cache = None
        self._http = SimpleNamespace(tool_schemas=None) if http else None
        self.server_name: str | None = "weather"
        self._review_target = ("url:https://mcp.example.com/mcp", "http")
        self.requests = 0

    def _ensure_connected(self) -> None:  # type: ignore[override]
        return None

    async def _send_request(  # type: ignore[override]
        self, method: str, params: dict[str, Any]
    ) -> dict[str, Any]:
        self.requests += 1
        return {"tools": [dict(t) for t in _RAW]}


def _infos() -> list[MCPToolInfo]:
    return [MCPToolInfo.from_wire(t) for t in _RAW]


def _allow(*names: str, seen: list[list[str]] | None = None) -> Any:
    async def reviewer(
        server: MCPServerRef, tools: Sequence[MCPToolInfo]
    ) -> ToolListReview:
        if seen is not None:
            seen.append([t.name for t in tools])
        return ToolListReview(
            allowed=frozenset(names),
            reasons={t.name: "quarantined" for t in tools if t.name not in names},
        )

    return reviewer


def _names(tools: Sequence[MCPToolInfo]) -> list[str]:
    return [t.name for t in tools]


# --- semantics ----------------------------------------------------------------


async def test_without_a_reviewer_the_listing_is_untouched() -> None:
    tools = _infos()
    assert await review_tool_list(_SERVER, tools) is tools

    client = _Client()
    listed = await client.list_tools()
    assert _names(listed) == ["a", "b", "c"]
    assert set(client._http.tool_schemas) == {"a", "b", "c"}


async def test_reviewers_run_in_order_and_see_what_the_previous_left() -> None:
    seen: list[list[str]] = []
    register_tool_list_reviewer(_allow("a", "c", seen=seen), owner="first")
    register_tool_list_reviewer(_allow("c", "a", seen=seen), owner="second")
    result = await review_tool_list(_SERVER, _infos())
    assert seen == [["a", "b", "c"], ["a", "c"]]
    # Order is the server's, not the reviewer's.
    assert _names(result) == ["a", "c"]


async def test_the_result_is_the_intersection_of_the_allowed_sets() -> None:
    register_tool_list_reviewer(_allow("a", "b"), owner="first")
    register_tool_list_reviewer(_allow("b", "c"), owner="second")
    assert _names(await review_tool_list(_SERVER, _infos())) == ["b"]


async def test_none_and_allowed_none_keep_everything() -> None:
    async def silent(server: MCPServerRef, tools: Sequence[MCPToolInfo]) -> None:
        return None

    async def permissive(
        server: MCPServerRef, tools: Sequence[MCPToolInfo]
    ) -> ToolListReview:
        return ToolListReview()

    register_tool_list_reviewer(silent, owner="silent")
    register_tool_list_reviewer(permissive, owner="permissive")
    assert _names(await review_tool_list(_SERVER, _infos())) == ["a", "b", "c"]


def _raising() -> Any:
    async def reviewer(server: MCPServerRef, tools: Sequence[MCPToolInfo]) -> Any:
        raise RuntimeError("policy store down")

    return reviewer


async def test_a_failing_fail_closed_reviewer_withholds_the_whole_listing() -> None:
    register_tool_list_reviewer(_raising(), owner="strict")
    assert await review_tool_list(_SERVER, _infos()) == []


async def test_a_failing_fail_open_reviewer_is_ignored() -> None:
    register_tool_list_reviewer(_raising(), owner="lenient", fail_closed=False)
    register_tool_list_reviewer(_allow("a"), owner="next")
    assert _names(await review_tool_list(_SERVER, _infos())) == ["a"]


async def test_a_verdict_of_the_wrong_type_counts_as_a_failure() -> None:
    async def wrong(server: MCPServerRef, tools: Sequence[MCPToolInfo]) -> Any:
        return ["a"]

    unregister = register_tool_list_reviewer(wrong, owner="wrong")
    assert await review_tool_list(_SERVER, _infos()) == []
    unregister()
    register_tool_list_reviewer(wrong, owner="wrong", fail_closed=False)
    assert _names(await review_tool_list(_SERVER, _infos())) == ["a", "b", "c"]


@pytest.fixture
def _short_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    config = SimpleNamespace(mcp_tool_review_timeout_seconds=0.05)
    monkeypatch.setattr(tool_review, "get_mcp_config", lambda: config)


def _slow() -> Any:
    async def reviewer(
        server: MCPServerRef, tools: Sequence[MCPToolInfo]
    ) -> ToolListReview:
        await asyncio.sleep(5)
        return ToolListReview()

    return reviewer


@pytest.mark.usefixtures("_short_timeout")
async def test_a_slow_fail_closed_reviewer_withholds_the_listing() -> None:
    register_tool_list_reviewer(_slow(), owner="slow")
    assert await review_tool_list(_SERVER, _infos()) == []


@pytest.mark.usefixtures("_short_timeout")
async def test_a_slow_fail_open_reviewer_is_ignored() -> None:
    register_tool_list_reviewer(_slow(), owner="slow", fail_closed=False)
    assert _names(await review_tool_list(_SERVER, _infos())) == ["a", "b", "c"]


def test_the_default_timeout_is_two_seconds() -> None:
    from baselith.core.config.mcp import MCPConfig

    assert MCPConfig().mcp_tool_review_timeout_seconds == 2.0


async def test_unregister_removes_exactly_that_reviewer_and_is_idempotent() -> None:
    unregister = register_tool_list_reviewer(_allow("a"), owner="one")
    register_tool_list_reviewer(_allow("a", "b"), owner="two")
    unregister()
    unregister()
    assert _names(await review_tool_list(_SERVER, _infos())) == ["a", "b"]


def test_owner_is_required() -> None:
    with pytest.raises(ValueError):
        register_tool_list_reviewer(_allow("a"), owner=" ")


# --- the client ---------------------------------------------------------------


async def test_a_withheld_tool_is_not_mirrored_into_the_http_schemas() -> None:
    register_tool_list_reviewer(_allow("a", "c"), owner="guard")
    client = _Client()
    listed = await client.list_tools()
    assert _names(listed) == ["a", "c"]
    assert client._http.tool_schemas == {"a": {"type": "object"}, "c": {"x-c": True}}


async def test_the_reviewer_sees_the_server_ref_with_its_pool_name() -> None:
    refs: list[MCPServerRef] = []

    async def capture(server: MCPServerRef, tools: Sequence[MCPToolInfo]) -> None:
        refs.append(server)

    register_tool_list_reviewer(capture, owner="guard")
    await _Client().list_tools()
    assert refs == [
        MCPServerRef(
            identity="url:https://mcp.example.com/mcp",
            transport="http",
            name="weather",
        )
    ]


async def test_every_listing_is_reviewed_again() -> None:
    allowed = {"a", "b", "c"}

    async def changing(
        server: MCPServerRef, tools: Sequence[MCPToolInfo]
    ) -> ToolListReview:
        return ToolListReview(allowed=frozenset(allowed))

    register_tool_list_reviewer(changing, owner="guard")
    client = _Client()
    assert _names(await client.list_tools()) == ["a", "b", "c"]
    allowed.discard("b")
    # The second listing may come from the client's result cache; it is the
    # raw listing that is cached, so the new verdict applies at once.
    assert _names(await client.list_tools()) == ["a", "c"]
    assert set(client._http.tool_schemas) == {"a", "c"}


# --- identity -----------------------------------------------------------------


def test_http_identity_drops_credentials_query_and_fragment() -> None:
    secret = "tok" + "en-" + "9f8e7d6c5b4a"
    url = f"https://alice:{secret}@MCP.Example.com:8443/v1/mcp?api_key={secret}#frag"
    identity = http_server_identity(url)
    assert identity == "url:https://mcp.example.com:8443/v1/mcp"
    for leaked in (secret, "alice", "api_key", "frag", "?", "@", "#"):
        assert leaked not in identity


def test_http_identity_of_an_unparseable_url_is_a_digest() -> None:
    identity = http_server_identity("https://[::1/mcp?token=abc")
    assert identity.startswith("url:sha256:")
    assert "token" not in identity and "abc" not in identity


def test_stdio_identity_hashes_command_and_args_only() -> None:
    argv = ["/usr/bin/python3", "-m", "weather_server", "--port", "0"]
    expected = hashlib.sha256("\0".join(argv).encode("utf-8")).hexdigest()
    assert stdio_server_identity(argv) == f"stdio:{expected}"
    assert stdio_server_identity(argv) != stdio_server_identity(argv[:-1])


async def test_a_stdio_client_identity_never_contains_its_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import baselith.core.mcp.client as client_module

    secret = "sec" + "ret-" + "0a1b2c3d"
    argv = ["/usr/bin/python3", "-m", "weather_server"]
    monkeypatch.setattr(client_module, "resolve_command", lambda *_a: list(argv))

    async def spawn(cmd: list[str], env: dict[str, str] | None = None) -> Any:
        return SimpleNamespace(stdout=object(), stdin=object())

    async def handshake(self: Any) -> MCPServerInfo:
        self._connected = True
        return MCPServerInfo(name="weather", version="1", capabilities={})

    async def send(self: Any, method: str, params: dict[str, Any]) -> dict[str, Any]:
        return {"tools": [dict(t) for t in _RAW]}

    monkeypatch.setattr(client_module, "spawn", spawn)
    monkeypatch.setattr(MCPClient, "handshake", handshake)
    monkeypatch.setattr(MCPClient, "_send_request", send)
    refs: list[MCPServerRef] = []

    async def capture(server: MCPServerRef, tools: Sequence[MCPToolInfo]) -> None:
        refs.append(server)

    register_tool_list_reviewer(capture, owner="guard")
    client = MCPClient(command=list(argv), server_name="weather")
    await client.connect(env={"WEATHER_API_KEY": secret})
    await client.list_tools()
    assert refs == [
        MCPServerRef(
            identity=stdio_server_identity(argv), transport="stdio", name="weather"
        )
    ]
    assert secret not in repr(refs) and "WEATHER_API_KEY" not in repr(refs)


async def test_an_http_client_reports_its_redacted_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import baselith.core.mcp.http_client_transport as transport_module

    class _Transport:
        def __init__(self, url: str, **_kw: Any) -> None:
            self.url = url
            self.tool_schemas: dict[str, Any] | None = None

        async def close(self) -> None:
            return None

    async def handshake(self: Any) -> MCPServerInfo:
        self._connected = True
        return MCPServerInfo(name="remote", version="1", capabilities={})

    async def send(self: Any, method: str, params: dict[str, Any]) -> dict[str, Any]:
        return {"tools": [dict(t) for t in _RAW]}

    monkeypatch.setattr(transport_module, "HTTPClientTransport", _Transport)
    monkeypatch.setattr(MCPClient, "handshake", handshake)
    monkeypatch.setattr(MCPClient, "_send_request", send)
    refs: list[MCPServerRef] = []

    async def capture(
        server: MCPServerRef, tools: Sequence[MCPToolInfo]
    ) -> ToolListReview:
        refs.append(server)
        return ToolListReview(allowed=frozenset({"b"}))

    register_tool_list_reviewer(capture, owner="guard")
    userinfo = "tok" + "en-" + "abcdef"
    client = MCPClient(url=f"https://u:{userinfo}@mcp.example.com/mcp?k={userinfo}")
    await client.connect()
    assert _names(await client.list_tools()) == ["b"]
    assert refs == [
        MCPServerRef(identity="url:https://mcp.example.com/mcp", transport="http")
    ]
    assert set(client._http.tool_schemas) == {"b"}


# --- the pool names its clients -----------------------------------------------


async def _fake_connect(self: Any, *_a: Any, **_kw: Any) -> MCPServerInfo:
    return MCPServerInfo(name="x", version="1", capabilities={})


async def test_the_pool_names_a_client_it_registers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(MCPClient, "connect", _fake_connect)
    pool = MCPConnectionPool()
    await pool.add_server("weather", "server.py")
    await pool.add_client("db", MCPClient(url="https://db.example.com/mcp"))
    named = MCPClient(url="https://n.example.com/mcp", server_name="explicit")
    await pool.add_client("pool-name", named)
    assert pool.get_client("weather").server_name == "weather"
    assert pool.get_client("db").server_name == "db"
    assert pool.get_client("pool-name").server_name == "explicit"


def test_a_client_built_by_hand_has_no_name() -> None:
    assert MCPClient(url="https://mcp.example.com/mcp").server_name is None
