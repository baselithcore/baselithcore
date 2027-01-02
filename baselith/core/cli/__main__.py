#!/usr/bin/env python3
# PYTHON_ARGCOMPLETE_OK
"""
Baselith-Core CLI.

Command-line interface for project scaffolding, plugin management,
and development utilities.
"""

import argparse
import importlib
import os
import sys
from datetime import UTC
from importlib.metadata import PackageNotFoundError, version
from typing import Any

from baselith.core.cli.bootstrap import ensure_checkout_precedence
from baselith.core.cli.handlers import (
    cmd_cache,
    cmd_config,
    cmd_db,
    cmd_docs,
    cmd_doctor,
    cmd_info,
    cmd_init,
    cmd_ledger,
    cmd_lint,
    cmd_plugin,
    cmd_plugin_updater,
    cmd_queue,
    cmd_run,
    cmd_runs,
    cmd_setup,
    cmd_shell,
    cmd_test,
    cmd_up,
    cmd_update,
    cmd_vectorstore,
    cmd_verify,
    cmd_workflow,
    run_command,
)

try:
    from rich.console import Console
    from rich.panel import Panel
    from rich.rule import Rule
    from rich.table import Table
    from rich.text import Text
    from rich_argparse import RichHelpFormatter

    RichHelpFormatter.usage_markup = True
    RichHelpFormatter.group_name_formatter = str.upper
    RichHelpFormatter.styles["argparse.prog"] = "bold cyan"
    RichHelpFormatter.styles["argparse.args"] = "magenta"
    RichHelpFormatter.styles["argparse.metavar"] = "cyan"
    RichHelpFormatter.styles["argparse.help"] = "white"
    RichHelpFormatter.styles["argparse.text"] = "italic"
    RichHelpFormatter.styles["argparse.groups"] = "bold yellow"

    formatter_class: type[argparse.HelpFormatter] = RichHelpFormatter
    Console_class: type[Any] | None = Console
except ImportError:
    formatter_class = argparse.HelpFormatter
    Console_class = None


# ──────────────────────────────────────────
# Command categories (display order)
# ──────────────────────────────────────────

COMMANDS_MAP = {
    "SCAFFOLDING": ["init", "setup", "plugin"],
    "DEVELOPMENT": ["run", "up", "shell", "docs", "workflow"],
    "SYSTEM & HEALTH": ["doctor", "verify", "info", "config"],
    "INFRASTRUCTURE": [
        "db",
        "cache",
        "queue",
        "runs",
        "ledger",
        "vectorstore",
        "plugin-updater",
        "update",
    ],
    "QUALITY & TESTS": ["test", "lint"],
}

# Flat list of all commands for imports
COMMANDS = [cmd for group in COMMANDS_MAP.values() for cmd in group]

# Mapping of commands to handlers. Using lambdas to allow patching in tests.
COMMAND_HANDLERS_MAP: dict[str, Any] = {
    "init": lambda *args, **kwargs: cmd_init(*args, **kwargs),
    "setup": lambda *args, **kwargs: cmd_setup(*args, **kwargs),
    "plugin": lambda *args, **kwargs: cmd_plugin(*args, **kwargs),
    "config": lambda *args, **kwargs: cmd_config(*args, **kwargs),
    "verify": lambda *args, **kwargs: cmd_verify(*args, **kwargs),
    "run": lambda *args, **kwargs: cmd_run(*args, **kwargs),
    "up": lambda *args, **kwargs: cmd_up(*args, **kwargs),
    "shell": lambda *args, **kwargs: cmd_shell(*args, **kwargs),
    "db": lambda *args, **kwargs: cmd_db(*args, **kwargs),
    "cache": lambda *args, **kwargs: cmd_cache(*args, **kwargs),
    "queue": lambda *args, **kwargs: cmd_queue(*args, **kwargs),
    "runs": lambda *args, **kwargs: cmd_runs(*args, **kwargs),
    "ledger": lambda *args, **kwargs: cmd_ledger(*args, **kwargs),
    "vectorstore": lambda *args, **kwargs: cmd_vectorstore(*args, **kwargs),
    "plugin-updater": lambda *args, **kwargs: cmd_plugin_updater(*args, **kwargs),
    "update": lambda *args, **kwargs: cmd_update(*args, **kwargs),
    "workflow": lambda *args, **kwargs: cmd_workflow(*args, **kwargs),
    "docs": lambda *args, **kwargs: cmd_docs(*args, **kwargs),
    "doctor": lambda *args, **kwargs: cmd_doctor(*args, **kwargs),
    "test": lambda *args, **kwargs: cmd_test(*args, **kwargs),
    "lint": lambda *args, **kwargs: cmd_lint(*args, **kwargs),
    "info": lambda *args, **kwargs: cmd_info(*args, **kwargs),
}


