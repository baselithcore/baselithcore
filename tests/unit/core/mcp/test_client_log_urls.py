"""The MCP client never writes a raw server URL into a log or an error.

A capability URL's path is the credential, so the client logs the server
identity (secret segments digested, userinfo and query dropped) instead of
the URL, and no log call or raised message in ``baselith/core/mcp`` passes a
URL variable as it is.
"""

from __future__ import annotations

import ast
import hashlib
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest

from baselith.core.mcp.client import MCPClient, MCPServerInfo
from baselith.core.mcp.oauth_http import OAuthHTTP
from baselith.core.mcp.oauth_types import MCPOAuthError
from baselith.core.mcp.tool_review import http_server_identity

pytestmark = [pytest.mark.unit]

MCP_DIR = Path(__file__).resolve().parents[4] / "baselith" / "core" / "mcp"
# Named for where it sits in the URL, not for what it stands for: a name like
# "secret" makes a static analyser read this fake as sensitive data and report
# every log line the client writes. The test still asserts it never appears.
PATH_SEGMENT = "Zx9" + "qWert7" + "Yu1"
QUERY = "api" + "-" + "q9w8e7"
#: Calls whose result is safe to put in a message.
MASKERS = {"http_server_identity", "mask_url", "mask_urls_in_text"}
LOG_METHODS = {"debug", "info", "warning", "warn", "error", "exception", "critical"}


class _Recorder:
    def __init__(self) -> None:
        self.events: list[tuple[str, str, dict[str, Any]]] = []

    def __getattr__(self, level: str) -> Any:
        def log(event: str, *args: Any, **fields: Any) -> None:
            self.events.append((level, event, fields))

        return log


async def test_the_connect_log_shows_the_identity_not_the_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import baselith.core.mcp.client as client_module
    import baselith.core.mcp.http_client_transport as transport_module

    class _Transport:
        def __init__(self, url: str, **_kw: Any) -> None:
            self.tool_schemas: dict[str, Any] | None = None

        async def close(self) -> None:
            return None

    async def handshake(self: Any) -> MCPServerInfo:
        self._connected = True
        return MCPServerInfo(name="remote", version="1", capabilities={})

    recorder = _Recorder()
    monkeypatch.setattr(transport_module, "HTTPClientTransport", _Transport)
    monkeypatch.setattr(MCPClient, "handshake", handshake)
    monkeypatch.setattr(client_module, "logger", recorder)
    client = MCPClient(
        url=f"https://mcp.example.com/api/s/{PATH_SEGMENT}/mcp?token={QUERY}"
    )
    await client.connect()

    connected = [f for _, e, f in recorder.events if e == "mcp_client_connected"]
    digest = hashlib.sha256(PATH_SEGMENT.encode()).hexdigest()[:16]
    assert connected == [
        {
            "transport": "http",
            "server": f"url:https://mcp.example.com/api/s/<h:{digest}>/mcp",
            "era": "legacy",
            "server_name": "remote",
        }
    ]
    assert PATH_SEGMENT not in repr(recorder.events) and QUERY not in repr(
        recorder.events
    )


async def test_the_stdio_connecting_log_never_carries_an_argument(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A launcher is told its credential on the command line, as a URL or as a
    bare ``--api-key <value>`` pair; URL masking alone left the second form in
    the log, so no argument is logged at all."""
    import baselith.core.mcp.client as client_module
    from baselith.core.mcp.tool_review import stdio_server_identity

    bare_value = "bare" + "-" + "k7w3m9"
    argv = [
        "/usr/local/bin/npx",
        "remote-proxy",
        "--api-key",
        bare_value,
        f"https://mcp.example.com/s/{PATH_SEGMENT}/sse",
    ]
    recorder = _Recorder()
    monkeypatch.setattr(client_module, "resolve_command", lambda *_a: list(argv))
    monkeypatch.setattr(client_module, "logger", recorder)

    async def spawn(cmd: list[str], env: dict[str, str] | None = None) -> Any:
        raise RuntimeError("stop after the log")

    monkeypatch.setattr(client_module, "spawn", spawn)
    with pytest.raises(RuntimeError):
        await MCPClient(command=list(argv)).connect()
    connecting = [f for _, e, f in recorder.events if e == "mcp_client_connecting"]
    assert connecting == [
        {
            "executable": "npx",
            "arg_count": 4,
            "server": stdio_server_identity(argv),
        }
    ]
    rendered = repr(recorder.events)
    assert bare_value not in rendered
    assert "--api-key" not in rendered
    assert PATH_SEGMENT not in rendered
    assert "remote-proxy" not in rendered


def test_the_oauth_https_error_names_the_identity() -> None:
    http = OAuthHTTP()
    url = f"http://auth.example.com/s/{PATH_SEGMENT}/token?code={QUERY}"
    with pytest.raises(MCPOAuthError) as caught:
        http.require_https(url)
    message = str(caught.value)
    identity = http_server_identity(url)
    # The message is exactly the guard's sentence plus the identity, and the
    # identity's host is parsed rather than looked for inside the message.
    assert message == f"OAuth endpoint must use https: {identity}"
    assert urlsplit(identity.removeprefix("url:")).hostname == "auth.example.com"
    assert PATH_SEGMENT not in message and QUERY not in message


def _url_name(node: ast.AST) -> str | None:
    """The identifier of a bare ``url``-like variable or attribute, else None."""
    name = None
    if isinstance(node, ast.Name):
        name = node.id
    elif isinstance(node, ast.Attribute):
        name = node.attr
    return name if name is not None and "url" in name.lower() else None


def _raw_url_uses(tree: ast.AST) -> list[str]:
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr in LOG_METHODS:
                values = [*node.args, *(k.value for k in node.keywords)]
                for value in values:
                    candidates = [value]
                    if isinstance(value, ast.JoinedStr):
                        candidates = [
                            v.value
                            for v in value.values
                            if isinstance(v, ast.FormattedValue)
                        ]
                    found += [f"log:{n}" for n in map(_url_name, candidates) if n]
        if isinstance(node, ast.Raise) and node.exc is not None:
            for sub in ast.walk(node.exc):
                if isinstance(sub, ast.FormattedValue):
                    inner = sub.value
                    if isinstance(inner, ast.Call):
                        func = inner.func
                        called = func.id if isinstance(func, ast.Name) else None
                        if called in MASKERS or not inner.args:
                            continue
                        inner = inner.args[0]  # bounded(url, n) still echoes it
                    name = _url_name(inner)
                    if name:
                        found.append(f"raise:{name}")
    return found


def test_no_log_call_or_error_message_in_core_mcp_passes_a_raw_url() -> None:
    offenders = {
        path.name: uses
        for path in sorted(MCP_DIR.glob("*.py"))
        if (uses := _raw_url_uses(ast.parse(path.read_text(encoding="utf-8"))))
    }
    assert offenders == {}
