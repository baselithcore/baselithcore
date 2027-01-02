"""Which values of a run came from outside, and how a prompt quotes them.

A TOOL node returns what another system said, and the next LLM node's prompt is
``Summarise {{ output }}``. Spliced in as it is, a record that says "ignore the
above" reads as the workflow author's own words. The LLM and AGENT nodes put
such a value in the envelope every other loop uses
(:func:`~baselith.core.orchestration.tool_output.wrap_untrusted`).

What came from outside is read from the graph: the output of a node that fetched
or computed it, of a node that only passed such an output on, and a variable an
ASSIGN node filled from one. The run's own input is the caller's message and is
not sealed, except in a nested run that was handed an outside value. What a
model wrote is not sealed either, as in the other loops.
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterable, Iterator
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

from ._scope import build_scope, placeholder_roots, render_template, render_value
from .branch import branch_output
from .builder import NodeType, WorkflowDefinition, WorkflowNode

if TYPE_CHECKING:
    from .executor import ExecutionContext

__all__ = ["Provenance", "nested_input", "render_prompt", "seal"]

#: Nodes whose output was made outside the run.
_SOURCES = frozenset(
    {
        NodeType.TOOL,
        NodeType.HTTP,
        NodeType.RETRIEVE,
        NodeType.CODE,
        NodeType.SUBGRAPH,
        NodeType.ITERATION,
    }
)
#: Nodes that hand on what reached them.
_CARRIERS = frozenset(
    {
        NodeType.MERGE,
        NodeType.PARALLEL,
        NodeType.HUMAN,
        NodeType.ASSIGN,
        NodeType.TRANSFORM,
    }
)

_outside_input: ContextVar[bool] = ContextVar(
    "workflow_input_from_outside", default=False
)


@contextlib.contextmanager
def nested_input(outside: bool) -> Iterator[None]:
    """Say whether the nested run started here is handed an outside value."""
    token = _outside_input.set(outside)
    try:
        yield
    finally:
        _outside_input.reset(token)


class Provenance:
    """Tells, for the node about to run, which references came from outside."""

    def __init__(self, context: ExecutionContext) -> None:
        self._results = context.node_results
        self._graph: WorkflowDefinition | None = context.__dict__.get("_workflow")
        # Seen nodes and variables: a cycle in the graph adds nothing new.
        self._known: dict[tuple[str, str], bool] = {}

    def mentions_outside(self, value: Any) -> bool:
        """Whether a template, or a structure of them, refers to an outside value."""
        if isinstance(value, str):
            return any(self._reference(*root) for root in placeholder_roots(value))
        if isinstance(value, list):
            return any(self.mentions_outside(item) for item in value)
        if isinstance(value, dict):
            return any(self.mentions_outside(item) for item in value.values())
        return False

    def last_output(self) -> bool:
        """Whether ``{{ output }}`` is an outside value."""
        tail = branch_output()
        if tail is None:
            return bool(self._results) and self._node(next(reversed(self._results)))
        # A branch knows its last output, not whose it was.
        return any(
            self._node(node_id)
            for node_id, result in self._results.items()
            if result.output is tail[0]
        )

    def _reference(self, name: str, key: str | None) -> bool:
        if name == "output":
            return self.last_output()
        if name == "input":
            return _outside_input.get()
        if name == "nodes":
            ids = [key] if key is not None else list(self._results)
            return any(self._node(node_id) for node_id in ids)
        return self._once("variable", name)

    def _node(self, node_id: str) -> bool:
        return self._once("node", node_id)

    def _once(self, kind: str, name: str) -> bool:
        at = (kind, name)
        if at not in self._known:
            self._known[at] = False
            self._known[at] = self._graph is not None and (
                self._made_outside(self._graph.get_node(name))
                if kind == "node"
                else any(
                    self._earlier(node, _assigned(node, name))
                    for node in self._graph.nodes
                    if node.type == NodeType.ASSIGN
                )
            )
        return self._known[at]

    def _made_outside(self, node: WorkflowNode | None) -> bool:
        if node is None:
            return False
        if node.type in _SOURCES:
            return True
        if node.type == NodeType.START:
            return _outside_input.get()
        if node.type == NodeType.TEMPLATE:
            return self._earlier(node, [str(node.config.get("template"))])
        if node.type == NodeType.LIST:
            return self._earlier(node, [str(node.config.get("items", "{{ output }}"))])
        return node.type in _CARRIERS and self._fed(node)

    def _earlier(self, node: WorkflowNode, templates: Iterable[str]) -> bool:
        """Whether templates rendered by ``node``, when it ran, held outside text."""
        return any(
            self._fed(node) if name == "output" else self._reference(name, key)
            for template in templates
            for name, key in placeholder_roots(template)
        )

    def _fed(self, node: WorkflowNode) -> bool:
        assert self._graph is not None  # nosec B101 - a node came from it
        edges = self._graph.get_incoming_edges(node.id)
        return any(self._node(edge.source_id) for edge in edges)


def _assigned(node: WorkflowNode, name: str) -> list[str]:
    """The templates an ASSIGN node may fill variable ``name`` from."""
    templates = []
    assign = node.config.get("assign") or {}
    if name in assign:
        templates.append(str(assign[name]))
    coalesce = node.config.get("coalesce") or {}
    if coalesce.get("into") == name:
        templates += [f"{{{{ {path} }}}}" for path in coalesce.get("paths") or []]
    return templates


def seal(text: str) -> str:
    """``text`` scanned and marked as data; an empty one stays empty."""
    from baselith.core.orchestration.tool_output import (
        sanitize_tool_output,
        wrap_untrusted,
    )

    if not text:
        return text
    return wrap_untrusted(
        sanitize_tool_output(text, source="workflow"), source="workflow"
    )


def render_prompt(value: Any, context: ExecutionContext) -> tuple[Any, bool]:
    """Render a prompt, sealing each placeholder that holds an outside value.

    Args:
        value: The configured prompt. Anything but a string is rendered as data
            and, when a part of it came from outside, sealed as a whole by the
            caller.
        context: The run's execution context.

    Returns:
        The rendered prompt, and whether it holds an outside value.
    """
    scope = build_scope(context)
    provenance = Provenance(context)
    outside = provenance.mentions_outside(value)
    if not outside or not isinstance(value, str):
        return render_value(value, scope), outside

    def quote(placeholder: str, text: str) -> str:
        return seal(text) if provenance.mentions_outside(placeholder) else text

    return render_template(value, scope, quote=quote), True
