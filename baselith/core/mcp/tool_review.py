"""Reviewers that see, and may filter, an MCP server's tool list.

A tool's description is text the server wrote, and a model reads it as an
instruction. A tool that a policy has quarantined (a changed contract, an
unknown server, a description that looks like an injection) must therefore be
withheld *before* anything registers it with a model, not refused later at
call time. This module is that seam: a process-wide registry of reviewers that
:meth:`~baselith.core.mcp.client_operations.OperationsMixin.list_tools` runs
on every listing, right after the wire entries are parsed and before the HTTP
transport mirrors their schemas.

Semantics:

* Reviewers run in registration order; each sees the list the previous ones
  left. ``None``, or a :class:`ToolListReview` with ``allowed=None``, keeps
  everything; otherwise the list is filtered to ``allowed`` (server order
  kept). The result is the intersection of every reviewer's allowed set.
* A reviewer that raises, returns something other than a review, or exceeds
  ``MCP_TOOL_REVIEW_TIMEOUT_SECONDS`` is handled by its own ``fail_closed``:
  ``True`` withholds the whole listing of that server, ``False`` ignores
  that reviewer's verdict.
* With no reviewer registered nothing is built and the listing is returned
  as it is.
* A tool whose contract changed since it was pinned
  (:mod:`baselith.core.mcp.tool_pins`) is shown to the reviewers and stays
  withheld whatever they allow. Only a verdict that names it in ``approved``
  (a person accepted this very contract) moves the pin and lets it through.
* With at least one reviewer registered, a name that appears more than once
  in one listing withholds **every** copy of it before any reviewer runs. MCP
  tool names are unique per server, and a reviewer allows by name: a server
  listing an approved ``read_file`` next to a malicious ``read_file`` would
  otherwise get both through. Names compare exactly, so ``read_file`` and
  ``Read_File`` are two tools (MCP names are case-sensitive).

The server is named by a :class:`MCPServerRef` whose ``identity`` never
carries a credential: an HTTP server is its URL without userinfo, query or
fragment, each path segment that is not a plain word or a short version
replaced by a digest (:mod:`baselith.core.mcp.server_identity`); a stdio
server is a digest of its argv (never its environment).
"""

from __future__ import annotations

import asyncio
import hashlib
import threading
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Final

from baselith.core.config import get_mcp_config
from baselith.core.mcp.client_types import MCPToolInfo
from baselith.core.observability.logging import get_logger

logger = get_logger(__name__)

__all__ = [
    "DEFAULT_TOOL_REVIEW_TIMEOUT_SECONDS",
    "MCPServerRef",
    "ToolListReview",
    "ToolListReviewer",
    "has_tool_list_reviewers",
    "http_server_identity",
    "register_tool_list_reviewer",
    "reset_tool_list_reviewers",
    "review_tool_list",
    "server_ref_of",
    "stdio_server_identity",
]

#: Default of ``MCP_TOOL_REVIEW_TIMEOUT_SECONDS``.
DEFAULT_TOOL_REVIEW_TIMEOUT_SECONDS: Final = 2.0
#: Withheld tool names written to one debug record (the count is always full).
_MAX_LOGGED_NAMES: Final = 20


@dataclass(frozen=True)
class MCPServerRef:
    """Which server a tool list came from.

    Attributes:
        identity: Stable id of the server: ``url:<scheme>://<host>[:port]<path>``
            for HTTP (no userinfo, query or fragment; a path segment that is
            not a plain word or short version written ``<h:`` + 16 hex digits
            + ``>``), ``stdio:<sha256 hex>``
            of the NUL-joined argv for stdio. Never a credential.
        transport: ``"http"`` or ``"stdio"``.
        name: The pool or configuration name, when the client was built by
            them (``MCPClient.server_name``).
    """

    identity: str
    transport: str
    name: str | None = None


