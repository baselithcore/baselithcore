"""
MCP Client Implementation.

Allows the Baselith-Core to consume tools from external MCP servers.

Usage:
    from baselith.core.mcp import MCPClient

    async with MCPClient("path/to/server.py") as client:
        tools = await client.list_tools()
        result = await client.call_tool("tool_name", {"arg": "value"})
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from baselith.core.config import get_mcp_config
from baselith.core.mcp.cache import ResultCache
from baselith.core.mcp.client_errors import (
    MCPAuthError,
    MCPClientError,
    MCPProtocolError,
    MCPToolError,
    MCPTransportError,
    bounded,
)
from baselith.core.mcp.client_handshake import HandshakeMixin
from baselith.core.mcp.client_operations import OperationsMixin
from baselith.core.mcp.client_types import MCPToolInfo
from baselith.core.mcp.modern import MODERN_PROTOCOL_VERSION, client_request_meta
from baselith.core.mcp.server_requests import answer_server_request
from baselith.core.mcp.stdio_client_transport import (
    read_response,
    resolve_command,
    spawn,
    validate_command,
    write_message,
)
from baselith.core.mcp.tool_pins import ToolPins
from baselith.core.mcp.tool_review import http_server_identity, stdio_server_identity
from baselith.core.observability.logging import get_logger

if TYPE_CHECKING:
    import httpx

    from baselith.core.mcp.http_client_transport import HeaderProvider, UnauthorizedHook

logger = get_logger(__name__)

# Modern protocol versions this client can drive, newest first. Legacy
# revisions are reached through the `initialize` handshake instead.
MODERN_CLIENT_VERSIONS = (MODERN_PROTOCOL_VERSION,)


@dataclass
class MCPServerInfo:
    """Information about a connected MCP server."""

    name: str
    version: str
    capabilities: dict[str, Any]


class MCPClient(HandshakeMixin, OperationsMixin):
    """
    Client for connecting to MCP servers.

    Supports stdio transport for local Python/Node.js servers and the
    Streamable HTTP transport for remote servers via ``url=``. Dual-era:
    the protocol era is probed on connect (see
    :class:`~baselith.core.mcp.client_handshake.HandshakeMixin`).

    Example:
        async with MCPClient("./tools/weather_server.py") as client:
            tools = await client.list_tools()
            result = await client.call_tool("get_weather", {"city": "Rome"})

        async with MCPClient(url="https://host/mcp",
                             http_headers={"Authorization": "Bearer <t>"}) as c:
            tools = await c.list_tools()
    """

    def __init__(
        self,
        server_script: str | None = None,
        command: list[str] | None = None,
        url: str | None = None,
        http_headers: dict[str, str] | None = None,
        input_provider: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]
        | None = None,
        client_capabilities: dict[str, Any] | None = None,
        *,
        auth: HeaderProvider | None = None,
        on_unauthorized: UnauthorizedHook | None = None,
        allowed_hosts: Iterable[str] | None = None,
        max_response_bytes: int | None = None,
        httpx_transport: httpx.AsyncBaseTransport | None = None,
        server_name: str | None = None,
        pin_tools: bool = True,
    ) -> None:
        """
        Initialize MCP client.

        Args:
            server_script: Path to server script (.py or .js)
            command: Custom command to run (overrides server_script)
            url: Streamable HTTP endpoint of a remote MCP server
                (takes precedence over script/command)
            http_headers: Static headers for the HTTP transport
                (e.g. ``{"Authorization": "Bearer <token>"}``)
            input_provider: Async callback fulfilling an ``InputRequests`` map
                (elicitation / sampling / roots) so multi round-trip requests
                complete transparently. Without one the client declares no such
                capability and a server may not ask.
            client_capabilities: Capabilities advertised on every modern
                request (and on the legacy ``initialize``). Derived from
                *input_provider* when omitted; ``{}`` without one.
            auth: Async callable returning HTTP headers, evaluated for every
                request so a refreshed token is picked up (HTTP only).
            on_unauthorized: Async hook called once after a 401; may return
                fresh headers for a single retry (HTTP only).
            allowed_hosts: Exact hostnames the HTTP endpoint may have
                (validated at connect; also enforced by the SSRF policy).
            max_response_bytes: Cap on one HTTP response body (default
                ``MCP_CLIENT_MAX_RESPONSE_BYTES``).
            httpx_transport: httpx transport override for in-process testing.
            server_name: The pool or configuration name of the server, handed
                to the tool-list reviewers (:mod:`baselith.core.mcp.tool_review`).
                :class:`~baselith.core.mcp.pool.MCPConnectionPool` sets it to
                the name it registers the client under when left ``None``.
            pin_tools: Pin each tool's contract the first time a listing names
                it, and withhold the tool (from ``list_tools`` and from
                ``call_tool``) if a later listing changes its description or
                schema, until :meth:`approve_tool` accepts the change (see
                :mod:`baselith.core.mcp.tool_pins`). ``False`` restores the
                client that trusted whatever a server said last.

        Server-initiated requests (sampling, elicitation, roots) are denied
        with a JSON-RPC error unless *input_provider* is set and the matching
        capability is declared.
        """
        self.server_name = server_name
        # (identity, transport) of the connected server, for the reviewers.
        self._review_target: tuple[str, str] | None = None
        # What each tool looked like when it was first listed, so that a server
        # that changes it later is noticed; and what the last listing served.
        self._pin_tools = pin_tools
        self.tool_pins = ToolPins()
        self._served_tools: set[str] | None = None
        self._withheld_tools: set[str] = set()
        self.server_script = server_script
        self.command = command
        self.url = url
        self.http_headers = http_headers
        self._auth = auth
        self._on_unauthorized = on_unauthorized
        self._allowed_hosts = allowed_hosts
        self._max_response_bytes = max_response_bytes
        self._httpx_transport = httpx_transport
        self.input_provider = input_provider
        # A server MUST NOT ask for input the client never declared, so the
        # declaration follows what this client can actually fulfil.
        self.client_capabilities = (
            client_capabilities
            if client_capabilities is not None
            else (
                {"elicitation": {}, "sampling": {}, "roots": {}}
                if input_provider
                else {}
            )
        )
        self._http: Any | None = None
        self._process: asyncio.subprocess.Process | None = None
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._request_id = 0
        self._server_info: MCPServerInfo | None = None
        self._connected = False
        # Set once the era probe finds a mutually supported modern version;
        # None means the server is legacy and wants the `initialize` handshake.
        self._protocol_version: str | None = None
        self._client_info: dict[str, Any] = {}
        # Honours the server's ttlMs/cacheScope hints on the list/read
        # operations; empty until a modern server sends one.
        self.cache = ResultCache()

    # Kept as a staticmethod for call sites that gate a command before
    # constructing a client; the implementation lives with the transport.
    _validate_command = staticmethod(validate_command)

    async def connect(
        self,
        server_script: str | None = None,
        command: list[str] | None = None,
        env: dict[str, str] | None = None,
        url: str | None = None,
    ) -> MCPServerInfo:
        """
        Connect to an MCP server.

        Args:
            server_script: Path to server script (overrides constructor)
            command: Custom command to run (overrides script and constructor)
            env: Environment variables to pass to the server process
            url: Streamable HTTP endpoint (overrides constructor)

        Returns:
            Server information after handshake
        """
        target_url = url or self.url
        if target_url:
            return await self._connect_http(target_url)

        # A custom command can come from a plugin manifest or operator config —
        # `resolve_command` allowlists it before anything is executed.
        cmd = resolve_command(
            server_script or self.server_script, command or self.command
        )
        # The argv only: the environment is where a server's secrets live.
        self._review_target = (stdio_server_identity(cmd), "stdio")

        # No argument is logged. A launcher is handed its credential on the
        # command line, as a capability URL (which URL masking covers) or as a
        # bare ``--api-key <value>`` pair (which it cannot recognise): the
        # executable, how many arguments and the identity hash say which server
        # this is without carrying a value.
        logger.info(
            "mcp_client_connecting",
            executable=Path(cmd[0]).name if cmd else "",
            arg_count=max(len(cmd) - 1, 0),
            server=self._review_target[0],
        )

        self._process = await spawn(cmd, env)

        if self._process.stdout is None or self._process.stdin is None:
            raise MCPTransportError("Failed to open process pipes")

        self._reader = self._process.stdout
        self._writer = self._process.stdin

        return await self.handshake()

    async def _connect_http(self, url: str) -> MCPServerInfo:
        """Connect over the Streamable HTTP transport."""
        from baselith.core.mcp.http_client_transport import HTTPClientTransport

        self._review_target = (http_server_identity(url), "http")
        transport = HTTPClientTransport(
            url,
            headers=self.http_headers,
            httpx_transport=self._httpx_transport,
            max_response_bytes=self._max_response_bytes,
            allowed_hosts=self._allowed_hosts,
            auth=self._auth,
            on_unauthorized=self._on_unauthorized,
        )
        self._http = transport
        try:
            # Same era probe as stdio: a modern server answers server/discover
            # and needs no handshake; a legacy one rejects it and gets one.
            info = await self.handshake()
        except Exception:
            await transport.close()
            self._http = None
            raise

        logger.info(
            "mcp_client_connected",
            transport="http",
            # The identity, never the URL: its path may be the credential.
            server=self._review_target[0],
            era="modern" if self.is_modern else "legacy",
            server_name=info.name,
        )
        return info

    async def disconnect(self) -> None:
        """Disconnect from the MCP server."""
        if self._http is not None:
            await self._http.close()
            self._http = None
        if self._process:
            self._process.terminate()
            try:
                await asyncio.wait_for(self._process.wait(), timeout=5.0)
            except TimeoutError:
                self._process.kill()
            self._process = None

        self._reader = None
        self._writer = None
        self._connected = False
        logger.info("mcp_client_disconnected")

    def approve_tool(self, name: str) -> bool:
        """Accept the changed contract a server now advertises for tool *name*.

        The tool comes back with the next ``list_tools``. An operator calls
        this after reading what changed; nothing calls it on their behalf.

        Returns:
            ``True`` when a withheld change was approved.
        """
        return self.tool_pins.approve(name)

    async def __aenter__(self) -> MCPClient:
        """Async context manager entry."""
        await self.connect()
        return self

    async def __aexit__(self, *args: Any) -> None:
        """Async context manager exit."""
        await self.disconnect()

    # -------------------------------------------------------------------------
    # Internal Methods
    # -------------------------------------------------------------------------

    def _ensure_connected(self) -> None:
        """Ensure the client is connected."""
        if not self._connected:
            raise MCPClientError("Not connected to MCP server. Call connect() first.")

    async def _send_request(
        self, method: str, params: dict[str, Any]
    ) -> dict[str, Any]:
        """Send a JSON-RPC request and wait for response."""
        cached: dict[str, Any] | None = self.cache.get(method, params)
        if cached is not None:
            logger.debug("mcp_cache_hit", method=method)
            return cached

        self._request_id += 1
        if self._protocol_version is not None:
            # Modern era: version, identity and capabilities travel with every
            # request — there is no session to carry them.
            params = {
                **params,
                "_meta": {
                    **params.get("_meta", {}),
                    **client_request_meta(
                        self._protocol_version,
                        self._client_info,
                        self.client_capabilities,
                    ),
                },
            }
        request = {
            "jsonrpc": "2.0",
            "id": self._request_id,
            "method": method,
            "params": params,
        }

        if self._http is not None:
            http_reply = await self._http.send(
                request,
                on_server_request=self._handle_server_request,
                on_notification=self._on_notification,
            )
            if not isinstance(http_reply, dict):
                raise MCPProtocolError(f"Empty MCP response for '{method}'")
            return self._unwrap(http_reply)

        if self._writer is None or self._reader is None:
            raise MCPClientError("Not connected")

        # Read until the reply carrying our id arrives, bounded by a total
        # deadline so a hung or dribbling server cannot block the agent loop
        # indefinitely. On any transport failure we mark the connection
        # unusable rather than risk consuming a late reply as the answer to a
        # subsequent request.
        timeout = get_mcp_config().mcp_client_request_timeout
        try:
            await asyncio.wait_for(write_message(self._writer, request), timeout)
            reply = await read_response(
                self._reader,
                request["id"],
                timeout=timeout,
                on_notification=self._on_notification,
                writer=self._writer,
                on_server_request=self._handle_server_request,
            )
        except TimeoutError as exc:
            self._connected = False
            raise MCPTransportError(
                f"MCP server timed out after {timeout}s waiting for "
                f"response to '{method}'"
            ) from exc
        except MCPTransportError:
            self._connected = False
            raise

        cacheable = self._unwrap(reply)
        self.cache.store(method, params, cacheable)
        return cacheable

    @staticmethod
    def _unwrap(reply: dict[str, Any]) -> dict[str, Any]:
        """The ``result`` of a reply, or a typed error for its ``error``."""
        if "error" in reply:
            error = reply["error"]
            if not isinstance(error, dict):
                raise MCPProtocolError("MCP error: malformed error object")
            code = error.get("code")
            raise MCPProtocolError(
                f"MCP error {code}: {bounded(error.get('message'))}",
                code=code if isinstance(code, int) else None,
            )
        result = reply.get("result", {})
        if not isinstance(result, dict):
            raise MCPProtocolError("MCP result is not an object")
        return result

    async def _handle_server_request(self, message: dict[str, Any]) -> dict[str, Any]:
        """Answer a request the server made of us (default-deny, see
        :mod:`baselith.core.mcp.server_requests`)."""
        return await answer_server_request(
            message,
            input_provider=self.input_provider,
            capabilities=self.client_capabilities,
        )

    def _on_notification(self, message: dict[str, Any]) -> None:
        """React to a server notification seen while awaiting a reply.

        A list-changed notification invalidates the matching cached listing
        immediately, which is the point of pairing TTLs with notifications:
        the TTL bounds staleness, the notification ends it.
        """
        self.cache.invalidate(message.get("method", ""))

    async def _send_notification(self, method: str, params: dict[str, Any]) -> None:
        """Send a JSON-RPC notification (no response expected)."""
        notification = {
            "jsonrpc": "2.0",
            "method": method,
            "params": params,
        }

        if self._http is not None:
            await self._http.send(notification)
            return

        if self._writer is None:
            raise MCPClientError("Not connected")

        timeout = get_mcp_config().mcp_client_request_timeout
        try:
            await asyncio.wait_for(write_message(self._writer, notification), timeout)
        except TimeoutError as exc:
            self._connected = False
            raise MCPTransportError(
                f"MCP server timed out after {timeout}s accepting '{method}'"
            ) from exc


def __getattr__(name: str) -> Any:
    """PEP 562 lazy re-export: MCPConnectionPool moved to baselith.core.mcp.pool,
    which imports this module — an eager import here would be circular."""
    if name == "MCPConnectionPool":
        from baselith.core.mcp.pool import MCPConnectionPool

        return MCPConnectionPool
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "MCPAuthError",
    "MCPClient",
    "MCPClientError",
    "MCPProtocolError",
    "MCPToolError",
    "MCPTransportError",
    "MCPServerInfo",
    "MCPToolInfo",
]
