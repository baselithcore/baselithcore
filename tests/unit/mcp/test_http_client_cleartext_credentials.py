"""The MCP HTTP client never attaches a credential to a plain-http public host.

A bearer token in ``headers``/``auth`` (or one a 401 hook supplies) is sent over
``https``, or over plain ``http`` only to loopback and cluster-internal hosts.
Anything else is refused before a byte leaves the process.
"""

from __future__ import annotations

from collections.abc import Mapping

import httpx
import pytest

from baselith.core.mcp.client_errors import MCPAuthError, MCPBlockedError
from baselith.core.mcp.http_client_transport import HTTPClientTransport
from baselith.core.security.ssrf import SsrfError

PING = {"jsonrpc": "2.0", "id": 7, "method": "ping"}
OK = {"jsonrpc": "2.0", "id": 7, "result": {}}


def _recorder(
    status: int = 200,
) -> tuple[httpx.MockTransport, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if status == 401:
            return httpx.Response(401, headers={"WWW-Authenticate": 'Bearer realm="x"'})
        return httpx.Response(200, json=OK)

    return httpx.MockTransport(handler), seen


def test_static_authorization_over_public_http_is_refused_at_construction(
    internal_ok: None,
) -> None:
    transport, seen = _recorder()
    with pytest.raises(MCPBlockedError) as info:
        HTTPClientTransport(
            "http://mcp.example.com/mcp",
            headers={"Authorization": "Bearer top-secret-token"},
            httpx_transport=transport,
        )
    assert "top-secret-token" not in str(info.value)
    assert "Authorization" in str(info.value)
    assert isinstance(info.value, SsrfError)  # an egress-policy refusal
    assert seen == []


def test_api_key_header_over_public_http_is_refused(internal_ok: None) -> None:
    with pytest.raises(MCPBlockedError):
        HTTPClientTransport(
            "http://mcp.example.com/mcp", headers={"X-Api-Key": "k-123456789"}
        )


def test_auth_provider_over_public_http_is_refused(internal_ok: None) -> None:
    async def provider() -> Mapping[str, str]:
        return {"Authorization": "Bearer t"}

    with pytest.raises(MCPBlockedError):
        HTTPClientTransport("http://mcp.example.com/mcp", auth=provider)


async def test_header_supplied_after_a_401_never_leaves_over_public_http(
    internal_ok: None,
) -> None:
    """The 401 hook may only add a credential after the first request; that
    credential is checked too, and the retry that would carry it is not sent."""
    transport, seen = _recorder(status=401)

    async def refresh(error: MCPAuthError) -> Mapping[str, str] | None:
        return {"Authorization": "Bearer fresh-token-value"}

    t = HTTPClientTransport(
        "http://mcp.example.com/mcp", httpx_transport=transport, on_unauthorized=refresh
    )
    try:
        with pytest.raises(MCPBlockedError) as info:
            await t.send(PING)
    finally:
        await t.close()
    assert "fresh-token-value" not in str(info.value)
    assert len(seen) == 1  # only the credential-free first attempt was sent
    assert "authorization" not in seen[0].headers


async def test_https_with_credentials_is_unchanged(internal_ok: None) -> None:
    transport, seen = _recorder()
    t = HTTPClientTransport(
        "https://mcp.example.com/mcp",
        headers={"Authorization": "Bearer ok"},
        httpx_transport=transport,
    )
    try:
        assert await t.send(PING) == OK
    finally:
        await t.close()
    assert seen[0].headers["authorization"] == "Bearer ok"


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost:8080/mcp",
        "http://127.0.0.1:8080/mcp",
        "http://mcp-svc:8080/mcp",
        "http://mcp.ns.svc.cluster.local/mcp",
    ],
)
async def test_loopback_and_cluster_internal_http_keep_working(
    internal_ok: None, url: str
) -> None:
    transport, seen = _recorder()
    t = HTTPClientTransport(
        url, headers={"Authorization": "Bearer ok"}, httpx_transport=transport
    )
    try:
        assert await t.send(PING) == OK
    finally:
        await t.close()
    assert seen[0].headers["authorization"] == "Bearer ok"


async def test_plain_http_without_a_credential_is_unchanged(internal_ok: None) -> None:
    transport, _ = _recorder()
    t = HTTPClientTransport(
        "http://mcp.example.com/mcp",
        headers={"Accept-Language": "en"},
        httpx_transport=transport,
    )
    try:
        assert await t.send(PING) == OK
    finally:
        await t.close()


async def test_private_address_literal_is_allowed_only_with_internal_endpoints(
    mcp_env,
) -> None:
    """``MCP_ALLOW_INTERNAL_ENDPOINTS`` already declares the LAN trusted."""
    with pytest.raises(MCPBlockedError):
        HTTPClientTransport(
            "http://10.0.0.5/mcp", headers={"Authorization": "Bearer t"}
        )
    mcp_env(MCP_ALLOW_INTERNAL_ENDPOINTS="true")
    transport, _ = _recorder()
    t = HTTPClientTransport(
        "http://10.0.0.5/mcp",
        headers={"Authorization": "Bearer t"},
        httpx_transport=transport,
    )
    await t.close()


async def test_the_client_surfaces_the_refusal_on_connect(internal_ok: None) -> None:
    from baselith.core.mcp.client import MCPClient

    client = MCPClient(
        url="http://mcp.example.com/mcp", http_headers={"Authorization": "Bearer abc"}
    )
    with pytest.raises(MCPBlockedError):
        await client.connect()