# ──────────────────────────────────────────
# ASCII Banner
# ──────────────────────────────────────────

_BANNER_ART = r"""
██████╗  █████╗ ███████╗███████╗██╗     ██╗████████╗██╗  ██╗ ██████╗  ██████╗ ██████╗ ███████╗      
 ██╔══██╗██╔══██╗██╔════╝██╔════╝██║     ██║╚══██╔══╝██║  ██║██╔════╝ ██╔═══██╗██╔══██╗██╔════╝      
 ██████╔╝███████║███████╗█████╗  ██║     ██║   ██║   ███████║██║      ██║   ██║██████╔╝█████╗        
 ██╔══██╗██╔══██║╚════██║██╔══╝  ██║     ██║   ██║   ██╔══██║██║      ██║   ██║██╔══██╗██╔══╝        
 ██████╔╝██║  ██║███████║███████╗███████╗██║   ██║   ██║  ██║╚██████╗ ╚██████╔╝██║  ██║███████╗ ██╗  
 ╚═════╝ ╚═╝  ╚═╝╚══════╝╚══════╝╚══════╝╚═╝   ╚═╝   ╚═╝  ╚═╝ ╚═════╝  ╚═════╝ ╚═╝  ╚═╝╚══════╝ ╚═╝
"""


def _get_version() -> str:
    """Resolve installed package version."""
    try:
        return version("baselith-core")
    except PackageNotFoundError:
        return "0.0.0-dev"


def print_banner() -> None:
    """Print the Baselith-Core CLI gradient banner."""
    if Console_class is None:
        return
    from baselith.core.cli.ui import console as ui_console
    from baselith.core.cli.ui import create_gradient_text

    console = ui_console or Console_class()
    console.print()

    # Render banner with gradient
    for line in _BANNER_ART.strip().splitlines():
        console.print(create_gradient_text(line))

    # Subtitle + version
    subtitle = Text(justify="center")
    subtitle.append("  Multi-Agent, Plugin-First Framework", style="dim italic")
    subtitle.append(f"  •  v{_get_version()}", style="dim cyan")
    subtitle.append("  •  https://baselithcore.xyz", style="bold yellow")
    console.print(subtitle)
    console.print()


def print_help_menu(parser: argparse.ArgumentParser) -> None:
    """Print a professional categorized help menu."""
    if Console_class is None:
        parser.print_help()
        return

    from baselith.core.cli.ui import console as ui_console

    console = ui_console or Console_class()
    print_banner()

    # Extract help text from subparsers
    helps: dict[str, str] = {}
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for choice_action in action._choices_actions:
                helps[choice_action.dest] = choice_action.help or ""

    # Build categorized command table
    table = Table(box=None, show_header=False, expand=False, padding=(0, 2))
    table.add_column("Category", style="bold yellow", width=22)
    table.add_column("Command", style="bold cyan", width=12)
    table.add_column("Description", style="white")

    for category, cmds in COMMANDS_MAP.items():
        is_first = True
        for cmd in cmds:
            desc = helps.get(cmd, "")
            table.add_row(category if is_first else "", cmd, desc)
            is_first = False
        table.add_section()

    console.print(
        Panel(
            table,
            title="[bold blue]Command Menu[/bold blue]",
            border_style="blue",
            expand=False,
        )
    )

    # Usage footer
    console.print()
    console.print(
        "[bold dim]Usage:[/bold dim] [bold cyan]baselith[/bold cyan] "
        "[magenta]<command>[/magenta] [cyan][options][/cyan]"
    )
    console.print(
        "[dim]Use[/dim] [bold cyan]baselith <command> --help[/bold cyan] "
        "[dim]for detailed info on any command.[/dim]"
    )

    # Quick-start tips
    console.print()
    console.print(Rule(title="Quick Start", style="dim"))
    tips = Table(box=None, show_header=False, padding=(0, 2))
    tips.add_column("Tip", style="dim", width=30)
    tips.add_column("Command", style="cyan")
    tips.add_row("Bootstrap a new project", "baselith init my-app")
    tips.add_row("Check system health", "baselith doctor")
    tips.add_row("Start dev server", "baselith run")
    tips.add_row("Run the test suite", "baselith test")
    console.print(tips)
    console.print()


# ──────────────────────────────────────────
# Command Dispatchers
# ──────────────────────────────────────────


