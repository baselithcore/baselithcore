"""Default node handlers for the workflow executor.

Extracted from ``executor.py`` for the module size cap. Handlers that need
the executor (nested execution, agent/tool registries) take it as the first
argument and are bound with ``functools.partial`` at registration time.
"""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable
from functools import partial
from typing import TYPE_CHECKING, Any

from baselith.core.observability.logging import get_logger

from ._untrusted import Provenance, nested_input, seal
from .builder import NodeType, WorkflowDefinition, WorkflowNode
from .conditions import _safe_condition
from .durable import current_node_scope
from .errors import NodeFailedError
from .node_effects import run_effect
from .node_gate import call_context, new_call_record, tool_category

if TYPE_CHECKING:
    from baselith.core.orchestration.governed_call import ToolCallRecord

    from .executor import ExecutionContext, WorkflowExecutor

logger = get_logger(__name__)


def handle_start(node: WorkflowNode, context: ExecutionContext) -> Any:
    """Handle start node."""
    return context.get_variable("input")


def handle_end(node: WorkflowNode, context: ExecutionContext) -> Any:
    """Handle end node."""
    return context.get_last_output()


def handle_transform(node: WorkflowNode, context: ExecutionContext) -> Any:
    """Handle transform node (``config['transform']`` callable or pass-through)."""
    transform_fn = node.config.get("transform")
    input_data = context.get_last_output()
    if callable(transform_fn):
        return transform_fn(input_data)
    return input_data


def handle_condition(node: WorkflowNode, context: ExecutionContext) -> bool:
    """Handle condition node using the safe expression evaluator."""
    expression = node.condition_expression
    if not expression:
        return True
    try:
        output = context.get_last_output()
        local_vars = {
            "output": output,
            "input": context.get_variable("input"),
        }
        local_vars.update(context.variables)
        return _safe_condition(expression, local_vars)
    except Exception as e:
        logger.warning(f"Condition check failed: {e}")
        return False


def handle_merge(node: WorkflowNode, context: ExecutionContext) -> Any:
    """Handle merge node: collect the outputs of its incoming branches."""
    workflow: WorkflowDefinition | None = context.__dict__.get("_workflow")
    if workflow is None:  # pragma: no cover - execute() always sets it
        return context.get_last_output()
    return [
        context.node_results[edge.source_id].output
        for edge in workflow.get_incoming_edges(node.id)
        if edge.source_id in context.node_results
    ]


async def handle_subgraph(
    executor: WorkflowExecutor, node: WorkflowNode, context: ExecutionContext
) -> Any:
    """Handle subgraph node: run the nested workflow to completion.

    The nested run gets its own context and ``max_steps`` budget; its final
    output becomes this node's output, and a failed nested run fails this
    node.

    In durable mode the nested workflow runs under the node visit's child
    scope of the run's checkpoint, so each of its nodes is a recorded step of
    that scope: a subgraph interrupted half-way replays its completed inner
    nodes on resume and re-executes only from the first unfinished one (its
    definition is pinned under the scope, see
    :func:`~baselith.core.workflows.versioning.pin_key`). A HUMAN gate inside
    it pauses the whole run, as it would at the top level.
    """
    from .executor import ExecutionStatus

    sub = node.config.get("workflow")
    if isinstance(sub, dict):
        sub = WorkflowDefinition.from_dict(sub)
    if not isinstance(sub, WorkflowDefinition):
        raise ValueError(
            f"Subgraph node {node.id!r} has no workflow in config['workflow']"
        )
    checkpoint = current_node_scope(context)
    # The nested run inherits the gate: a tool inside a subgraph is no less a
    # tool call than one at the top level.
    with nested_input(Provenance(context).last_output()):
        result = await executor.execute(
            sub,
            initial_input=context.get_last_output(),
            checkpoint=checkpoint,
            gate_context=context.gate_context,
        )
    if result.status != ExecutionStatus.COMPLETED:
        raise NodeFailedError(
            f"Subgraph {sub.name!r} failed: {result.error or result.status}",
            code=result.error_code,
        )
    return result.output


async def handle_agent(
    executor: WorkflowExecutor, node: WorkflowNode, context: ExecutionContext
) -> Any:
    """Handle agent node: run a registered (or inline) agent.

    Resolution order: ``config['agent']`` (an object with ``async
    run(prompt)``, e.g. :class:`baselith.core.agent.Agent`), then ``agent_id`` in the
    executor's ``agents`` registry. The prompt is ``config['prompt']`` with
    ``{input}`` replaced by the last output, or the last output itself. An
    output that came from outside is marked as data.
    """
    agent = node.config.get("agent") or executor._agents.get(node.agent_id or "")
    if agent is None:
        raise ValueError(
            f"Agent node {node.id!r}: no agent registered for "
            f"agent_id={node.agent_id!r} and no config['agent']"
        )
    last = context.get_last_output()
    template = node.config.get("prompt")
    given = str(last or "") if not template else str(last)
    quotes = Provenance(context).last_output() and (
        not template or "{input}" in template
    )
    if quotes:
        given = seal(given)
    prompt = template.replace("{input}", given) if template else given
    if quotes:
        from baselith.core.orchestration.tool_output import (
            UNTRUSTED_OUTPUT_SYSTEM_RULE,
        )

        prompt = f"{UNTRUSTED_OUTPUT_SYSTEM_RULE}\n\n{prompt}"
    checkpoint = current_node_scope(context)
    if checkpoint is not None and _accepts_checkpoint(agent.run):
        # Durable run: the node visit's own scope, so the agent's tool calls
        # (or a crew's tasks) replay when an interrupted node is re-entered.
        result = await agent.run(prompt, checkpoint=checkpoint)
    else:
        result = await agent.run(prompt)
    return getattr(result, "output", result)


