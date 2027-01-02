"""Tool-call ledger: the calls nobody knows the outcome of, and settling them.

A call with effects whose answer was lost (a deadline, a connection that broke, a
process that stopped) is kept as ``unknown`` and never repeated. Somebody has to
look at the other system and say what happened; this is where they say it.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import time
from typing import TYPE_CHECKING, Any

from baselith.core.cli.ui import (
    console,
    print_error,
    print_header,
    print_success,
    print_warning,
)
from baselith.core.observability.logging import get_logger

if TYPE_CHECKING:
    from baselith.core.orchestration.idempotency_postgres import (
        PostgresToolLedger,
        UnresolvedCall,
    )

logger = get_logger(__name__)

#: Shortest key prefix ``resolve`` accepts.
_MIN_PREFIX = 8
#: What a replay of a confirmed call answers when nobody gave its result.
_CONFIRMED = "A person confirmed that this call took effect; its result was not kept."
#: Rows a prefix is looked up among.
_PREFIX_SEARCH = 1000


def _ledger() -> PostgresToolLedger:
    """The durable ledger; the in-process one dies with its worker.

    Raises:
        LookupError: This deployment keeps no durable ledger.
    """
    from baselith.core.config import get_storage_config
    from baselith.core.config.orchestration import get_orchestration_config

    backend = get_orchestration_config().tool_ledger
    if backend in ("off", "memory") or not get_storage_config().postgres_enabled:
        raise LookupError(
            "This deployment has no durable tool ledger "
            f"(ORCHESTRATOR_TOOL_LEDGER={backend}, or Postgres is off)."
        )
    from baselith.core.orchestration.idempotency_postgres import PostgresToolLedger

    return PostgresToolLedger()


def _actor() -> str:
    import getpass

    try:
        return f"cli:{getpass.getuser()}"
    except Exception:  # silent-ok: no passwd entry (a container user id)
        return "cli:unknown"


def _row(call: UnresolvedCall, now: float) -> dict[str, Any]:
    return {
        "key": call.key,
        "status": call.status,
        "tool": call.tool,
        "run_id": call.run_id,
        "tenant_id": call.tenant_id,
        "age_seconds": round(max(0.0, now - call.created_at)),
        "reason": call.error,
    }


async def _list(ledger: PostgresToolLedger, options: dict[str, Any]) -> Any:
    from baselith.core.orchestration.idempotency_postgres import UNRESOLVED_STATUSES

    status = options.get("status")
    calls = await ledger.list_unresolved(
        run_id=options.get("run"),
        statuses=(status,) if status else UNRESOLVED_STATUSES,
        min_age_seconds=float(options.get("older_than") or 0),
        limit=int(options.get("limit") or 50),
    )
    now = time.time()
    return [_row(call, now) for call in calls]


async def _resolve(ledger: PostgresToolLedger, options: dict[str, Any]) -> Any:
    prefix = str(options["key"]).strip().lower()
    if len(prefix) < _MIN_PREFIX:
        raise ValueError(f"Give at least {_MIN_PREFIX} characters of the key.")
    happened = bool(options.get("happened"))
    raw = options.get("result")
    if raw is None and happened:
        raw = _CONFIRMED
    if not happened and raw is not None:
        raise ValueError(
            "--result goes with --happened: a call that did not happen has no result."
        )
    try:
        result = None if raw is None else json.loads(raw)
    except ValueError:
        result = raw  # plain text is what most tools answer with
    matches = [
        call
        for call in await ledger.list_unresolved(limit=_PREFIX_SEARCH)
        if call.key.startswith(prefix)
    ]
    if len(matches) > 1:
        raise ValueError(f"{len(matches)} unresolved calls start with {prefix!r}.")
    actor = _actor()
    note = f"{options.get('note') or 'resolved'} ({actor})"
    done = (
        await ledger.resolve(
            matches[0].key, happened=happened, result=result, note=note
        )
        if matches
        else None
    )
    if done is None:
        raise LookupError(f"No unresolved call has a key starting with {prefix!r}.")
    logger.warning(
        "AUDIT | TOOL_LEDGER | resolve key=%s run=%s tool=%s outcome=%s by=%s",
        done.key,
        done.run_id,
        done.tool,
        done.status,
        actor,
    )
    return {
        "key": done.key,
        "tool": done.tool,
        "run_id": done.run_id,
        "status": done.status,
    }


async def _run(command: str, options: dict[str, Any]) -> Any:
    from baselith.core.db.connection import close_async_pool

    ledger = _ledger()
    try:
        return await (_list if command == "list" else _resolve)(ledger, options)
    finally:
        await close_async_pool()


def _print_list(rows: list[dict[str, Any]]) -> None:
    print_header("🧾 Tool ledger", "Calls with no known outcome")
    if not rows:
        print_success("Nothing to resolve.")
        return
    for row in rows:
        console.print(
            f"[bold]{row['tool']}[/bold]  [yellow]{row['status']}[/yellow]  "
            f"{row['age_seconds']}s ago  tenant {row['tenant_id']}"
        )
        console.print(f"  run  {row['run_id']}", highlight=False, markup=False)
        console.print(f"  key  {row['key']}", highlight=False, markup=False)
        if row["reason"]:
            console.print(f"  why  {row['reason']}", highlight=False, markup=False)
    print_warning(
        "Check the other system, then: baselith ledger resolve <key> "
        "--happened | --did-not-happen"
    )


def run_ledger(command: str, options: dict[str, Any], json_output: bool = False) -> int:
    """List the unresolved calls, or settle one.

    Args:
        command: ``list`` or ``resolve``.
        options: The parsed command-line options.
        json_output: Print JSON instead of text.

    Returns:
        ``0`` on success, ``1`` when the ledger cannot be used or the key does
        not name exactly one unresolved call.
    """
    try:
        outcome = asyncio.run(_run(command, options))
    except (LookupError, ValueError) as exc:
        if json_output:
            print(json.dumps({"error": str(exc)}))
        else:
            print_error(str(exc))
        return 1
    except Exception as exc:
        if json_output:
            print(json.dumps({"error": f"{type(exc).__name__}: {exc}"}))
        else:
            print_error("The tool ledger could not be read", str(exc))
        return 1
    if json_output:
        print(json.dumps(outcome, indent=2, default=str))
    elif command == "list":
        _print_list(outcome)
    else:
        print_success(
            f"{outcome['tool']}: recorded as {outcome['status']} "
            f"(run {outcome['run_id']})"
        )
    return 0


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    formatter_class: type[argparse.HelpFormatter],
) -> argparse.ArgumentParser:
    """Register the 'ledger' command parser."""
    parser = subparsers.add_parser(
        "ledger",
        help="List and settle tool calls whose outcome is unknown",
        description="Calls with effects whose answer was lost are never repeated. "
        "List them, check what happened, and record it.",
        formatter_class=formatter_class,
    )
    commands = parser.add_subparsers(dest="ledger_command", title="Ledger Operations")
    listing = commands.add_parser(
        "list", help="Show the unresolved calls", formatter_class=formatter_class
    )
    listing.add_argument("--run", help="Only the calls of this run")
    listing.add_argument(
        "--status", choices=["unknown", "in_flight"], help="Only this state"
    )
    listing.add_argument(
        "--older-than",
        type=float,
        default=0,
        metavar="SECONDS",
        help="Leave out calls touched more recently (an in_flight call may still be running)",
    )
    listing.add_argument("--limit", type=int, default=50, help="Most calls to show")
    settle = commands.add_parser(
        "resolve",
        help="Record what happened to one call",
        formatter_class=formatter_class,
    )
    settle.add_argument("key", help="The call's key, or the first 8+ characters of it")
    answer = settle.add_mutually_exclusive_group(required=True)
    answer.add_argument(
        "--happened",
        action="store_true",
        help="It took effect: a later attempt gets --result and does not repeat it",
    )
    answer.add_argument(
        "--did-not-happen",
        action="store_true",
        help="It did not: a later attempt may make the call",
    )
    settle.add_argument(
        "--result", help="What a later attempt should be told (JSON, or plain text)"
    )
    settle.add_argument("--note", help="Why, kept with the call")
    return parser


__all__ = ["register_parser", "run_ledger"]
