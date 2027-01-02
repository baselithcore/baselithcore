"""
Declarative external MCP server registry.

Operators name external MCP servers in configuration
(``MCPConfig.mcp_servers``, env-configurable as a JSON object via
``MCP_SERVERS``) and :func:`mount_configured_servers` connects each one
through the existing :class:`baselith.core.mcp.pool.MCPConnectionPool` / client
machinery — this module is wiring only, transports stay inside the client.

Safety posture:

- Stdio commands are gated by the ``mcp_allowed_commands`` executable
  allowlist; a non-allowlisted command is refused with a log (fail-closed).
- One failing server never aborts the mount of the others (fail-soft, the
  same discipline as :meth:`MCPConnectionPool.list_all_tools`).
- Every tool exposed via :func:`make_mcp_tool_fns` carries the server's
  configured ``autonomy_category``, so the approval gate treats external
  tools with the caution the operator declared.

The application mounts the configured servers itself at startup
(:mod:`baselith.core.api._mcp_startup`) and publishes the pool through
:func:`set_mounted_pool`; :func:`mounted_tool_fns` turns what is mounted into
ReAct tools, which is what the reasoning handler falls back to when a request
asks for ``strategy="react"`` and supplies no tools.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import unicodedata
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any

from baselith.core.config import get_mcp_config
from baselith.core.config.mcp import MCPConfig, MCPServerSpec
from baselith.core.mcp.client import MCPClient
from baselith.core.mcp.client_types import MCPToolInfo
from baselith.core.mcp.pool import MCPConnectionPool
from baselith.core.mcp.schema_clean import clean_input_schema, clean_prose
from baselith.core.mcp.stdio_client_transport import validate_command
from baselith.core.observability.logging import get_logger
from baselith.core.orchestration._categories import UNDECLARED_DESTRUCTIVE

if TYPE_CHECKING:
    from baselith.core.reasoning.react_types import ToolDefinition

logger = get_logger(__name__)

#: The pool the application mounted ``MCP_SERVERS`` into (``None``: nothing is).
_mounted_pool: MCPConnectionPool | None = None


def set_mounted_pool(pool: MCPConnectionPool | None) -> None:
    """Publish (or, with ``None``, withdraw) the pool holding the mounted servers.

    The application's startup calls this once ``MCP_SERVERS`` is non-empty and
    its shutdown withdraws it; library users that build their own pool never
    need it.
    """
    global _mounted_pool
    _mounted_pool = pool


def get_mounted_pool() -> MCPConnectionPool | None:
    """The pool :func:`set_mounted_pool` published, or ``None`` when none is."""
    return _mounted_pool


def _build_client(spec: MCPServerSpec, config: MCPConfig) -> MCPClient:
    """Construct an unconnected client for *spec*, enforcing the allowlist.

    Raises:
        ValueError: The stdio command's executable is not allowlisted.
    """
    if spec.url:
        return MCPClient(url=spec.url)
    cmd = [spec.command or "", *spec.args]
    validate_command(cmd, allowed=config.allowed_command_basenames)
    return MCPClient(command=cmd)


async def mount_configured_servers(
    pool: MCPConnectionPool, config: MCPConfig | None = None
) -> dict[str, list[str]]:
    """Connect every configured external MCP server and list its tools.

    Args:
        pool: Connection pool that will own the mounted clients.
        config: MCP configuration; the global singleton when omitted.

    Returns:
        Mapping of successfully mounted server name to the names of the
        tools it advertises. A server refused by the command allowlist or
        failing to connect is logged and omitted (fail-closed / fail-soft
        respectively) — its absence from the map is the signal.
    """
    cfg = config if config is not None else get_mcp_config()

    async def _mount_one(name: str, spec: MCPServerSpec) -> list[str] | None:
        try:
            client = _build_client(spec, cfg)
        except ValueError as exc:
            logger.warning(
                "mcp_declarative_server_refused", server_name=name, error=str(exc)
            )
            return None
        try:
            await pool.add_client(name, client, env=spec.env or None)
            tools = await pool.get_client(name).list_tools()
        except Exception as exc:
            logger.warning(
                "mcp_declarative_mount_failed", server_name=name, error=str(exc)
            )
            return None
        names = [tool.name for tool in tools]
        logger.info(
            "mcp_declarative_server_mounted",
            server_name=name,
            tool_count=len(names),
            autonomy_category=spec.autonomy_category,
        )
        return names

    # Concurrently: a slow or unreachable server costs its own handshake, not
    # the sum of every server listed before it. The map keeps the configured
    # order whatever order the handshakes finish in.
    outcomes = await asyncio.gather(
        *(_mount_one(name, spec) for name, spec in cfg.mcp_servers.items())
    )
    mounted = {
        name: tools
        for name, tools in zip(cfg.mcp_servers, outcomes, strict=True)
        if tools is not None
    }
    return mounted


#: What an undeclared server's tools are treated as: the most restrictive
#: category, matching ``ToolDefinition``'s own default, so an unknown server is
#: gated rather than waved through. (It used to be ``read_only``.)
UNKNOWN_SERVER_CATEGORY = UNDECLARED_DESTRUCTIVE

#: A tool name as the MCP spec writes them (1-128 of ``A-Za-z0-9_.-``), tightened
#: to 64 so ``<server>.<tool>`` stays within common model-API name limits.
_TOOL_NAME = re.compile(r"[A-Za-z0-9_.\-]{1,64}")
_SERVER_NAME = re.compile(r"[A-Za-z0-9_\-]{1,64}")


def _valid_name(pattern: re.Pattern[str], name: object) -> bool:
    """Whole-string match on plain ASCII that NFKC leaves unchanged.

    ``fullmatch``, never ``^...$`` + ``match``: ``$`` also matches before a
    trailing newline, so ``"tool\n"`` would pass and then differ from ``"tool"``
    in every downstream comparison.
    """
    return (
        isinstance(name, str)
        and name.isascii()
        and unicodedata.normalize("NFKC", name) == name
        and pattern.fullmatch(name) is not None
    )


#: Longest tool name the model providers accept (Anthropic and OpenAI: 64).
_WIRE_NAME_MAX = 64
_WIRE_UNSAFE = re.compile(r"[^A-Za-z0-9_]")


def wire_tool_name(server_name: str, tool_name: str) -> str:
    """``<server>__<tool>`` as a name the ReAct loop and every provider can carry.

    The ``<server>.<tool>`` form of :func:`make_mcp_tool_fns` is what a person
    reads, but the ReAct loop cannot use it: the text-mode action grammar reads
    a name as ``\\w+`` and the native tool APIs of the main providers accept
    only ``[A-Za-z0-9_-]`` up to 64 characters. Every other character becomes
    ``_``, and a name over 64 characters is cut and ends in a digest of the
    server/tool pair, so it stays unique and identical across restarts (a
    resumed run finds the same name).
    """
    name = _WIRE_UNSAFE.sub("_", f"{server_name}__{tool_name}")
    if len(name) <= _WIRE_NAME_MAX:
        return name
    digest = hashlib.sha256(f"{server_name}\0{tool_name}".encode()).hexdigest()[:8]
    return f"{name[: _WIRE_NAME_MAX - len(digest) - 1]}_{digest}"


def _wire_server_prefix(server_name: str) -> str:
    """The server's part of a wire name, or ``ValueError`` when it is ambiguous.

    ``<server>__<tool>`` names one tool only if the first ``__`` is the
    separator. A server called ``a__b`` (or ``a.-b``, which maps to it) makes
    ``a__b__c`` both its own tool ``c`` and server ``a``'s tool ``b__c``; one
    ending in ``_`` or ``-`` does the same with a tool whose name starts with
    ``_``. Whichever server is configured first would then answer for the
    other's tool, under its own autonomy category.
    """
    prefix = _WIRE_UNSAFE.sub("_", server_name)
    if "__" in prefix or prefix.endswith("_"):
        raise ValueError(
            f"ambiguous MCP server name {server_name!r}: as a tool-name prefix "
            "it must not contain two separators in a row or end in one"
        )
    return prefix


MAX_DESCRIPTION_CHARS = 2000


def _configured_category(server_name: str) -> str:
    """The server's configured autonomy category.

    An unknown server falls back to :data:`UNKNOWN_SERVER_CATEGORY` (the most
    restrictive) and logs a deprecation warning: the previous fallback,
    ``read_only``, silently trusted a server nobody had declared. Declare the
    server in ``MCP_SERVERS`` or pass ``autonomy_category=`` explicitly.
    """
    spec = get_mcp_config().mcp_servers.get(server_name)
    if spec is not None:
        return spec.autonomy_category
    logger.warning(
        "mcp_unknown_server_category_defaulted",
        server_name=server_name,
        category=UNKNOWN_SERVER_CATEGORY,
        deprecation=(
            "undeclared MCP servers used to default to read_only; declare the "
            "server or pass autonomy_category explicitly"
        ),
    )
    return UNKNOWN_SERVER_CATEGORY


def _clean_description(text: str, source: str) -> str:
    """A server-written description made safe to show a model.

    Control and format characters (bidi overrides, zero-width, NULs) are
    dropped, the text is scanned and sanitised as untrusted external content,
    and the result is capped at :data:`MAX_DESCRIPTION_CHARS`.
    """
    return clean_prose(text, source, MAX_DESCRIPTION_CHARS)


def _clean_schema(schema: dict[str, Any], source: str) -> dict[str, Any]:
    """A server-written ``inputSchema`` reduced to what a parameter schema needs.

    The schema is shown to the model as the tool's parameters, so every string in
    it is text the server chose for the model to read. It is walked against an
    allowlist (:mod:`baselith.core.mcp.schema_clean`): known keywords only,
    bounded printable names (``$filter`` and ``filter[status]`` included), prose
    cleaned like a description, and caps on depth, nodes, properties and total
    size (a schema over the byte budget is cut to fit, not emptied). Structure a
    validator needs (``type``, ``properties``, ``required``) is kept.
    """
    return clean_input_schema(schema, source)


def _as_tool_info(tool: MCPToolInfo | str) -> MCPToolInfo:
    if isinstance(tool, MCPToolInfo):
        return tool
    return MCPToolInfo(name=tool, description="", input_schema={})


def make_mcp_tool_fns(
    pool: MCPConnectionPool,
    server_name: str,
    tools: Iterable[MCPToolInfo | str],
    *,
    autonomy_category: str | None = None,
    wire_names: bool = False,
) -> list[ToolDefinition]:
    """Build per-tool ToolDefinitions proxying to a mounted MCP server.

    Each definition is named ``<server_name>.<tool_name>`` (collision-safe
    across servers; the server name and each tool name are validated, an
    invalid or duplicate tool name is skipped), calls through :meth:`MCPConnectionPool.call_tool`, and
    is tagged with the server's autonomy category so the approval gate
    applies the operator's declared caution.

    Args:
        pool: Pool holding the mounted server connection.
        server_name: Name the server was mounted under.
        tools: Tool descriptors (``MCPToolInfo``) or plain tool names — the
            latter compose directly with :func:`mount_configured_servers`
            output, at the cost of an empty description/schema.
        autonomy_category: Explicit category override; when omitted it is
            read from the global config's ``mcp_servers`` entry. A server not
            in the config defaults to the most restrictive category
            (``destructive``) with a deprecation warning - it used to be
            ``read_only``.
        wire_names: Name each definition with :func:`wire_tool_name`
            (``<server>__<tool>``) instead of ``<server>.<tool>``: the form the
            ReAct loop and the model providers can carry. A name that collides
            with an earlier one after that mapping is skipped. The call still
            goes to the server under the tool's own name.

    Tool descriptions are server-written and therefore untrusted: they are
    stripped of control/bidi characters, scanned and sanitised, and capped.

    Returns:
        ToolDefinitions ready for registration in a tool registry.

    Raises:
        ValueError: *server_name* is not 1-64 characters of ``A-Za-z0-9_-``,
            or, with *wire_names*, cannot prefix a tool name unambiguously
            (two separators in a row, or a trailing one).
    """
    # Lazy import: baselith.core.reasoning pulls the whole reasoning stack, which
    # this wiring module must not load at import time.
    from baselith.core.reasoning.react import ToolDefinition

    if not _valid_name(_SERVER_NAME, server_name):
        raise ValueError(
            f"invalid MCP server name {server_name!r}: use 1-64 of A-Z a-z 0-9 _ -"
        )
    if wire_names:
        _wire_server_prefix(server_name)
    category = (
        autonomy_category
        if autonomy_category is not None
        else _configured_category(server_name)
    )

    def _make_fn(tool_name: str) -> Any:
        async def call_mcp_tool(**arguments: Any) -> str:
            result = await pool.call_tool(server_name, tool_name, dict(arguments))
            if isinstance(result, str):
                return result
            return json.dumps(result, default=str, ensure_ascii=False)

        return call_mcp_tool

    definitions: list[ToolDefinition] = []
    seen: set[str] = set()
    taken: set[str] = set()
    for tool in tools:
        info = _as_tool_info(tool)
        full_name = (
            wire_tool_name(server_name, info.name)
            if wire_names and _valid_name(_TOOL_NAME, info.name)
            else f"{server_name}.{info.name}"
        )
        # Duplicates are judged case-insensitively too: ``Tool`` and ``tool`` are one tool.
        duplicate = info.name.lower() in seen or full_name in taken
        if not _valid_name(_TOOL_NAME, info.name) or duplicate:
            logger.warning(
                "mcp_declarative_tool_skipped",
                server_name=server_name,
                reason="duplicate" if duplicate else "invalid_name",
            )
            continue
        seen.add(info.name.lower())
        taken.add(full_name)
        description = _clean_description(
            info.description, f"mcp_tool_description:{server_name}.{info.name}"
        )
        definitions.append(
            ToolDefinition(
                name=full_name,
                fn=_make_fn(info.name),
                description=description
                or f"Tool '{info.name}' on external MCP server '{server_name}'.",
                parameters=_clean_schema(
                    info.input_schema,
                    f"mcp_tool_schema:{server_name}.{info.name}",
                )
                or None,
                category=category,
            )
        )
    return definitions


async def mounted_tool_fns(
    pool: MCPConnectionPool | None = None,
) -> list[ToolDefinition]:
    """ReAct tools for everything the mounted servers offer right now.

    The listing is fetched anew on every call, so a tool a server withdrew or
    changed since it was approved (the tool pins, the registered reviewers)
    is judged again before a model sees it; a server that does not answer
    contributes nothing, and one whose name cannot be used (see
    :func:`make_mcp_tool_fns`), or maps to the same prefix as an earlier
    server's, is skipped with a log. Each definition carries
    its server's declared ``autonomy_category`` and a
    :func:`wire_tool_name` name, so the approval gate and the ReAct loop treat
    it like any hand-built tool.

    Args:
        pool: The pool to read; the one :func:`set_mounted_pool` published
            when omitted.

    Returns:
        The definitions, or an empty list when no pool is mounted.
    """
    target = pool if pool is not None else _mounted_pool
    if target is None:
        return []
    listing = await target.list_all_tools()
    definitions: list[ToolDefinition] = []
    taken: set[str] = set()
    prefixes: dict[str, str] = {}
    # In the configured order, servers added by hand last. The pool holds its
    # clients in the order their handshakes finished, and the first server
    # keeps a shared name: a server must not take one by answering faster.
    rank = {name: at for at, name in enumerate(get_mcp_config().mcp_servers)}
    for server_name in sorted(listing, key=lambda n: rank.get(n, len(rank))):
        infos = listing[server_name]
        try:
            built = make_mcp_tool_fns(target, server_name, infos, wire_names=True)
            prefix = _wire_server_prefix(server_name)
            # ``my-db`` and ``my_db`` share one prefix: every tool of the second
            # would be named as the first one's, so it contributes nothing.
            if prefixes.setdefault(prefix, server_name) != server_name:
                raise ValueError(
                    f"MCP server name {server_name!r} maps to the same tool-name "
                    f"prefix as {prefixes[prefix]!r}"
                )
        except ValueError as exc:
            logger.warning(
                "mcp_mounted_server_skipped", server_name=server_name, error=str(exc)
            )
            continue
        for definition in built:
            if definition.name in taken:
                logger.warning(
                    "mcp_declarative_tool_skipped",
                    server_name=server_name,
                    reason="duplicate",
                )
                continue
            taken.add(definition.name)
            definitions.append(definition)
    return definitions


__all__ = [
    "get_mounted_pool",
    "make_mcp_tool_fns",
    "mount_configured_servers",
    "mounted_tool_fns",
    "set_mounted_pool",
    "wire_tool_name",
]