@dataclass(frozen=True)
class ToolListReview:
    """A reviewer's verdict on one listing.

    Attributes:
        allowed: The tool names that may go on; ``None`` allows every tool.
        reasons: Short reason per excluded tool, for the reviewer's own
            records and the debug log (names only are logged).
        approved: The tool names whose contract, exactly as this listing
            carries it, a person approved. It lifts the pin of a tool whose
            contract changed, provided every reviewer also allows the tool.
            Allowing a tool, or having no opinion on it, never does.
    """

    allowed: frozenset[str] | None = None
    reasons: Mapping[str, str] = field(default_factory=dict)
    approved: frozenset[str] = frozenset()


ToolListReviewer = Callable[
    [MCPServerRef, Sequence[MCPToolInfo]], Awaitable[ToolListReview | None]
]


@dataclass(frozen=True, eq=False)
class _Registration:
    reviewer: ToolListReviewer
    owner: str
    fail_closed: bool


_lock = threading.Lock()
_registrations: list[_Registration] = []


def register_tool_list_reviewer(
    reviewer: ToolListReviewer, *, owner: str, fail_closed: bool = True
) -> Callable[[], None]:
    """Add a reviewer for every MCP tool listing in this process.

    Args:
        reviewer: Async callable ``(server, tools) -> ToolListReview | None``.
            It sees a read-only sequence and must not mutate the descriptors.
        owner: Who registered it (a plugin name, a component); logged with
            every failure and withheld tool.
        fail_closed: When the reviewer fails or times out, ``True`` withholds
            the whole listing of that server, ``False`` ignores its verdict.

    Returns:
        A callable that removes exactly this registration; calling it again
        does nothing.

    Raises:
        ValueError: ``owner`` is blank.
    """
    if not isinstance(owner, str) or not owner.strip():
        raise ValueError("a tool-list reviewer needs a non-empty owner")
    registration = _Registration(reviewer, owner.strip(), bool(fail_closed))
    with _lock:
        _registrations.append(registration)

    def unregister() -> None:
        with _lock:
            for index, current in enumerate(_registrations):
                if current is registration:
                    del _registrations[index]
                    return

    return unregister


def has_tool_list_reviewers() -> bool:
    """Whether any reviewer is registered (the client skips all work if not)."""
    return bool(_registrations)


def reset_tool_list_reviewers() -> None:
    """Remove every reviewer (tests)."""
    with _lock:
        _registrations.clear()


def _timeout() -> float:
    value = getattr(
        get_mcp_config(),
        "mcp_tool_review_timeout_seconds",
        DEFAULT_TOOL_REVIEW_TIMEOUT_SECONDS,
    )
    return float(value)


async def _verdict(
    registration: _Registration,
    server: MCPServerRef,
    tools: Sequence[MCPToolInfo],
    timeout: float,
) -> ToolListReview | None:
    """The reviewer's verdict; raises on a failure, a timeout or a bad type."""
    result = await asyncio.wait_for(registration.reviewer(server, tools), timeout)
    if result is not None and not isinstance(result, ToolListReview):
        raise TypeError(f"reviewer returned {type(result).__name__}")
    return result


def _without_ambiguous_names(
    server: MCPServerRef, tools: list[MCPToolInfo]
) -> list[MCPToolInfo]:
    """``tools`` without any name listed more than once (every copy dropped)."""
    counts = Counter(tool.name for tool in tools)
    duplicated = {name for name, count in counts.items() if count > 1}
    if not duplicated:
        return tools
    logger.warning(
        "mcp_tool_list_duplicate_names_withheld",
        server=server.identity,
        server_name=server.name,
        withheld=sum(counts[name] for name in duplicated),
        tools=sorted(duplicated)[:_MAX_LOGGED_NAMES],
    )
    return [tool for tool in tools if tool.name not in duplicated]


async def review_tool_list(
    server: MCPServerRef, tools: list[MCPToolInfo]
) -> list[MCPToolInfo]:
    """Run every registered reviewer over ``tools``.

    Args:
        server: The server the listing came from.
        tools: The parsed listing, in server order.

    Returns:
        ``tools`` itself when no reviewer is registered; otherwise the tools
        every reviewer allowed, in server order, or ``[]`` when a fail-closed
        reviewer failed. Every copy of a name listed more than once is
        withheld before the first reviewer sees the listing.
    """
    return (await review_listing(server, tools))[0]


