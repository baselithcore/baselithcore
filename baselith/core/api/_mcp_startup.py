"""Mount the external MCP servers named in ``MCP_SERVERS`` at app startup.

Extracted from :mod:`baselith.core.api.lifespan` for the module size cap. The
lifespan imports this module only when ``MCP_SERVERS`` is non-empty, so a
deployment that names no server loads nothing of it (the startup module count
is budgeted) and pays nothing.

What startup does, when servers are configured:

* builds one :class:`~baselith.core.mcp.pool.MCPConnectionPool`, keeps it on
  ``app.state.mcp_pool`` and publishes it through
  :func:`baselith.core.mcp.declarative.set_mounted_pool`, which is how the
  reasoning handler's ReAct fallback finds the tools;
* mounts the servers with
  :func:`~baselith.core.mcp.declarative.mount_configured_servers` - the command
  allowlist and the per-server fail-soft behaviour are that function's, not
  re-implemented here;
* waits up to :data:`BOOT_WAIT_SECONDS` for it, so the usual quick servers are
  mounted before the first request, and lets a slow one finish in the
  background rather than hold the boot (readiness never waits on a third
  party). The outcome is on ``app.state.mcp_mounted`` once the mount ends.

Shutdown (:func:`stop_mcp_servers`) cancels a mount still running, withdraws
the pool and closes every connection.
"""

from __future__ import annotations

import asyncio
from typing import Any

from baselith.core.observability.logging import get_logger

logger = get_logger(__name__)

#: How long startup waits for the mount before letting it finish in the background.
BOOT_WAIT_SECONDS = 10.0


async def _mount(app: Any, pool: Any, config: Any) -> None:
    """Mount every configured server; record what mounted on ``app.state``."""
    from baselith.core.mcp.declarative import mount_configured_servers

    try:
        app.state.mcp_mounted = await mount_configured_servers(pool, config)
    except Exception as exc:  # per-server failures are already handled inside
        logger.warning("mcp_servers_mount_failed: %s", exc)
        app.state.mcp_mounted = {}
        return
    logger.info(
        "mcp_servers_mounted",
        configured=len(config.mcp_servers),
        mounted=len(app.state.mcp_mounted),
    )


async def start_mcp_servers(app: Any) -> None:
    """Mount ``MCP_SERVERS`` into a pool kept on ``app.state``; never aborts a boot.

    A no-op when the setting is empty. Sets ``app.state.mcp_pool``,
    ``app.state.mcp_mounted`` (server name -> tool names, filled when the mount
    ends) and ``app.state.mcp_mount_task``.
    """
    try:
        from baselith.core.config import get_mcp_config

        config = get_mcp_config()
        if not config.mcp_servers:
            return
        from baselith.core.mcp.declarative import set_mounted_pool
        from baselith.core.mcp.pool import MCPConnectionPool

        pool = MCPConnectionPool()
        app.state.mcp_pool = pool
        app.state.mcp_mounted = {}
        set_mounted_pool(pool)
        task = asyncio.create_task(_mount(app, pool, config), name="mcp-servers-mount")
        app.state.mcp_mount_task = task
        done, _ = await asyncio.wait({task}, timeout=BOOT_WAIT_SECONDS)
        if not done:
            logger.warning(
                "mcp_servers_mounting_in_background: still connecting after %.0fs; "
                "the boot does not wait for it",
                BOOT_WAIT_SECONDS,
            )
    except Exception as exc:
        logger.warning("mcp_servers_start_failed: %s", exc)


def _withdraw(pool: object) -> None:
    """Empty the published slot, unless something else has taken it since."""
    from baselith.core.mcp.declarative import get_mounted_pool, set_mounted_pool

    if get_mounted_pool() is pool:
        set_mounted_pool(None)


async def stop_mcp_servers(app: Any) -> None:
    """Cancel a mount still running, withdraw the pool and close every server."""
    task = getattr(app.state, "mcp_mount_task", None)
    if task is not None and not task.done():
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    app.state.mcp_mount_task = None

    pool = getattr(app.state, "mcp_pool", None)
    if pool is None:
        return
    try:
        _withdraw(pool)
        await pool.close_all()
    except Exception as exc:
        logger.warning("mcp_servers_stop_failed: %s", exc)
    finally:
        app.state.mcp_pool = None


__all__ = ["BOOT_WAIT_SECONDS", "start_mcp_servers", "stop_mcp_servers"]
