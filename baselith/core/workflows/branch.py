"""Concurrent PARALLEL branches of a durable run (``ORCHESTRATOR_DURABLE_PARALLEL``).

A durable run used to execute the branches of a PARALLEL node one after the
other. With the setting on they overlap, and three things that were
properties of "one thing at a time" have to be stated instead:

* **What a branch reads.** ``ExecutionContext.get_last_output()`` is the
  output of the node that finished last. Run in sequence, the first node of
  the second branch read the *last node of the first branch*; overlapped, it
  would read whichever branch happened to finish first. A concurrent branch
  therefore carries its own tail, seeded with the PARALLEL node's output (what
  every branch sees when a non-durable run overlaps them) and advanced by its
  own nodes only.
* **Which step a node is.** A node visit is recorded under
  ``(workflow:<node id>, occurrence)``; the n-th visit of a node is its n-th
  occurrence. That stays deterministic only while no two overlapping chains can
  visit the same node, so branches overlap only when they provably share none
  (:func:`branches_are_disjoint`); otherwise the fan-out runs in sequence, as
  before.
* **Where a node's scope lives.** The scope a node visit hands to its agent or
  nested workflow was kept in one slot of the context; overlapped, one
  branch's scope would be read by another. It is a per-task value now
  (:mod:`baselith.core.workflows.durable`).
"""

from __future__ import annotations

from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

from .builder import NodeType

if TYPE_CHECKING:
    from .builder import WorkflowDefinition, WorkflowNode

__all__ = [
    "MAX_PARALLEL_BRANCHES",
    "branch_output",
    "branches_are_disjoint",
    "enter_branch",
    "in_branch",
    "note_branch_output",
]

#: Branches of one PARALLEL node running at once in a durable run; the ceiling
#: the typed agent and the ReAct loop already apply to one turn's tool calls.
MAX_PARALLEL_BRANCHES = 8

#: ``(output,)`` of the last node of the running concurrent branch, or ``None``
#: outside one. A tuple, so an output of ``None`` is distinguishable from "no
#: branch".
_TAIL: ContextVar[tuple[Any] | None] = ContextVar("workflow_branch_tail", default=None)


def enter_branch(initial_output: Any) -> None:
    """Make the running task a concurrent branch whose input is ``initial_output``."""
    _TAIL.set((initial_output,))


def in_branch() -> bool:
    """Whether the running task is a concurrent branch."""
    return _TAIL.get() is not None


def branch_output() -> tuple[Any] | None:
    """``(output,)`` of the running branch's last node; ``None`` outside a branch."""
    return _TAIL.get()


def note_branch_output(output: Any) -> None:
    """Record ``output`` as the running branch's last node's (a no-op outside one)."""
    if _TAIL.get() is not None:
        _TAIL.set((output,))


def branches_are_disjoint(
    workflow: WorkflowDefinition, starts: list[WorkflowNode]
) -> bool:
    """Whether no node can be visited by two of the branches.

    Each branch is walked along every outgoing edge (a CONDITION may take
    either) and stops before a MERGE, which is where a branch halts and the
    fan-in runs once.

    Args:
        workflow: The definition being run.
        starts: The first node of each branch.

    Returns:
        ``True`` when the branches' node sets are pairwise disjoint.
    """
    owner: dict[str, int] = {}
    for index, start in enumerate(starts):
        pending = [start]
        walked: set[str] = set()
        while pending:
            node = pending.pop()
            if node.id in walked or node.type == NodeType.MERGE:
                continue
            walked.add(node.id)
            for edge in workflow.get_outgoing_edges(node.id):
                target = workflow.get_node(edge.target_id)
                if target is not None:
                    pending.append(target)
        for node_id in walked:
            if owner.setdefault(node_id, index) != index:
                return False
    return True
