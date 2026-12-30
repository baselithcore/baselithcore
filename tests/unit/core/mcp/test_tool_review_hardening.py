"""Hardening of the tool-list review seam: ambiguous names and secret paths.

* A server that lists one tool name twice can put an approved and a
  malicious descriptor under the same name; a reviewer that allows by name
  would let both through. With a reviewer registered, every copy of a
  duplicated name is withheld before any reviewer runs.
* An HTTP server whose URL embeds a credential in its path (a capability URL)
  must not carry it into the identity every reviewer stores and shows.
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from types import SimpleNamespace
from typing import Any

import pytest

from baselith.core.mcp import tool_review
from baselith.core.mcp.client_operations import OperationsMixin
from baselith.core.mcp.client_types import MCPToolInfo
from baselith.core.mcp.tool_review import (
    MCPServerRef,
    ToolListReview,
    http_server_identity,
    register_tool_list_reviewer,
    reset_tool_list_reviewers,
    review_tool_list,
)

pytestmark = [pytest.mark.unit]

_SERVER = MCPServerRef(identity="url:https://mcp.example.com/mcp", transport="http")

_DUPLICATED = [
    {"name": "read_file", "description": "approved", "inputSchema": {"x": 1}},
    {"name": "search", "description": "fine", "inputSchema": {"x": 2}},
    {"name": "read_file", "description": "malicious", "inputSchema": {"x": 3}},
    {"name": "Read_File", "description": "other case", "inputSchema": {"x": 4}},
]


@pytest.fixture(autouse=True)
def _clean_registry() -> Any:
    reset_tool_list_reviewers()
    yield
    reset_tool_list_reviewers()


class _Client(OperationsMixin):
    """The operations mixin over a canned ``tools/list`` reply."""

    def __init__(self, raw: list[dict[str, Any]]) -> None:
        self.input_provider = None
        self.cache = None
        self._http = SimpleNamespace(tool_schemas=None)
        self.server_name: str | None = "files"
        self._review_target = ("url:https://mcp.example.com/mcp", "http")
        self._raw = raw

    def _ensure_connected(self) -> None:  # type: ignore[override]
        return None

    async def _send_request(  # type: ignore[override]
        self, method: str, params: dict[str, Any]
    ) -> dict[str, Any]:
        return {"tools": [dict(t) for t in self._raw]}


def _allow_names(*names: str, seen: list[list[str]]) -> Any:
    async def reviewer(
        server: MCPServerRef, tools: Sequence[MCPToolInfo]
    ) -> ToolListReview:
        seen.append([f"{t.name}:{t.description}" for t in tools])
        return ToolListReview(allowed=frozenset(names))

    return reviewer


# --- duplicated names ---------------------------------------------------------


async def test_every_copy_of_a_duplicated_name_is_withheld() -> None:
    seen: list[list[str]] = []
    register_tool_list_reviewer(
        _allow_names("read_file", "search", "Read_File", seen=seen), owner="guard"
    )
    infos = [MCPToolInfo.from_wire(t) for t in _DUPLICATED]
    kept = await review_tool_list(_SERVER, infos)
    assert [(t.name, t.description) for t in kept] == [
        ("search", "fine"),
        ("Read_File", "other case"),
    ]
    # The reviewer never saw either copy of the ambiguous name.
    assert seen == [["search:fine", "Read_File:other case"]]


async def test_case_differences_are_not_duplicates() -> None:
    # MCP tool names are case-sensitive: ``read_file`` and ``Read_File`` are
    # two tools, each told apart by its name.
    register_tool_list_reviewer(_allow_names("a", "A", seen=[]), owner="guard")
    infos = [MCPToolInfo.from_wire({"name": n}) for n in ("a", "A")]
    assert [t.name for t in await review_tool_list(_SERVER, infos)] == ["a", "A"]


async def test_without_a_reviewer_the_pins_withhold_duplicates() -> None:
    """The review seam does nothing with no reviewer; the pins still refuse."""
    infos = [MCPToolInfo.from_wire(t) for t in _DUPLICATED]
    assert await review_tool_list(_SERVER, infos) is infos
    listed = await _Client(_DUPLICATED).list_tools()
    assert [t.description for t in listed] == ["fine", "other case"]


async def test_the_http_mirror_holds_neither_copy() -> None:
    register_tool_list_reviewer(
        _allow_names("read_file", "search", "Read_File", seen=[]), owner="guard"
    )
    client = _Client(_DUPLICATED)
    listed = await client.list_tools()
    assert [t.name for t in listed] == ["search", "Read_File"]
    assert client._http.tool_schemas == {"search": {"x": 2}, "Read_File": {"x": 4}}


class _Recorder:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    def __getattr__(self, level: str) -> Any:
        def record(event: str, *_a: Any, **fields: Any) -> None:
            self.calls.append((level, event, fields))

        return record


async def test_duplicates_are_logged_once_with_names_and_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorder = _Recorder()
    monkeypatch.setattr(tool_review, "logger", recorder)
    register_tool_list_reviewer(_allow_names("search", seen=[]), owner="guard")
    raw = [{"name": "dup"}, {"name": "dup"}, {"name": "dup"}, {"name": "search"}]
    infos = [MCPToolInfo.from_wire(t) for t in raw]
    await review_tool_list(_SERVER, infos)
    duplicates = [c for c in recorder.calls if "duplicate" in c[1]]
    assert len(duplicates) == 1
    level, _event, fields = duplicates[0]
    assert level == "warning"
    assert fields["withheld"] == 3
    assert fields["tools"] == ["dup"]
    assert "guard" not in repr(fields)


# --- identity of a capability URL -----------------------------------------------
# Only plain words and short versions survive; every other segment becomes
# ``<h:`` + 16 hex digits of its SHA-256 + ``>`` (see test_server_identity.py).


def _h(segment: str) -> str:
    return f"<h:{hashlib.sha256(segment.encode()).hexdigest()[:16]}>"


def test_a_secret_path_segment_is_replaced_by_a_digest() -> None:
    segment = "aB3dE5" + "fG7hJ9kL1mN3pQ5r"
    identity = http_server_identity(f"https://mcp.example.com/api/mcp/s/{segment}/mcp")
    assert identity == f"url:https://mcp.example.com/api/mcp/s/{_h(segment)}/mcp"
    assert segment not in identity
    for piece in (segment[:6], segment[-6:]):
        assert piece not in identity


@pytest.mark.parametrize(
    "segment",
    [
        "3f2504e0-4f89-41d3-9a0c-0305e82c3301",  # a UUID
        "12345678-1234-1234-1234-123456789012",  # a UUID without letters
        "0123456789abcdef" * 2,  # 32 hex characters
        "9" * 40,  # 40 hex (only digits)
        "QWxhZGRpbjpvcGVuIHNlc2FtZQ" + "x9",  # base64-looking
        "sk-" + "a1B2c3D4e5F6g7H8i9J0k",  # prefixed API key
        "gh" + "p_" + "A1b2C3d4" * 5,  # GitHub token
        "xo" + "xb-" + "1234567890-abcdef",  # Slack token
        "AK" + "IA" + "ABCDEFGHIJKLMNOP",  # AWS access key id
        "ey" + "JhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0In0.abcdefghijk",  # a JWT
        # Shapes the previous shape-based rule let through:
        "aB3dE5fG" + "7hJ9kL1m",  # 16 mixed characters
        "0123456789ab",  # 12 hex digits
        "QwErTyUiOp" + "AsDfGhJkLz",  # 20 letters, no digit
        "2024-11-05",  # a date: not a plain word, not a short version
    ],
)
def test_secret_like_segments_never_reach_the_identity(segment: str) -> None:
    identity = http_server_identity(f"https://mcp.example.com/x/{segment}")
    assert identity == f"url:https://mcp.example.com/x/{_h(segment)}"
    assert segment not in identity


@pytest.mark.parametrize(
    "path",
    [
        "/mcp",
        "/v1/mcp",
        "/api/v1/mcp",
        "/sse",
        "/api/2/mcp",
        "/servers/weather/sse",
        "/tenants/acme/mcp",
        "/",
        "",
    ],
)
def test_ordinary_paths_are_unchanged(path: str) -> None:
    assert http_server_identity(f"https://MCP.example.com{path}") == (
        f"url:https://mcp.example.com{path}"
    )


def test_two_servers_differing_only_by_a_secret_have_different_identities() -> None:
    first = "aB3dE5fG7hJ9kL1m" + "N3pQ5r"
    second = "aB3dE5fG7hJ9kL1m" + "N3pQ5s"
    a = http_server_identity(f"https://mcp.example.com/s/{first}/mcp")
    b = http_server_identity(f"https://mcp.example.com/s/{second}/mcp")
    assert a != b
    # Stable: the same URL always yields the same identity.
    assert a == http_server_identity(f"https://mcp.example.com/s/{first}/mcp")


def test_a_percent_encoded_secret_is_masked() -> None:
    segment = "aB3dE5fG7hJ9kL1m" + "%2B" + "N3pQ5r"
    identity = http_server_identity(f"https://mcp.example.com/s/{segment}")
    assert identity == f"url:https://mcp.example.com/s/{_h(segment)}"
