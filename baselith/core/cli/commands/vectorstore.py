"""Vector store maintenance: the keyword index hybrid search needs."""

import argparse
import asyncio
import json
from typing import Any

from baselith.core.cli.ui import console, print_error, print_header, print_warning


async def _status(provider: Any, collection: str, enabled: bool) -> dict[str, Any]:
    if collection not in await provider.list_collections():
        raise LookupError(f"No collection named '{collection}'")
    ready = await provider.lexical_ready(collection)
    points, missing = await provider.lexical_coverage(collection)
    return {
        "collection": collection,
        "hybrid_search": enabled,
        "keyword_index": ready,
        "points": points,
        "indexed": points - missing,
    }


async def _enable(
    provider: Any, collection: str, enabled: bool, wait: bool
) -> dict[str, Any]:
    from baselith.core.services.vectorstore._lexical_store import LEXICAL_PROBE_TTL

    before = await _status(provider, collection, enabled)
    if not before["keyword_index"]:
        await provider.enable_lexical(collection)
        if wait and before["points"]:
            console.print(
                f"[dim]Waiting {LEXICAL_PROBE_TTL:.0f}s for running processes to "
                "notice the index (--no-wait skips this).[/dim]"
            )
            await asyncio.sleep(LEXICAL_PROBE_TTL)
    done, todo = 0, before["points"] - before["indexed"]
    async for count in provider.encode_missing(collection):
        done += count
        console.print(f"[dim]  {done}/{todo} chunks[/dim]")
    return await _status(provider, collection, enabled)


async def _run(command: str, kwargs: dict[str, Any]) -> dict[str, Any]:
    from baselith.core.config import get_vectorstore_config
    from baselith.core.services.vectorstore._provider_factory import build_provider

    config = get_vectorstore_config()
    collection = kwargs.get("collection") or config.collection_name
    provider: Any = build_provider(config)
    try:
        if command == "status":
            return await _status(provider, collection, config.hybrid_search)
        return await _enable(
            provider, collection, config.hybrid_search, not kwargs.get("no_wait")
        )
    finally:
        client = getattr(provider, "client", None)
        if client is not None:
            await client.close()
        else:
            from baselith.core.db.connection import close_async_pool

            await close_async_pool()


def run_vectorstore(
    command: str, kwargs: dict[str, Any], json_output: bool = False
) -> int:
    """Main entrypoint for vector store commands."""
    if command not in ("status", "enable-hybrid"):
        print_error("Unknown vectorstore command", command)
        return 1
    if json_output:
        console.quiet = True
    try:
        report = asyncio.run(_run(command, kwargs))
    except Exception as exc:
        if json_output:
            print(json.dumps({"status": "error", "message": str(exc)}))
        else:
            print_error("Vector store command failed", str(exc))
        return 1
    finally:
        console.quiet = False
    if json_output:
        print(json.dumps(report, indent=2))
        return 0
    print_header("🔎 Vector Store", f"Collection {report['collection']}")
    console.print(f"Keyword index: {'yes' if report['keyword_index'] else 'no'}")
    console.print(f"Chunks indexed: {report['indexed']}/{report['points']}")
    console.print(f"Hybrid search: {'on' if report['hybrid_search'] else 'off'}")
    if report["keyword_index"] and not report["hybrid_search"]:
        print_warning("Set VECTORSTORE_HYBRID_SEARCH=true to search with it.")
    elif report["hybrid_search"] and report["indexed"] < report["points"]:
        print_warning("Run 'baselith vectorstore enable-hybrid' to index every chunk.")
    return 0


def register_parser(
    subparsers: "argparse._SubParsersAction[argparse.ArgumentParser]",
    formatter_class: type[argparse.HelpFormatter],
) -> argparse.ArgumentParser:
    """Register 'vectorstore' command parser."""
    parser = subparsers.add_parser(
        "vectorstore",
        help="Manage vector store collections",
        description="Inspect a vector store collection and add the keyword index "
        "hybrid search needs.",
        formatter_class=formatter_class,
    )
    commands = parser.add_subparsers(
        dest="vectorstore_command", title="Vector Store Operations"
    )
    status = commands.add_parser(
        "status",
        help="Show whether a collection can be searched by keyword",
        formatter_class=formatter_class,
    )
    enable = commands.add_parser(
        "enable-hybrid",
        help="Add a keyword index to an existing collection (nothing is re-embedded)",
        formatter_class=formatter_class,
    )
    for command in (status, enable):
        command.add_argument(
            "--collection",
            help="Collection name (default: VECTORSTORE_COLLECTION_NAME)",
        )
    enable.add_argument(
        "--no-wait",
        action="store_true",
        help="Index at once: only when no other process is writing",
    )
    return parser


__all__ = ["register_parser", "run_vectorstore"]