def _accepts_checkpoint(run: Any) -> bool:
    """Whether ``run`` takes a ``checkpoint`` keyword (agents, crew adapters)."""
    try:
        params = inspect.signature(run).parameters
    except (TypeError, ValueError):
        return False
    return "checkpoint" in params or any(
        p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
    )


async def _enforce_tool_gate(
    node: WorkflowNode,
    fn: Any,
    context: ExecutionContext,
    args: Any,
    record: ToolCallRecord,
) -> Any:
    """Push one TOOL node call through the single enforcement chokepoint.

    Without ``context.gate_context`` no policy is imposed on a standalone
    executor, but the hooks, the enclosing request's contract, the rate limit
    and the audit trail still see the call. The risk category is the node's
    ``config["category"]``; an undeclared or unrecognised value is
    ``destructive`` - the stance the Agent and ReAct loops take for an
    undeclared tool, never silently waved through. Denials raise and fail the
    node (an ``ApprovalPendingError`` keeps its durable-pause meaning in the
    executor).

    Returns:
        The arguments to call the tool with: ``args`` itself, or the copy a
        pre-hook had redacted.
    """
    # Lazy: ``baselith.core.workflows`` must stay importable without orchestration.
    from baselith.core.orchestration.governed_call import gate_call

    rewritten = await gate_call(
        call_context(context),
        node.tool_id or getattr(fn, "__name__", None) or node.id,
        tool_category(node),
        args=args,
        accepts_rewrite=True,
        record=record,
        required_scope=getattr(fn, "required_scope", None),
    )
    return args if rewritten is None else rewritten


async def handle_tool(
    executor: WorkflowExecutor, node: WorkflowNode, context: ExecutionContext
) -> Any:
    """Handle tool node: call a registered (or inline) callable.

    Resolution order: ``config['fn']``, then ``tool_id`` in the executor's
    ``tools`` registry. Called with the last output - or, when
    ``config['arguments']`` is a mapping, with those (templated) keyword
    arguments; sync and async callables both work.
    """
    fn = node.config.get("fn") or executor._tools.get(node.tool_id or "")
    if fn is None:
        raise ValueError(
            f"Tool node {node.id!r}: no tool registered for "
            f"tool_id={node.tool_id!r} and no config['fn']"
        )
    record = new_call_record()
    arguments = node.config.get("arguments")
    if arguments is None:
        last_output = context.get_last_output()
        run_args = await _enforce_tool_gate(node, fn, context, last_output, record)
        return await _run_tool(node, context, partial(_call_tool, fn, run_args), record)
    # Named arguments (templated against the run scope), for tools that take
    # keyword parameters - the shape plugin tools are registered in.
    from ._scope import build_scope, render_value

    kwargs = render_value(arguments, build_scope(context))
    if not isinstance(kwargs, dict):
        raise ValueError(
            f"Tool node {node.id!r}: config['arguments'] must be a mapping"
        )
    run_kwargs = await _enforce_tool_gate(node, fn, context, kwargs, record)
    if not isinstance(run_kwargs, dict):
        record.abandon("redacted arguments are not a mapping")
        # Never fall back to the unredacted arguments.
        raise PermissionError(
            f"Tool node {node.id!r}: redacted arguments are not a mapping"
        )
    return await _run_tool(node, context, partial(_call_tool, fn, **run_kwargs), record)


async def _run_tool(
    node: WorkflowNode,
    context: ExecutionContext,
    call: Callable[[], Awaitable[Any]],
    record: ToolCallRecord,
) -> Any:
    """Make the node's approved call once per visit (:mod:`.node_effects`).

    ``config['idempotent']`` is the author's word that repeating the call is
    harmless, as ``ToolDefinition.idempotent`` is for a model's tool.

    A tool that answers with a failed ``SkillResult`` fails the node, as one
    that raises does: the next node would read the failure as its data.
    """
    from baselith.core.orchestration.effect_once import reported_failure

    idempotent = node.config.get("idempotent") is True
    result = await record.run(
        partial(
            run_effect,
            node,
            context,
            call,
            tool=node.tool_id or node.id,
            category=tool_category(node),
            idempotent=idempotent,
        ),
        idempotent=idempotent,
        post=True,
    )
    failure = reported_failure(result)
    if failure is not None:
        # What the tool says may quote another system: it goes to the log.
        logger.warning("workflow_tool_failed node=%s: %s", node.id, failure)
        code = getattr(result, "error_code", None) or "unspecified"
        raise NodeFailedError(f"Tool node {node.id!r}: the tool failed ({code})")
    return result


