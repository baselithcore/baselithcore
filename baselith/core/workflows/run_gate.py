"""The approval policy a catalog workflow run carries.

A catalog run (HTTP router, signed trigger, scheduler, MCP tool) used to hand
the executor no gate context, so a TOOL node, an HTTP write or a CODE node ran
under no policy, however the deployment had set the orchestrator's autonomy
level for the same actions. ``WORKFLOWS_AUTONOMY_LEVEL`` turns the policy on,
and this module builds what the run then carries:

* the **policy** at that level;
* the **approval channel**: the run's durable checkpoint, the same one the
  orchestrator pauses on. A node that needs approval parks the run
  ``awaiting_approval`` (it shows up in ``/approvals``), and
  :meth:`~baselith.core.workflows.runtime.WorkflowRuntime.resume` carries on once a
  reviewer has decided. With no checkpoint store there is no channel, and the
  node fails with that message instead of running;
* the run's identity (``run_id``, ``tenant_id``, an ``agent_id`` naming the
  workflow) for the hook events, the audit trail and the approval request.

Unset (the default) nothing here does anything and a run is exactly what it was,
unless the run policy caps the level (the ``enterprise-secure`` profile): its level
then holds, and the run is given the same channel to ask on.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from baselith.core.observability.logging import get_logger

from .builder import NodeType, WorkflowDefinition
from .node_gate import node_category

if TYPE_CHECKING:
    from baselith.core.config.workflows import WorkflowsConfig
    from baselith.core.orchestration.autonomy import AutonomyLevel, AutonomyPolicy

logger = get_logger(__name__)

__all__ = ["autonomy_level", "gate_needs_checkpoint", "run_gate_kwargs"]

#: Deepest nesting of subgraphs and iterations looked into.
_MAX_DEPTH = 5

#: Unrecognised settings already reported (once each, not once per run).
_REPORTED_UNKNOWN: set[str] = set()


def autonomy_level(config: WorkflowsConfig) -> AutonomyLevel | None:
    """The configured level, or ``None`` when approval is not enabled.

    An unrecognised value is ``SUPERVISED``, never "off": a typo in a security
    setting must not switch the control it names off.
    """
    from baselith.core.orchestration.autonomy import AutonomyLevel

    raw = config.autonomy_level.strip()
    if not raw:
        return None
    try:
        return AutonomyLevel[raw.upper()]
    except KeyError:
        if raw not in _REPORTED_UNKNOWN:
            _REPORTED_UNKNOWN.add(raw)
            logger.error(
                "workflows_autonomy_level_unknown value=%r: expected supervised | "
                "semi_autonomous | fully_autonomous; running as supervised",
                raw,
            )
        return AutonomyLevel.SUPERVISED


def _approval_policy(config: WorkflowsConfig) -> AutonomyPolicy | None:
    """The configured level under the run policy's, or the one of the two there is."""
    from baselith.core.orchestration.autonomy import AutonomyPolicy
    from baselith.core.orchestration.run_policy_scope import narrow_autonomy

    level = autonomy_level(config)
    return narrow_autonomy(
        None if level is None else AutonomyPolicy(level=level), source="workflows"
    )


def _categories(workflow: WorkflowDefinition, depth: int = 0) -> set[str]:
    """Every category a node of ``workflow`` (or a nested one) is gated under."""
    found: set[str] = set()
    for node in workflow.nodes:
        category = node_category(node)
        if category is not None:
            found.add(category)
        nested = node.config.get("workflow")
        if depth < _MAX_DEPTH and node.type in (NodeType.SUBGRAPH, NodeType.ITERATION):
            sub = (
                WorkflowDefinition.from_dict(nested)
                if isinstance(nested, dict)
                else nested
            )
            if isinstance(sub, WorkflowDefinition):
                found |= _categories(sub, depth + 1)
    return found


def gate_needs_checkpoint(
    config: WorkflowsConfig, workflow: WorkflowDefinition
) -> bool:
    """Whether a run of ``workflow`` could be held for approval.

    Only then does it need a durable checkpoint to pause on; a workflow whose
    nodes the level never holds, or one with approval off, runs as it always
    did.
    """
    policy = _approval_policy(config)
    if policy is None:
        return False
    return any(policy.requires_approval(c) for c in _categories(workflow))


def run_gate_kwargs(
    config: WorkflowsConfig,
    workflow: WorkflowDefinition,
    run_id: str,
    checkpoint: Any | None,
) -> dict[str, Any]:
    """Keyword arguments for ``WorkflowExecutor.execute``: the run's gate, or none.

    Empty while nothing asks for approval, so the executor is called
    exactly as before (a duck-typed executor that predates ``gate_context``
    keeps working).

    Args:
        config: The workflows configuration.
        workflow: The workflow being run.
        run_id: The run's id.
        checkpoint: The run's checkpoint manager, when it has one.

    Returns:
        ``{}`` or ``{"gate_context": {...}}``.
    """
    policy = _approval_policy(config)
    if policy is None:
        return {}
    from baselith.core.orchestration.hook_identity import ambient_tenant

    gate: dict[str, Any] = {
        "autonomy_policy": policy,
        # Always present: the chokepoint treats an empty context as "no gate".
        "tenant_id": ambient_tenant(),
        "run_id": run_id,
        "agent_id": f"workflow:{workflow.id}",
    }
    if checkpoint is not None:
        gate["checkpoint"] = checkpoint
    return {"gate_context": gate}