def _debug_log(msg: str) -> None:
    """Emit a diagnostic line to stderr when ``BASELITH_CLI_DEBUG`` is set.

    Command/plugin registration must never crash the whole CLI, but silently
    swallowing failures hides broken commands. This surfaces them on demand.
    """
    if os.environ.get("BASELITH_CLI_DEBUG"):
        print(f"[baselith-cli] {msg}", file=sys.stderr)


def _configure_cli_logging() -> None:
    """Take ownership of logging for the CLI process.

    ``CoreConfig`` deliberately does not configure logging — it leaves that to
    whoever owns the process (see the comment in ``baselith/core/config/base.py``). The
    API entry point does it through ``baselith.core.observability.setup``; the CLI did
    not do it at all, so structlog stayed at its unconfigured default. Every
    command printed library DEBUG records ahead of its own output::

        ❯ baselith plugin validate my_plugin
        2026-09-18 16:52:47 [debug    ] CacheMetricsCollector initialized
        2026-09-18 16:52:47 [debug    ] Created metrics for cache '...'

    and ``LOG_LEVEL_CONSOLE`` did nothing, because nothing ever read it.

    A CLI's stdout is a UI — tables, panels, prompts — so the default here is
    WARNING rather than the INFO the config carries for a server: an operator
    who wants the chatter asks for it, and gets exactly the level they named.
    ``log_json`` is treated the same way. ``model_fields_set`` is what makes
    "the operator chose INFO" distinguishable from "nobody said anything and
    the field defaults to INFO".
    """
    try:
        from baselith.core.config import get_app_config
        from baselith.core.observability.logging import configure_logging

        config = get_app_config()
        explicit = config.model_fields_set
        configure_logging(
            level=(
                config.log_level_console
                if "log_level_console" in explicit
                else "WARNING"
            ),
            json_output=config.log_json if "log_json" in explicit else False,
        )
    except Exception as e:
        # A CLI that cannot set up logging must still run its command; the
        # only cost is the noise this function exists to remove.
        _debug_log(f"failed to configure logging: {e!r}")


def _inject_global_format(parser: argparse.ArgumentParser) -> None:
    """Allow ``--format`` on every (sub)command, at any nesting depth.

    The root parser already declares ``--format`` (with ``default="text"``),
    but argparse does not propagate it to subparsers, so ``baselith db status
    --format json`` would fail while ``baselith --format json db status``
    works. This walks the subparser tree and re-declares the flag on each node
    with ``default=SUPPRESS`` — present only when the user actually passes it,
    so a value parsed at an outer level is never clobbered by an inner default.
    """
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for sub in action.choices.values():
                try:
                    sub.add_argument(
                        "--format",
                        choices=["text", "json"],
                        default=argparse.SUPPRESS,
                        help="Output format (text or json)",
                    )
                except argparse.ArgumentError:
                    pass  # already declared on this subparser; leave it
                _inject_global_format(sub)


def _register_plugin_clis(subparsers: Any, formatter_class: Any) -> None:
    """Add the subcommands of every plugin that ships a ``cli.py``.

    Scans the plugin root the app reads (``baselith/plugins`` in a checkout
    since 1.0, never a cwd-relative ``plugins``) and imports each
    ``baselith.plugins.<name>.cli``; a plugin that fails to import is skipped.
    """
    from baselith.core.config.plugins import plugins_root

    plugins_dir = plugins_root()
    if not plugins_dir.is_dir():
        return
    for plugin_path in sorted(plugins_dir.iterdir()):
        if not (plugin_path.is_dir() and (plugin_path / "cli.py").is_file()):
            continue
        try:
            plugin_module = importlib.import_module(
                f"baselith.plugins.{plugin_path.name}.cli"
            )
            if hasattr(plugin_module, "register_parser"):
                plugin_module.register_parser(subparsers, formatter_class)
        except Exception as e:
            _debug_log(f"failed to register plugin CLI '{plugin_path.name}': {e!r}")


#: Commands that must never execute plugin code: the operator runs them when
#: a plugin is broken or mid-update.
_PLUGIN_FREE_COMMANDS = frozenset({"plugin-updater", "update"})


def _skips_plugin_clis(argv: list[str]) -> bool:
    """Return True when the command named by ``argv`` must not load plugin CLIs.

    Only the first positional token counts (the global ``--format`` and its
    value are skipped), so the name appearing as an unrelated argument does
    not trigger it.
    """
    words = iter(argv)
    for word in words:
        if word == "--format":
            next(words, None)
            continue
        if word.startswith("-"):
            continue
        return word in _PLUGIN_FREE_COMMANDS
    return False