async def _call_tool(fn: Any, *args: Any, **kwargs: Any) -> Any:
    """Call a TOOL node's callable without blocking the event loop.

    A coroutine function is awaited where it is. Anything else may block (an
    HTTP client, a file read, a database driver): it runs on the tool pool, as
    the typed agent's sync tools do, with the caller's tenant and principal,
    and an awaitable it returns (a ``partial`` over a coroutine function) is
    awaited here. Inline, one slow tool stalled every other request of the
    process for its whole duration (251 ms for four 50 ms tools).
    """
    if inspect.iscoroutinefunction(fn):
        return await fn(*args, **kwargs)
    from baselith.core.utils.concurrency import run_tool_call

    result = await run_tool_call(fn, *args, **kwargs)
    return await result if inspect.isawaitable(result) else result


async def handle_human(node: WorkflowNode, context: ExecutionContext) -> Any:
    """Handle a HUMAN approval-gate node — durable pause, fail-closed.

    With a durable checkpoint on the context, a fresh gate persists
    ``awaiting_approval`` and raises ``ApprovalPendingError`` (the same pause
    contract the ReAct autonomy gate uses, so the ``/approvals`` API drives
    both). A recorded approval lets the gate pass the last output through; a
    denial fails the run. Without a checkpoint the gate fails closed — a
    human gate must never silently wave traffic through.
    """
    from baselith.core.orchestration.autonomy import ApprovalPendingError

    category = str(node.config.get("category", "human_gate"))
    checkpoint = context.__dict__.get("_checkpoint")
    if checkpoint is None:
        raise RuntimeError(
            f"HUMAN node {node.id!r} requires durable checkpointing "
            "(execute the workflow with a checkpoint, e.g. via the "
            "orchestrator with ORCHESTRATOR_CHECKPOINT_ENABLED)."
        )
    decision = checkpoint.approval_decision(node.id, category)
    if decision is True:
        return context.get_last_output()
    if decision is False:
        raise RuntimeError(f"HUMAN gate {node.id!r} denied by reviewer")
    from baselith.core.orchestration.checkpoint_approval_match import args_preview

    # The gate holds the value it would pass on; show the reviewer that, not
    # only the node id.
    await checkpoint.await_approval(
        node.id, category, preview=args_preview(context.get_last_output())
    )
    raise ApprovalPendingError(node.id, category, checkpoint.run_id)


def handle_loop(node: WorkflowNode, context: ExecutionContext) -> Any:
    """LOOP nodes fail closed — cycles are modeled with CONDITION edges.

    Before this handler existed, a LOOP node silently passed the last output
    through (the same hole HUMAN nodes had). The executor's iterative
    traversal already runs cycles correctly when a CONDITION edge points back
    to an earlier node, bounded by ``max_steps`` — so LOOP has no distinct
    semantics to implement, and pretending to execute one would hide a
    mis-modeled graph.
    """
    raise RuntimeError(
        f"LOOP node {node.id!r} is not supported: model the cycle with a "
        "CONDITION edge pointing back to an earlier node (bounded by the "
        "executor's max_steps)."
    )


def install_defaults(executor: WorkflowExecutor) -> None:
    """Register the default handler of every node type on ``executor``.

    Handlers that need the executor (registries, ``services``, nested runs)
    are bound to it with ``functools.partial``.
    """
    from . import nodes_ai, nodes_code, nodes_data, nodes_http, nodes_list

    handlers = executor._handlers
    handlers[NodeType.START] = handle_start
    handlers[NodeType.END] = handle_end
    handlers[NodeType.HUMAN] = handle_human
    handlers[NodeType.LOOP] = handle_loop
    handlers[NodeType.TRANSFORM] = handle_transform
    handlers[NodeType.CONDITION] = handle_condition
    handlers[NodeType.MERGE] = handle_merge
    handlers[NodeType.TEMPLATE] = nodes_data.handle_template
    handlers[NodeType.ASSIGN] = nodes_data.handle_assign
    handlers[NodeType.SUBGRAPH] = partial(handle_subgraph, executor)
    handlers[NodeType.AGENT] = partial(handle_agent, executor)
    handlers[NodeType.TOOL] = partial(handle_tool, executor)
    handlers[NodeType.ITERATION] = partial(nodes_data.handle_iteration, executor)
    handlers[NodeType.HTTP] = partial(nodes_http.handle_http, executor)
    handlers[NodeType.LLM] = partial(nodes_ai.handle_llm, executor)
    handlers[NodeType.CLASSIFIER] = partial(nodes_ai.handle_classifier, executor)
    handlers[NodeType.RETRIEVE] = partial(nodes_ai.handle_retrieve, executor)
    handlers[NodeType.LIST] = nodes_list.handle_list
    handlers[NodeType.CODE] = partial(nodes_code.handle_code, executor)


__all__ = [
    "handle_agent",
    "handle_condition",
    "handle_end",
    "handle_human",
    "handle_loop",
    "handle_merge",
    "handle_start",
    "handle_subgraph",
    "handle_tool",
    "handle_transform",
    "install_defaults",
]
