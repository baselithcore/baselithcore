"""Connection pool for multiple MCP servers.

Split out of ``client.py`` to respect the module size cap;
``MCPConnectionPool`` is re-exported from :mod:`baselith.core.mcp.client` for
backward compatibility.
"""

from __future__ import annotations

import asyncio
from typing import Any

from baselith.core.mcp.client import MCPClient, MCPServerInfo, MCPToolInfo
from baselith.core.mcp.tool_pins import ToolPins
from baselith.core.mcp.tool_review import server_ref_of
from baselith.core.observability.logging import get_logger

logger = get_logger(__name__)


class MCPConnectionPool:
    """
    Pool of MCP client connections for managing multiple servers.

    Example:
        pool = MCPConnectionPool()
        await pool.add_server("weather", "./weather_server.py")
        await pool.add_server("database", "./db_server.py")

        result = await pool.call_tool("weather", "get_forecast", {...})
    """

    def __init__(self) -> None:
        """Initialize connection pool."""
        self._clients: dict[str, MCPClient] = {}
        # What each server named here advertised when it was first listed; it
        # outlives the client, so that a server removed and mounted again under
        # its name is compared with what was approved.
        self._pins: dict[str, ToolPins] = {}
        self._lock = asyncio.Lock()
        self._connecting: set[str] = set()

    async def add_server(self, name: str, server_script: str) -> MCPServerInfo:
        """Add and connect to a server (the connect runs outside the pool lock)."""
        return await self.add_client(name, MCPClient(server_script, server_name=name))

    async def add_client(
        self, name: str, client: MCPClient, env: dict[str, str] | None = None
    ) -> MCPServerInfo:
        """Connect a pre-built client and register it under ``name``.

        Companion to :meth:`add_server` for clients that need a custom
        command, environment, or HTTP endpoint (the declarative registry in
        :mod:`baselith.core.mcp.declarative` builds those). The pool owns the
        connection afterwards; on connect failure nothing is registered.

        Args:
            name: Pool-unique server name.
            client: Unconnected :class:`MCPClient` (transport already chosen
                via its constructor arguments).
            env: Extra environment variables for a stdio server process.

        A client built without a ``server_name`` takes ``name``, so the MCP
        tool-list reviewers see the server under its pool name.

        Returns:
            Server information after the handshake.

        Raises:
            ValueError: A server named ``name`` already exists.
        """
        async with self._lock:
            if name in self._clients or name in self._connecting:
                raise ValueError(f"Server '{name}' already exists")
            self._connecting.add(name)
        try:
            if getattr(client, "server_name", None) is None:
                # The tool-list reviewers see the server under this name.
                client.server_name = name
            # Outside the lock: one slow handshake must not queue the others.
            info = await client.connect(env=env)
            async with self._lock:
                self._adopt_pins(name, client)
                self._clients[name] = client
            return info
        finally:
            self._connecting.discard(name)

    def _adopt_pins(self, name: str, client: MCPClient) -> None:
        """Give a re-mounted server the pins of the one it replaces.

        Only when it is the same server (same identity): an operator who points
        the name at another server has changed what is mounted, not had it
        changed under them, and the new server pins afresh.
        """
        identity = server_ref_of(client).identity
        client.tool_pins.identity = identity
        earlier = self._pins.get(name)
        if earlier is not None and earlier.identity == identity:
            client.tool_pins = earlier
        else:
            self._pins[name] = client.tool_pins

    def approve_tool(self, server_name: str, tool_name: str) -> bool:
        """Accept the changed contract server *server_name* advertises for a tool.

        Returns:
            ``True`` when a withheld change was approved.

        Raises:
            KeyError: No server of that name is mounted.
        """
        return self.get_client(server_name).approve_tool(tool_name)

    async def remove_server(self, name: str) -> None:
        """Disconnect and remove a server."""
        async with self._lock:
            if name not in self._clients:
                return

            await self._clients[name].disconnect()
            del self._clients[name]

    def get_client(self, name: str) -> MCPClient:
        """Get a client by server name."""
        if name not in self._clients:
            raise KeyError(f"Server '{name}' not found")
        return self._clients[name]

    async def call_tool(
        self, server_name: str, tool_name: str, arguments: dict[str, Any] | None = None
    ) -> Any:
        """Call a tool on a specific server."""
        client = self.get_client(server_name)
        return await client.call_tool(tool_name, arguments)

    async def list_all_tools(self) -> dict[str, list[MCPToolInfo]]:
        """List tools from all connected servers concurrently.

        Servers are queried in parallel. A failure on one server is logged and
        yields an empty tool list for that server rather than aborting the
        whole call.
        """
        if not self._clients:
            return {}
        names = list(self._clients.keys())
        outcomes = await asyncio.gather(
            *(self._clients[name].list_tools() for name in names),
            return_exceptions=True,
        )
        result: dict[str, list[MCPToolInfo]] = {}
        for name, outcome in zip(names, outcomes, strict=True):
            if isinstance(outcome, BaseException):
                logger.warning(
                    "mcp_list_tools_failed", server_name=name, error=str(outcome)
                )
                result[name] = []
            else:
                result[name] = outcome
        return result

    async def close_all(self) -> None:
        """Close all connections.

        One server that fails to disconnect is logged and does not stop the
        others from closing (each owns a subprocess or a session), and every
        client is dropped from the pool either way.
        """
        clients = list(self._clients.items())
        self._clients.clear()
        for name, client in clients:
            try:
                await client.disconnect()
            except Exception as exc:
                logger.warning(
                    "mcp_disconnect_failed", server_name=name, error=str(exc)
                )

    async def __aenter__(self) -> MCPConnectionPool:
        """Async context manager entry."""
        return self

    async def __aexit__(self, *args: Any) -> None:
        """Async context manager exit."""
        await self.close_all()


__all__ = ["MCPConnectionPool"]
