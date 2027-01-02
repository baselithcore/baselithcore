"""The executors that pass the tool gate are pinned, by call site.

Every executor of a tool call reaches one chokepoint,
:func:`baselith.core.orchestration.enforcement.enforce_tool_invocation`: the
contract, plugin capability, pre-hooks, redaction, approval, budget, rate
limit and audit all live there. It is called from one place,
:func:`~baselith.core.orchestration.governed_call.gate_call`, so that the call's
outcome lands on the same record as the decision; an executor calls that, or
:func:`~baselith.core.orchestration.governed_call.governed_call`.

Nothing else enumerates those executors, so a refactor that drops one call would
silently take an executor out of every control at once. This test scans the
source tree (core and plugins) with ``ast`` and compares every call of one of the
three functions with :data:`PINNED_CALL_SITES`. What each executor then does is
checked by running it, in ``test_tool_execution_paths.py``.

It also keeps :data:`KNOWN_UNGATED_EXECUTORS` honest: a documented list of the
paths that do not pass the gate. It is documentation, not detection; the test
only checks that each listed file still exists, so a deleted file forces the
entry to be cleaned up.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit]

REPO_ROOT = Path(__file__).resolve().parents[4]
SCAN_ROOT = REPO_ROOT / "baselith"
#: The chokepoint and the two functions around it, with the module of each.
GATES = {
    "enforce_tool_invocation": "baselith.core.orchestration.enforcement",
    "gate_call": "baselith.core.orchestration.governed_call",
    "governed_call": "baselith.core.orchestration.governed_call",
}
_SKIPPED_PARTS = frozenset({"tests", "ui", "node_modules"})

#: Every ``(file, enclosing function, gate)`` in the package.
PINNED_CALL_SITES: frozenset[tuple[str, str, str]] = frozenset(
    {
        # The only caller of the chokepoint itself.
        (
            "baselith/core/orchestration/governed_call.py",
            "gate_call",
            "enforce_tool_invocation",
        ),
        ("baselith/core/orchestration/governed_call.py", "governed_call", "gate_call"),
        # Typed agent (``Agent``): ``gate_tool_call`` / ``execute_tool``.
        ("baselith/core/agent/_tool_dispatch.py", "_gate", "gate_call"),
        # ReAct loop, and the tools of a mounted external MCP server.
        ("baselith/core/reasoning/react_tools.py", "_enforce_tool_gates", "gate_call"),
        # ``ParallelToolExecutor``.
        ("baselith/core/orchestration/parallel.py", "_execute_single", "gate_call"),
        # Swarm handler: one gate per sub-task.
        (
            "baselith/core/orchestration/handlers/swarm_execution.py",
            "_execute_single",
            "governed_call",
        ),
        # Tree of Thoughts: the sandboxed code a thought runs.
        (
            "baselith/core/reasoning/tot/execution.py",
            "run_thought_code",
            "governed_call",
        ),
        # Inbound ``tools/call``, plain or as a task, a plugin's tools included.
        ("baselith/core/mcp/tool_governance.py", "_gate_tool_call", "gate_call"),
        # Workflow ``TOOL`` nodes.
        ("baselith/core/workflows/node_handlers.py", "_enforce_tool_gate", "gate_call"),
        # Workflow ``HTTP`` and ``CODE`` nodes: ``PINNED_NODE_GATE_CALLERS`` pins
        # who calls this.
        ("baselith/core/workflows/node_gate.py", "_through_chokepoint", "gate_call"),
        # Each action the model chooses in a browser task.
        (
            "baselith/plugins/browser_agent/agent/gate.py",
            "run_gated_action",
            "governed_call",
        ),
        # Each sandbox run of a coding task, the agent's one effect.
        (
            "baselith/plugins/coding_agent/runner/gate.py",
            "gated_run",
            "governed_call",
        ),
    }
)

#: Handlers that must call their gate helper: the helper is the one place the
#: gate is reached, so dropping the call would silently ungate that path.
PINNED_NODE_GATE_CALLERS: frozenset[tuple[str, str, str]] = frozenset(
    {
        ("baselith/core/workflows/nodes_http.py", "handle_http", "gate_http_call"),
        ("baselith/core/workflows/nodes_code.py", "handle_code", "gate_code_call"),
        (
            "baselith/core/workflows/node_handlers.py",
            "handle_tool",
            "_enforce_tool_gate",
        ),
        (
            "baselith/plugins/browser_agent/agent/__init__.py",
            "_run_task",
            "run_gated_action",
        ),
    }
)

#: Paths that do NOT pass the gate, with why (the ones the framework itself
#: ships; a deployment's plugins list their own in their own tests).
KNOWN_UNGATED_EXECUTORS: tuple[tuple[str, str], ...] = (
    (
        "baselith/core/mcp/resource_handlers.py",
        "inbound resources/read: returns data, runs no tool",
    ),
    (
        "baselith/core/mcp/prompt_handlers.py",
        "inbound prompts/get: renders a prompt, runs no tool",
    ),
)


def _gate_aliases(tree: ast.Module) -> tuple[dict[str, str], set[str]]:
    """Local names of the gate functions, and of the modules defining them."""
    functions = {name: name for name in GATES}
    modules: set[str] = set()
    homes = set(GATES.values())
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            for alias in node.names:
                if alias.name in GATES:
                    functions[alias.asname or alias.name] = alias.name
                elif f"{node.module}.{alias.name}" in homes:
                    modules.add(alias.asname or alias.name)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in homes:
                    modules.add(alias.asname or alias.name)
    return functions, modules


def _gate_called(
    call: ast.Call, functions: dict[str, str], modules: set[str]
) -> str | None:
    func = call.func
    if isinstance(func, ast.Name):
        return functions.get(func.id)
    # ``enforcement.enforce_tool_invocation(...)``, any module alias, and the
    # fully dotted ``baselith.core....enforcement.enforce_...``.
    if isinstance(func, ast.Attribute) and (
        func.attr in GATES or ast.unparse(func.value) in modules
    ):
        return functions.get(func.attr)
    return None


def _call_sites_in(tree: ast.Module) -> set[tuple[str, str]]:
    """``(innermost function, gate)`` of every call of a gate."""
    functions, modules = _gate_aliases(tree)
    found: set[tuple[str, str]] = set()

    def visit(node: ast.AST, enclosing: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
                visit(child, child.name)
                continue
            if isinstance(child, ast.Call):
                gate = _gate_called(child, functions, modules)
                if gate is not None:
                    found.add((enclosing, gate))
            visit(child, enclosing)

    visit(tree, "<module>")
    return found


def scan_call_sites(root: Path = SCAN_ROOT) -> set[tuple[str, str, str]]:
    """Every ``(repo-relative file, enclosing function, gate)`` in the package."""
    sites: set[tuple[str, str, str]] = set()
    for path in sorted(root.rglob("*.py")):
        relative = path.relative_to(REPO_ROOT)
        if _SKIPPED_PARTS.intersection(relative.parts):
            continue
        source = path.read_text(encoding="utf-8", errors="replace")
        if not any(gate in source for gate in GATES):
            continue
        tree = ast.parse(source, filename=str(path))
        sites.update(
            (relative.as_posix(), name, gate) for name, gate in _call_sites_in(tree)
        )
    return sites


def test_gate_call_sites_are_pinned() -> None:
    actual = scan_call_sites()
    missing = PINNED_CALL_SITES - actual
    added = actual - PINNED_CALL_SITES
    assert not missing and not added, (
        "The set of executors calling the tool gate changed.\n"
        f"  no longer calling it: {sorted(missing)}\n"
        f"  newly calling it:     {sorted(added)}\n"
        "A site that disappeared means an executor may have stopped passing the "
        "gate: route it through governed_call (or gate_call and a record) again. "
        "A new site, or a renamed function, is added to PINNED_CALL_SITES "
        "deliberately, with a surface in test_tool_execution_paths.py. Calling "
        "enforce_tool_invocation directly records a decision and no outcome."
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


def test_handlers_still_call_their_gate_helper() -> None:
    missing = [
        (path, function, helper)
        for path, function, helper in sorted(PINNED_NODE_GATE_CALLERS)
        if helper not in _calls_in_function(REPO_ROOT / path, function)
    ]
    assert not missing, (
        f"Handlers stopped calling their gate helper: {missing}. What they run "
        "is then seen by no hook, no policy and no audit trail."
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
from baselith.core.orchestration.governed_call import governed_call as record_keeping

async def plain():
    await gate({}, "t")

async def via_module():
    await enf.enforce_tool_invocation({}, "t")

class Executor:
    async def run(self):
        async def inner():
            await mod.enforce_tool_invocation({}, "t")
        return inner

async def governed():
    await record_keeping({}, "t")

def untouched():
    return enforce_tool_invocation_docs()
"""
    assert _call_sites_in(ast.parse(source)) == {
        ("plain", "enforce_tool_invocation"),
        ("via_module", "enforce_tool_invocation"),
        ("inner", "enforce_tool_invocation"),
        ("governed", "governed_call"),
    }
