"""The executors that pass the tool chokepoint are pinned, by call site.

Every model-driven tool executor is meant to route each call through
:func:`baselith.core.orchestration.enforcement.enforce_tool_invocation`: the
contract, plugin capability, pre-hooks, redaction, approval, budget, rate
limit and audit all live there. Nothing else enumerates those executors, so a
refactor that drops one call would silently take an executor out of every
control at once. This test scans the source tree (core and plugins) with
``ast`` and compares the set of ``(file, enclosing function)`` pairs that call
the chokepoint with a pinned constant.

It also keeps :data:`KNOWN_UNGATED_EXECUTORS` honest: a documented list of the
model-driven executors that do not pass the chokepoint today. It is
documentation, not detection; the test only checks that each listed file
still exists, so a deleted file forces the entry to be cleaned up.

The workflow HTTP and CODE nodes left that list: with ``WORKFLOWS_AUTONOMY_LEVEL``
set they pass the chokepoint through ``node_gate``, and
:data:`PINNED_NODE_GATE_CALLERS` pins that each handler still calls its gate.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit]

REPO_ROOT = Path(__file__).resolve().parents[4]
SCAN_ROOT = REPO_ROOT / "baselith"
CHOKEPOINT = "enforce_tool_invocation"
CHOKEPOINT_MODULE = "baselith.core.orchestration.enforcement"
_SKIPPED_PARTS = frozenset({"tests", "ui", "node_modules"})

#: Every ``(file, enclosing function)`` that calls the chokepoint today.
PINNED_CHOKEPOINT_CALL_SITES: frozenset[tuple[str, str]] = frozenset(
    {
        # Typed agent (``Agent``): ``gate_tool_call`` / ``execute_tool``.
        ("baselith/core/agent/_tool_dispatch.py", "_gate"),
        # Swarm handler: one gate per task, inside the per-task closure.
        ("baselith/core/orchestration/handlers/swarm_execution.py", "_execute_single"),
        # ``ParallelToolExecutor``.
        ("baselith/core/orchestration/parallel.py", "_execute_single"),
        # ReAct loop.
        ("baselith/core/reasoning/react_tools.py", "_enforce_tool_gates"),
        # Tree of Thoughts: the sandboxed code a thought runs.
        ("baselith/core/reasoning/tot/execution.py", "run_thought_code"),
        # Workflow ``TOOL`` nodes.
        ("baselith/core/workflows/node_handlers.py", "_enforce_tool_gate"),
        # Workflow ``HTTP`` writes and ``CODE`` nodes (opt-in, see
        # ``WORKFLOWS_AUTONOMY_LEVEL``): both reach the chokepoint here, and
        # ``PINNED_NODE_GATE_CALLERS`` pins who calls this.
        ("baselith/core/workflows/node_gate.py", "_through_chokepoint"),
    }
)

#: The workflow node handlers that must call their gate helper. The helper is
#: the one place the chokepoint is reached, so dropping the call in a handler
#: would silently take that node out of the approval gate: this pins it.
PINNED_NODE_GATE_CALLERS: frozenset[tuple[str, str, str]] = frozenset(
    {
        ("baselith/core/workflows/nodes_http.py", "handle_http", "gate_http_call"),
        ("baselith/core/workflows/nodes_code.py", "handle_code", "gate_code_call"),
    }
)

#: Model-driven executors that do NOT pass the chokepoint today, with why (the
#: ones the framework itself ships; a deployment's plugins list their own in
#: their own tests).
KNOWN_UNGATED_EXECUTORS: tuple[tuple[str, str], ...] = (
    (
        "baselith/core/mcp/tool_handlers.py",
        "inbound tools/call of the platform's own MCP server: own autonomy refusal",
    ),
)


def _chokepoint_aliases(tree: ast.Module) -> tuple[set[str], set[str]]:
    """Names bound to the chokepoint function and to its module."""
    functions = {CHOKEPOINT}
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            for alias in node.names:
                if alias.name == CHOKEPOINT:
                    functions.add(alias.asname or alias.name)
                elif f"{node.module}.{alias.name}" == CHOKEPOINT_MODULE:
                    modules.add(alias.asname or alias.name)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == CHOKEPOINT_MODULE:
                    modules.add(alias.asname or alias.name)
    return functions, modules


def _is_chokepoint_call(call: ast.Call, functions: set[str], modules: set[str]) -> bool:
    func = call.func
    if isinstance(func, ast.Name):
        return func.id in functions
    if isinstance(func, ast.Attribute):
        # ``enforcement.enforce_tool_invocation(...)``, any module alias, and
        # the fully dotted ``baselith.core....enforcement.enforce_...``.
        return func.attr == CHOKEPOINT or (
            func.attr in functions and ast.unparse(func.value) in modules
        )
    return False


def _call_sites_in(tree: ast.Module) -> set[str]:
    """Names of the innermost functions that call the chokepoint."""
    functions, modules = _chokepoint_aliases(tree)
    found: set[str] = set()

    def visit(node: ast.AST, enclosing: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
                visit(child, child.name)
                continue
            if isinstance(child, ast.Call) and _is_chokepoint_call(
                child, functions, modules
            ):
                found.add(enclosing)
            visit(child, enclosing)

    visit(tree, "<module>")
    return found


def scan_chokepoint_call_sites(root: Path = SCAN_ROOT) -> set[tuple[str, str]]:
    """Every ``(repo-relative file, enclosing function)`` calling the chokepoint."""
    sites: set[tuple[str, str]] = set()
    for path in sorted(root.rglob("*.py")):
        relative = path.relative_to(REPO_ROOT)
        if _SKIPPED_PARTS.intersection(relative.parts):
            continue
        source = path.read_text(encoding="utf-8", errors="replace")
        if CHOKEPOINT not in source:
            continue
        tree = ast.parse(source, filename=str(path))
        sites.update((relative.as_posix(), name) for name in _call_sites_in(tree))
    return sites


def test_chokepoint_call_sites_are_pinned() -> None:
    actual = scan_chokepoint_call_sites()
    missing = PINNED_CHOKEPOINT_CALL_SITES - actual
    added = actual - PINNED_CHOKEPOINT_CALL_SITES
    assert not missing and not added, (
        "The set of executors calling enforce_tool_invocation changed.\n"
        f"  no longer calling it: {sorted(missing)}\n"
        f"  newly calling it:     {sorted(added)}\n"
        "A site that disappeared means an executor may have stopped passing "
        "the chokepoint: route it through enforce_tool_invocation again. A new "
        "site, or a renamed function, is added to PINNED_CHOKEPOINT_CALL_SITES "
        "deliberately, in the same change."
    )


def _calls_in_function(path: Path, function: str) -> set[str]:
    """Names called, by plain name, anywhere inside ``function`` of ``path``."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    called: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and (
            node.name == function
        ):
            called.update(
                call.func.id
                for call in ast.walk(node)
                if isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
            )
    return called