async def review_listing(
    server: MCPServerRef, tools: list[MCPToolInfo]
) -> tuple[list[MCPToolInfo], frozenset[str]]:
    """:func:`review_tool_list`, with the names a reviewer reports as approved.

    Returns:
        ``(tools, approved)``: ``approved`` holds only names still in ``tools``.
    """
    with _lock:
        registrations = list(_registrations)
    if not registrations:
        return tools, frozenset()
    timeout = _timeout()
    current = _without_ambiguous_names(server, list(tools))
    approved: set[str] = set()
    for registration in registrations:
        try:
            verdict = await _verdict(registration, server, tuple(current), timeout)
        except Exception as exc:  # includes TimeoutError
            logger.warning(
                "mcp_tool_review_failed",
                owner=registration.owner,
                server=server.identity,
                server_name=server.name,
                error=type(exc).__name__,
                fail_closed=registration.fail_closed,
            )
            if registration.fail_closed:
                return [], frozenset()
            continue
        if verdict is None:
            continue
        approved.update(verdict.approved)
        if verdict.allowed is None:
            continue
        allowed = verdict.allowed
        kept = [tool for tool in current if tool.name in allowed]
        if len(kept) != len(current):
            logger.debug(
                "mcp_tool_review_withheld",
                owner=registration.owner,
                server=server.identity,
                server_name=server.name,
                withheld=len(current) - len(kept),
                tools=sorted(t.name for t in current if t.name not in allowed)[
                    :_MAX_LOGGED_NAMES
                ],
            )
        current = kept
    return current, frozenset(approved & {tool.name for tool in current})


def server_ref_of(client: object) -> MCPServerRef:
    """The server a client is connected to, as the reviewers see it.

    ``MCPClient.connect`` records the identity (``_review_target``); a client
    that lists without having connected through it (a test double, a
    subclass) is named ``unknown`` rather than guessed.

    Args:
        client: An ``MCPClient`` or anything with the same attributes.

    Returns:
        The server reference, with the client's ``server_name`` when set.
    """
    target = getattr(client, "_review_target", None)
    if target is None:
        http = getattr(client, "_http", None) is not None
        target = ("unknown", "http" if http else "stdio")
    identity, transport = target
    name = getattr(client, "server_name", None)
    return MCPServerRef(
        identity=str(identity),
        transport=str(transport),
        name=name if isinstance(name, str) and name else None,
    )


def http_server_identity(url: str) -> str:
    """``url:<scheme>://<host>[:port]<path>``: no userinfo, query or fragment.

    Only path segments that are plainly not secrets survive: a plain word
    (``mcp``, ``sse``, ``api``) or a short version/number (``v1``, ``2``).
    Every other segment (a capability URL's token, a UUID, hex, anything
    mixing letters and digits; see :mod:`baselith.core.mcp.server_identity`)
    is written ``<h:`` + the first 16 hex digits of its SHA-256 + ``>``. The
    host and port are kept as they are. A URL that cannot be parsed is
    named by a SHA-256 digest of itself, so it stays stable without ever
    echoing what it carries.
    """
    from urllib.parse import urlsplit

    from baselith.core.mcp.server_identity import mask_secret_path
    from baselith.core.observability.redaction import redact_url_credentials

    try:
        parts = urlsplit(redact_url_credentials(url))
        host = (parts.hostname or "").lower()
        if parts.port:
            host = f"{host}:{parts.port}"
    except ValueError:
        digest = hashlib.sha256(url.encode("utf-8", "replace")).hexdigest()
        return f"url:sha256:{digest}"
    return f"url:{parts.scheme.lower()}://{host}{mask_secret_path(parts.path)}"


def stdio_server_identity(argv: Sequence[str]) -> str:
    """``stdio:<sha256 hex>`` of the command and its arguments, NUL-joined.

    The environment is deliberately not part of it: it is where a stdio
    server's credentials live.
    """
    joined = "\0".join(str(part) for part in argv)
    return f"stdio:{hashlib.sha256(joined.encode('utf-8', 'replace')).hexdigest()}"
