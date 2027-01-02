"""Agent runs from the shell: list them, explain one, compare two.

The same answers as ``GET /runs`` and ``GET /runs/{run_id}``, read from the
checkpoint store directly, for the operator who has a shell on the host and not the
admin password at hand. No question, answer, argument or result is printed.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from baselith.core.cli.ui import console, print_error, print_header, print_success

if TYPE_CHECKING:
    from baselith.core.orchestration.checkpoint import Checkpoint

_STATUSES = ("not_started", "running", "awaiting_approval", "completed", "failed")
#: What ``list`` shows of a run, in the store's own names.
_LISTED = (
    "run_id",
    "tenant_id",
    "intent",
    "status",
    "error_code",
    "duration_ms",
    "cost_usd",
    "tokens",
    "forked_from",
    "created_at",
    "updated_at",
)


def _store() -> Any:
    """The durable checkpoint store; an in-process one is another process's.

    Raises:
        LookupError: This deployment keeps no runs a second process can read.
    """
    from baselith.core.orchestration.checkpoint_factory import (
        get_default_checkpoint_store,
        resolved_checkpoint_backend,
    )

    backend = resolved_checkpoint_backend()
    if backend in (None, "memory"):
        raise LookupError(
            "This deployment keeps no runs outside the server's memory "
            f"(checkpoints: {backend or 'off'}). Use GET /runs on the server, or set "
            "ORCHESTRATOR_CHECKPOINT_BACKEND to postgres or sqlite."
        )
    return get_default_checkpoint_store()


async def _load(store: Any, run_id: str) -> Checkpoint:
    found: Checkpoint | None = await store.load(run_id)
    if found is None:
        raise LookupError(f"No run {run_id!r}.")
    return found


async def _run(command: str, options: dict[str, Any]) -> Any:
    from baselith.core.db.connection import close_async_pool
    from baselith.core.orchestration.run_report import compare_runs, explain_run

    store = _store()
    try:
        if command == "show":
            return explain_run(await _load(store, options["run_id"]))
        if command == "compare":
            left = await _load(store, options["run_id"])
            return compare_runs(left, await _load(store, options["other_run_id"]))
        rows = await store.list_runs(
            tenant_id=options.get("tenant"),
            status=options.get("status"),
            limit=max(1, int(options.get("limit") or 50)),
        )
        return [{name: row.get(name) for name in _LISTED} for row in rows]
    finally:
        await close_async_pool()


def _line(text: str) -> None:
    console.print(text, highlight=False, markup=False)


def _seconds(duration_ms: float | None) -> str:
    return "-" if duration_ms is None else f"{duration_ms / 1000:.1f}s"


def _cost(value: float | None) -> str:
    return "-" if value is None else f"${value:.4f}"


def _print_list(rows: list[dict[str, Any]]) -> None:
    print_header("🏃 Runs", "Newest first")
    if not rows:
        print_success("No runs.")
        return
    for row in rows:
        ago = round(max(0.0, time.time() - float(row["updated_at"])))
        _line(
            f"{row['run_id']}  {row['error_code'] or row['status']}  "
            f"{_seconds(row['duration_ms'])}  {_cost(row['cost_usd'])}  "
            f"{ago}s ago  tenant {row['tenant_id'] or 'default'}"
        )


def _print_report(report: dict[str, Any]) -> None:
    print_header("🏃 Run", report["run_id"])
    why = report["error_code"]
    detail = f" ({report['error_detail']})" if report["error_detail"] else ""
    usage = report["usage"]
    _line(f"status  {report['status']}{f': {why}{detail}' if why else ''}")
    _line(f"tenant  {report['tenant_id']}   intent {report['intent'] or '-'}")
    _line(f"took    {_seconds(report['duration_ms'])}")
    _line(f"cost    {_cost(usage['cost_usd'])}   tokens {usage['tokens'] or 0}")
    if report["waiting_for"]:
        _line(f"waits   approval of {report['waiting_for']['tool']}")
    if report["forked_from"]:
        origin = report["forked_from"]
        _line(f"fork of {origin['run_id']} at version {origin['version']}")
    for number, step in enumerate(report["steps"], start=1):
        ended = step["error_code"] or step["outcome"] or "-"
        if step["outcome"] == "refused":
            ended = f"refused: {ended}"
        _line(f"{number:>4}  {step['tool']}  {ended}  {_seconds(step['duration_ms'])}")
    for kind, found in report["references"].items():
        _line(f"{kind}: {', '.join(item['id'] for item in found)}")


def _print_comparison(found: dict[str, Any]) -> None:
    left, right = found["run_ids"]
    print_header("🏃 Runs compared", f"{left}  |  {right}")
    for name in ("status", "error_code", "steps"):
        _line(f"{name:<14}{found[name][0]}  |  {found[name][1]}")
    took, cost = found["duration_ms"], found["usage"]["cost_usd"]
    _line(f"{'took':<14}{_seconds(took[0])}  |  {_seconds(took[1])}")
    _line(f"{'cost':<14}{_cost(cost[0])}  |  {_cost(cost[1])}")
    _line(f"{'question':<14}{'same' if found['same_question'] else 'different'}")
    _line(f"{'answer':<14}{'same' if found['same_answer'] else 'different'}")
    part = found["first_difference"]
    if part is None:
        print_success("Every recorded step is the same.")
        return
    tools = [step["tool"] if step else "(no step)" for step in part["steps"]]
    _line(
        f"They part at step {part['index'] + 1} ({part['reason']}): "
        f"{tools[0]}  |  {tools[1]}"
    )


_PRINTERS: dict[str, Callable[[Any], None]] = {
    "list": _print_list,
    "show": _print_report,
    "compare": _print_comparison,
}


def run_runs(command: str, options: dict[str, Any], json_output: bool = False) -> int:
    """List runs, explain one or compare two.

    Args:
        command: ``list``, ``show`` or ``compare``.
        options: The parsed command-line options.
        json_output: Print JSON instead of text.

    Returns:
        ``0`` on success, ``1`` when the runs cannot be read or a run does not exist.
    """
    try:
        outcome = asyncio.run(_run(command, options))
    except Exception as exc:
        known = isinstance(exc, LookupError)
        text = str(exc) if known else f"{type(exc).__name__}: {exc}"
        if json_output:
            print(json.dumps({"error": text}))
        elif known:
            print_error(text)
        else:
            print_error("The runs could not be read", text)
        return 1
    if json_output:
        print(json.dumps(outcome, indent=2, default=str))
    else:
        _PRINTERS[command](outcome)
    return 0


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    formatter_class: type[argparse.HelpFormatter],
) -> argparse.ArgumentParser:
    """Register the 'runs' command parser."""
    parser = subparsers.add_parser(
        "runs",
        help="List agent runs, explain one or compare two",
        description="What a run did, how long it took, what it cost and why it "
        "stopped. Questions, answers, arguments and results are never printed.",
        formatter_class=formatter_class,
    )
    commands = parser.add_subparsers(dest="runs_command", title="Run Operations")
    listing = commands.add_parser(
        "list", help="Show the latest runs", formatter_class=formatter_class
    )
    listing.add_argument("--tenant", help="Only this tenant's runs")
    listing.add_argument("--status", choices=_STATUSES, help="Only this state")
    listing.add_argument("--limit", type=int, default=50, help="Most runs to show")
    show = commands.add_parser(
        "show", help="Explain one run", formatter_class=formatter_class
    )
    show.add_argument("run_id", help="The run")
    compare = commands.add_parser(
        "compare", help="Say where two runs part", formatter_class=formatter_class
    )
    compare.add_argument("run_id", help="One run")
    compare.add_argument("other_run_id", help="The other")
    return parser


__all__ = ["register_parser", "run_runs"]
