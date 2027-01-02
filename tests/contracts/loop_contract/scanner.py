"""Finds the loops that call a model or a tool, by the shape of the code.

A loop over model calls cannot be recognised by where it lives or what it is
called, but it cannot avoid two things: repeating something, and reaching one of
the few functions through which a model is asked or a tool is allowed. The scan
follows calls by name across the package until it reaches one of those
(:data:`GATES`), and reports every function that repeats such a call in a loop,
in a comprehension, or by calling itself.

Names stand in for types, so the scan finds more than execution loops. That is
the safe direction: what it finds is either in the matrix or on the list in
:mod:`.other_loops`, with a reason. What it cannot see: a repetition whose body
only calls back a plain synchronous function it was given.
"""

from __future__ import annotations

import ast
from collections import defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

#: Where a model is asked, a tool is allowed or called, or a turn is counted.
GATES = frozenset(
    {
        "call_tool",
        "generate",
        "generate_messages",
        "generate_over_messages",
        "generate_response",
        "generate_response_stream",
        "generate_stream",
        "generate_structured",
        "stream_messages",
        "send_fitting",
        "durable_agent_run",
        "enforce_iteration",
        "enforce_tool_invocation",
        "gate_call",
        "governed_call",
        "tick",
    }
)
#: Classes that are a loop already: building one repeats what it is given.
LOOP_CLASSES = frozenset({"EngineeredLoop"})
#: Methods that run something else to its end, when awaited.
RUNNERS = frozenset({"run", "arun", "respond", "solve", "analyze"})

_SKIPPED = frozenset({"tests", "ui", "node_modules"})
_Function = ast.FunctionDef | ast.AsyncFunctionDef
#: A function of the package: its file and its qualified name.
_Key = tuple[str, str]


@dataclass
class _Reach:
    """What a stretch of code calls: a gate directly, and functions by name."""

    gate: bool = False
    functions: set[_Key] = field(default_factory=set)


def _own(nodes: Iterable[ast.AST]) -> Iterator[ast.AST]:
    """Every node below ``nodes``, without entering functions defined there."""
    pending = list(nodes)
    while pending:
        node = pending.pop()
        if isinstance(node, _Function | ast.ClassDef):
            continue
        yield node
        pending.extend(ast.iter_child_nodes(node))


def _repeated(node: ast.AST) -> list[ast.AST]:
    """The code ``node`` repeats; empty when it repeats nothing."""
    if isinstance(node, ast.For | ast.AsyncFor | ast.While):
        return list(node.body)
    if isinstance(node, ast.ListComp | ast.SetComp | ast.GeneratorExp):
        return [node.elt]
    if isinstance(node, ast.DictComp):
        return [node.key, node.value]
    return []


class _Package:
    """The functions of a source tree and the names by which they call each other."""

    def __init__(self, root: Path) -> None:
        self.functions: dict[_Key, _Function] = {}
        #: What a bare name can mean in a file: a method is not among it.
        self._in_file: dict[str, dict[str, list[_Key]]] = defaultdict(dict)
        #: What ``self.name`` can mean in a directory: mixins sit beside their class.
        self._methods: dict[str, dict[str, list[_Key]]] = defaultdict(dict)
        self._imports: dict[str, dict[str, tuple[str, str]]] = {}
        for path in sorted((root / "baselith").rglob("*.py")):
            file = path.relative_to(root)
            if not _SKIPPED & set(file.parts):
                self._read(file.as_posix(), ast.parse(path.read_text(encoding="utf-8")))

    def _read(self, file: str, tree: ast.Module) -> None:
        imports = self._imports[file] = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                package = file.split("/")[: -node.level] if node.level else []
                module = ".".join([*package, *([node.module] if node.module else [])])
                for alias in node.names:
                    imports[alias.asname or alias.name] = (module, alias.name)
        self._define(file, tree, ())

    def _define(self, file: str, parent: ast.AST, inside: tuple[str, ...]) -> None:
        for node in ast.iter_child_nodes(parent):
            within = inside
            if isinstance(node, _Function | ast.ClassDef):
                within = (*inside, node.name)
            if isinstance(node, _Function):
                key = (file, ".".join(within))
                self.functions[key] = node
                if isinstance(parent, ast.ClassDef):
                    names = self._methods[file.rpartition("/")[0]]
                else:
                    names = self._in_file[file]
                names.setdefault(node.name, []).append(key)
            self._define(file, node, within)

    def _named(self, file: str, name: str) -> list[_Key]:
        if name in self._in_file[file]:
            return self._in_file[file][name]
        module, original = self._imports[file].get(name, ("", ""))
        path = module.replace(".", "/")
        for candidate in (f"{path}.py", f"{path}/__init__.py"):
            if found := self._in_file.get(candidate, {}).get(original):
                return found
        return []

    def _own_method(self, file: str, name: str) -> list[_Key]:
        """``self.name``: in this file, or else in a mixin beside it."""
        methods = self._methods[file.rpartition("/")[0]].get(name, [])
        return [key for key in methods if key[0] == file] or methods

    def reach(self, key: _Key, code: Iterable[ast.AST]) -> _Reach:
        """What ``code``, a part of the function ``key``, calls."""
        file = key[0]
        function = self.functions[key]
        given = {a.arg for a in (*function.args.args, *function.args.kwonlyargs)}
        reach = _Reach()
        for node in _own(code):
            if isinstance(node, ast.Await):
                reach.gate |= _runs_what_it_was_given(node, given)
            elif isinstance(node, ast.Attribute):
                reach.gate |= node.attr in GATES
                if isinstance(node.value, ast.Name) and node.value.id in (
                    "self",
                    "cls",
                ):
                    reach.functions.update(self._own_method(file, node.attr))
            elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                reach.gate |= node.id in GATES
                reach.functions.update(self._named(file, node.id))
        return reach


def _runs_what_it_was_given(node: ast.Await, given: set[str]) -> bool:
    """Awaits a callable it received, or an object's ``run``: that may be an agent."""
    value = node.value
    if (
        isinstance(value, ast.Call)
        and isinstance(value.func, ast.Attribute)
        and value.func.attr in RUNNERS
    ):
        return True
    return any(
        isinstance(call, ast.Call)
        and isinstance(call.func, ast.Name)
        and call.func.id in given
        for call in ast.walk(node)
    )


def _builds_a_loop(function: _Function) -> bool:
    return any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in LOOP_CLASSES
        for node in _own(function.body)
    )


def find_loops(root: Path) -> set[str]:
    """``file::qualified function`` of every loop under ``root`` that reaches a gate."""
    package = _Package(root)
    reaches = {
        key: package.reach(key, function.body)
        for key, function in package.functions.items()
    }
    gated = {key for key, reach in reaches.items() if reach.gate}
    grew = True
    while grew:
        new = {k for k, reach in reaches.items() if reach.functions & gated} - gated
        gated |= new
        grew = bool(new)
    found = set()
    for key, function in package.functions.items():
        if key not in gated and not _builds_a_loop(function):
            continue
        again = key in reaches[key].functions or _builds_a_loop(function)
        for node in _own(function.body):
            body = _repeated(node)
            if not again and body:
                reach = package.reach(key, body)
                again = reach.gate or bool(reach.functions & gated)
        if again:
            found.add("::".join(key))
    return found