def test_http_and_code_nodes_still_call_their_gate() -> None:
    missing = [
        (path, function, helper)
        for path, function, helper in sorted(PINNED_NODE_GATE_CALLERS)
        if helper not in _calls_in_function(REPO_ROOT / path, function)
    ]
    assert not missing, (
        f"Workflow node handlers stopped calling their approval gate: {missing}. "
        "An HTTP write or a CODE node then runs under no policy even with "
        "WORKFLOWS_AUTONOMY_LEVEL set."
    )


def test_known_ungated_executors_still_exist() -> None:
    gone = [
        path for path, _ in KNOWN_UNGATED_EXECUTORS if not (REPO_ROOT / path).is_file()
    ]
    assert not gone, (
        f"KNOWN_UNGATED_EXECUTORS names files that no longer exist: {gone}. "
        "Remove the entry, or point it at where that executor moved."
    )


def test_known_ungated_executors_are_documented_once() -> None:
    paths = [path for path, _ in KNOWN_UNGATED_EXECUTORS]
    assert len(paths) == len(set(paths))
    assert all(reason.strip() for _, reason in KNOWN_UNGATED_EXECUTORS)


def test_the_scanner_sees_every_import_form() -> None:
    source = """
from baselith.core.orchestration.enforcement import enforce_tool_invocation as gate
from baselith.core.orchestration import enforcement as enf
import baselith.core.orchestration.enforcement as mod

async def plain():
    await gate({}, "t")

async def via_module():
    await enf.enforce_tool_invocation({}, "t")

class Executor:
    async def run(self):
        async def inner():
            await mod.enforce_tool_invocation({}, "t")
        return inner

def untouched():
    return enforce_tool_invocation_docs()
"""
    assert _call_sites_in(ast.parse(source)) == {"plain", "via_module", "inner"}