def main() -> int:
    """Main CLI entry point."""
    # Before anything else: if we are standing in a source checkout but the
    # imported ``core`` came from an installed (possibly stale) distribution,
    # re-exec against the checkout. Mixing the two silently breaks plugins —
    # ``plugins/`` resolves from the checkout via pkgutil.extend_path while
    # ``core.*`` stays on the old wheel.
    ensure_checkout_precedence()

    # Before any command module can emit a record: importing them is itself
    # enough to log (cache metrics register at import time), so this has to
    # happen ahead of the registration loop below, not next to the dispatch.
    _configure_cli_logging()

    current_version = _get_version()

    parser = argparse.ArgumentParser(
        prog="baselith",
        description="Baselith-Core CLI - Project scaffolding and management",
        formatter_class=formatter_class,
        add_help=False,
    )

    parser.add_argument(
        "--help", "-h", action="store_true", help="Show this help message"
    )
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {current_version}"
    )
    parser.add_argument(
        "--format",
        choices=["text", "json"],
        default="text",
        help="Output format (text or json)",
    )

    subparsers = parser.add_subparsers(
        dest="command", help="Available commands", required=False
    )

    # Register all commands from their modules. A single broken command must
    # not take down the whole CLI, but it must not vanish silently either: a
    # core command missing from --help reads as "no such feature". One line
    # always; the full repr under BASELITH_CLI_DEBUG.
    for cmd_name in COMMANDS:
        try:
            module_name = cmd_name.replace("-", "_")
            module = importlib.import_module(
                f"baselith.core.cli.commands.{module_name}"
            )
            if hasattr(module, "register_parser"):
                module.register_parser(subparsers, formatter_class)
        except Exception as e:
            print(
                f"baselith: warning: command '{cmd_name}' unavailable "
                f"({type(e).__name__}); set BASELITH_CLI_DEBUG=1 for details",
                file=sys.stderr,
            )
            _debug_log(f"failed to register command '{cmd_name}': {e!r}")

    # Dynamic Plugin CLI registration
    if not _skips_plugin_clis(sys.argv[1:]):
        _register_plugin_clis(subparsers, formatter_class)

    # Make --format usable before or after any (sub)command token.
    _inject_global_format(parser)

    try:
        import argcomplete

        argcomplete.autocomplete(parser)
    except ImportError:
        pass

    args = parser.parse_args()

    # Show the banner help menu for `baselith`, `baselith --help`, or any
    # invocation without a subcommand. Driven by parsed args rather than raw
    # ``sys.argv`` indexing, which mishandles leading global flags.
    if getattr(args, "help", False) or args.command is None:
        print_help_menu(parser)
        return 0

    # Dispatch via explicit handler registry, with fallback to
    # parser-provided handlers (set_defaults(handler=...)) used by plugin CLIs.
    handler = COMMAND_HANDLERS_MAP.get(args.command) or getattr(args, "handler", None)
    if handler and callable(handler):
        # Through ``run_command``, never straight at the handler: it is what
        # declares the ``system`` tenant under DB_RLS_ENABLED, and this is the
        # only point every command passes — including the ones plugins add to
        # the map above at import time and the ``set_defaults(handler=...)``
        # fallback on the same line.
        result: Any = run_command(args.command, handler, args)
        return int(result) if isinstance(result, int) else 0

    # Unknown / unregistered command
    print_help_menu(parser)
    return 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        if Console_class is not None:
            from baselith.core.cli.ui import console

            console.print("\n[yellow]Operation cancelled by user.[/yellow]")
        else:
            print("\nOperation cancelled by user.")
        sys.exit(130)
    except Exception as e:
        import traceback
        from datetime import datetime
        from pathlib import Path

        crash_log = Path.home() / ".baselith" / "crash-report.log"
        crash_log.parent.mkdir(parents=True, exist_ok=True)
        # Append (not overwrite) with a UTC timestamp so prior crashes are not
        # lost and reports can be correlated chronologically.
        ts = datetime.now(UTC).isoformat()
        with open(crash_log, "a", encoding="utf-8") as f:
            f.write(f"\n{'=' * 70}\n[{ts}] Exception: {e}\n\n")
            f.write(traceback.format_exc())

        if Console_class is not None:
            from baselith.core.cli.ui import console, print_error

            print_error("An unexpected error occurred", str(e))
            console.print(f"[dim]Details saved to {crash_log}[/dim]")
        else:
            print(f"An unexpected error occurred: {e}")
            print(f"Details saved to {crash_log}")
        sys.exit(1)
