"""
Workflow Executor

Execute workflow definitions step by step.
"""

import asyncio
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum
from typing import Any

from baselith.core.observability.logging import get_logger
from baselith.core.utils.fanout import FanoutHalted, Halt

from .branch import branch_output, in_branch, note_branch_output
from .builder import NodeType, WorkflowDefinition, WorkflowEdge, WorkflowNode
from .conditions import (  # noqa: F401  (re-export: tests and callers import from here)
    _ast_interpret,
    _safe_condition,
)
from .durable import run_durable_node
from .versioning import VersionMismatchError, pin_run_definition

logger = get_logger(__name__)


class ExecutionStatus(str, Enum):
    """Status of workflow execution."""

    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


@dataclass
class NodeResult:
    """Result of executing a single node."""

    node_id: str
    status: ExecutionStatus
    output: Any = None
    error: str | None = None
    duration_ms: float = 0.0


@dataclass
class ExecutionContext:
    """Context passed through workflow execution."""

    workflow_id: str
    variables: dict[str, Any] = field(default_factory=dict)
    node_results: dict[str, NodeResult] = field(default_factory=dict)

    started_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    #: Orchestration context (contract validator, autonomy policy, loop budget,
    #: tool hooks...) that TOOL nodes (and, opt-in, HTTP writes and CODE nodes)
    #: push their calls through. ``None`` runs the graph ungated, as a
    #: standalone executor always did.
    gate_context: Mapping[str, Any] | None = field(default=None, repr=False)

    def set_variable(self, name: str, value: Any) -> None:
        """Set a context variable."""
        self.variables[name] = value

    def get_variable(self, name: str, default: Any = None) -> Any:
        """Get a context variable."""
        return self.variables.get(name, default)

    def get_last_output(self) -> Any:
        """Get the output of the last executed node.

        Inside a concurrent branch of a durable run
        (``ORCHESTRATOR_DURABLE_PARALLEL``) that is the last node *of that
        branch*, seeded with the PARALLEL node's output.
        """
        tail = branch_output()
        if tail is not None:
            return tail[0]
        if not self.node_results:
            return None
        last_result = list(self.node_results.values())[-1]
        return last_result.output


@dataclass
class WorkflowResult:
    """Result of complete workflow execution."""

    workflow_id: str
    status: ExecutionStatus
    output: Any = None
    error: str | None = None
    node_results: dict[str, NodeResult] = field(default_factory=dict)
    started_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    completed_at: datetime | None = None

    @property
    def duration_ms(self) -> float:
        """Calculate total execution duration."""
        if self.completed_at:
            return (self.completed_at - self.started_at).total_seconds() * 1000
        return 0.0


# Type for node handlers
NodeHandler = Callable[[WorkflowNode, ExecutionContext], Any]


class WorkflowExecutor:
    """
    Execute workflow definitions.

    Handles node traversal, condition evaluation, parallel execution,
    per-node retry (``WorkflowNode.retries`` / ``retry_backoff``) and cyclic
    graphs. Traversal is **iterative**, so a cycle (e.g. a
    generate → evaluate → refine loop closed by a CONDITION edge back to an
    earlier node) executes correctly instead of recursing without bound; the
    ``max_steps`` budget makes a loop that never converges terminate as a
    failed run rather than hanging.
    """

    def __init__(
        self,
        max_steps: int = 1000,
        agents: dict[str, Any] | None = None,
        tools: dict[str, Callable[..., Any]] | None = None,
        services: dict[str, Any] | None = None,
    ):
        """Initialize executor.

        Args:
            max_steps: Hard cap on total node executions per run (cycle
                guard). Revisits count; crossing the cap fails the run.
            agents: Registry resolving AGENT nodes' ``agent_id`` to an agent
                object exposing ``async run(prompt)`` (e.g.
                :class:`baselith.core.agent.Agent`).
            tools: Registry resolving TOOL nodes' ``tool_id`` to a callable
                (sync or async) invoked with the last output.
            services: Collaborators of the model and I/O nodes, all optional:
                ``llm`` (an LLM service), ``retriever`` (async callable
                ``(query, top_k=, collection=) -> list[dict]``),
                ``http_credentials`` (``{name: {header: value}}`` for HTTP
                nodes) and ``http_client`` (an ``httpx.AsyncClient``). Each
                falls back to the framework default when absent.
        """
        self.max_steps = max_steps
        self._agents = agents or {}
        self._tools = tools or {}
        self._services = services or {}
        self._handlers: dict[NodeType, NodeHandler] = {}
        self._setup_default_handlers()

    def _setup_default_handlers(self) -> None:
        """Setup default node type handlers (bodies in ``node_handlers``)."""
        from . import node_handlers

        node_handlers.install_defaults(self)

    def register_handler(self, node_type: NodeType, handler: NodeHandler) -> None:
        """
        Register a custom handler for a node type.

        Args:
            node_type: The node type to handle
            handler: Async function that processes the node
        """
        self._handlers[node_type] = handler

    async def execute(
        self,
        workflow: WorkflowDefinition,
        initial_input: Any = None,
        checkpoint: Any = None,
        gate_context: Mapping[str, Any] | None = None,
    ) -> WorkflowResult:
        """
        Execute a workflow.

        Args:
            workflow: The workflow to execute
            initial_input: Initial input data
            checkpoint: Optional
                :class:`~baselith.core.orchestration.checkpoint.CheckpointManager`.
                When given, every node execution is recorded through
                ``run_step`` under a deterministic replay key, so a resumed
                run replays completed nodes' outputs instead of re-executing
                them. Durable runs require node outputs to be
                JSON-serializable for the persistent store, and execute
                PARALLEL branches in sequence unless
                ``ORCHESTRATOR_DURABLE_PARALLEL`` is on (see
                :mod:`baselith.core.workflows.parallel`).
            gate_context: Optional orchestration context. When given, every
                TOOL node call goes through
                :func:`~baselith.core.orchestration.enforcement.enforce_tool_invocation`
                (agent contract, plugin capability, autonomy approval,
                tool-call budget, rate limit, hooks, audit) like the Agent and
                ReAct loops. A node declares its risk with
                ``config["category"]``; an undeclared or unknown category is
                treated as ``destructive``. With ``WORKFLOWS_AUTONOMY_LEVEL``
                set, HTTP writes and CODE nodes pass it too (``node_gate``).

        Returns:
            WorkflowResult with execution details
        """
        # Validate first
        errors = workflow.validate()
        if errors:
            return WorkflowResult(
                workflow_id=workflow.id,
                status=ExecutionStatus.FAILED,
                error=f"Validation failed: {errors[0]}",
            )

        # A durable run outlives the deployment that started it. Pin the
        # definition to the run so a resume cannot replay recorded outputs
        # into a graph that has since been edited.
        try:
            pin_run_definition(workflow, checkpoint)
        except VersionMismatchError as exc:
            logger.error(str(exc))
            return WorkflowResult(
                workflow_id=workflow.id,
                status=ExecutionStatus.FAILED,
                error=str(exc),
            )

        # Create execution context
        context = ExecutionContext(workflow_id=workflow.id, gate_context=gate_context)
        context.set_variable("input", initial_input)
        # Workflow reference for handlers that need the graph (e.g. MERGE
        # collecting its incoming branches). Private attr, same pattern as
        # the _steps_taken counter.
        context.__dict__["_workflow"] = workflow
        if checkpoint is not None:
            context.__dict__["_checkpoint"] = checkpoint

        result = WorkflowResult(
            workflow_id=workflow.id,
            status=ExecutionStatus.RUNNING,
            started_at=datetime.now(UTC),
        )

        # Lazy: baselith.core.workflows must stay importable without orchestration.
        from baselith.core.orchestration.autonomy import ApprovalPendingError

        try:
            # Find start node
            start_node = workflow.get_start_node()
            if not start_node:
                raise ValueError("No start node found")

            # Execute from start
            await self._run_chain(workflow, start_node, context)

            # Success
            result.status = ExecutionStatus.COMPLETED
            result.output = context.get_last_output()
            result.node_results = context.node_results

        except ApprovalPendingError:
            # Durable human-in-the-loop pause from a HUMAN gate — not a
            # failure. Propagate so the orchestrator surfaces the
            # awaiting-approval response with the run id.
            raise
        except Exception as e:
            logger.error(f"Workflow execution failed: {e}", exc_info=True)
            result.status = ExecutionStatus.FAILED
            result.error = str(e)
            result.node_results = context.node_results

        result.completed_at = datetime.now(UTC)
        return result

    async def _run_chain(
        self,
        workflow: WorkflowDefinition,
        node: WorkflowNode | None,
        context: ExecutionContext,
        halt_before_merge: bool = False,
        halt: Halt | None = None,
    ) -> WorkflowNode | None:
        """Run a chain of nodes iteratively from *node* until END or no edge.

        Iterative (no recursion along the path) so cycles execute correctly;
        only PARALLEL fan-out awaits sub-chains. Every node execution counts
        against ``max_steps``.

        With ``halt_before_merge`` (parallel branches) the chain stops
        *before* executing a MERGE node and returns it, so the fan-in node
        runs exactly once — after all branches have completed — instead of
        once per branch (or, as before this flag existed, never).

        ``halt`` is the flag of the fan-out this chain is a branch of: once it
        is set (another branch is waiting for an approval) the chain stops
        *between* nodes, never inside one.
        """
        while node is not None:
            if halt_before_merge and node.type == NodeType.MERGE:
                return node
            if halt is not None and halt.is_set():
                raise FanoutHalted

            output = await self._execute_single_node(node, context)

            if node.type == NodeType.END:
                return None

            outgoing_edges = workflow.get_outgoing_edges(node.id)

            if node.type == NodeType.CONDITION:
                edge = self._pick_condition_edge(output, outgoing_edges)
                node = workflow.get_node(edge.target_id) if edge else None
            elif node.type == NodeType.CLASSIFIER:
                from .nodes_ai import pick_class_edge

                node = workflow.get_node(
                    pick_class_edge(output, outgoing_edges).target_id
                )
            elif node.type == NodeType.PARALLEL:
                # Fan-out: each branch is its own iterative chain; continue
                # from the convergence MERGE node (None when branches ran to
                # END on their own).
                node = await self._execute_parallel(
                    workflow, outgoing_edges, context, halt
                )
            else:
                node = (
                    workflow.get_node(outgoing_edges[0].target_id)
                    if outgoing_edges
                    else None
                )
        return None

    async def _execute_single_node(
        self,
        node: WorkflowNode,
        context: ExecutionContext,
    ) -> Any:
        """Execute one node (with retry/backoff) and record its result.

        Raises after exhausting ``node.retries`` extra attempts; timeouts are
        not retried (a node that hit its deadline will likely hit it again).
        """
        steps = context.__dict__.get("_steps_taken", 0) + 1
        context.__dict__["_steps_taken"] = steps
        if steps > self.max_steps:
            raise RuntimeError(
                f"Workflow exceeded max_steps={self.max_steps} — "
                "likely a cycle that never converges."
            )

        start_time = time.perf_counter()
        handler = self._handlers.get(node.type)
        output = None
        error = None
        status = ExecutionStatus.COMPLETED

        try:
            if handler:
                checkpoint = context.__dict__.get("_checkpoint")
                if checkpoint is not None:
                    # Durable mode: the whole attempt sequence (timeout +
                    # retries) is one recorded step, so a resumed run replays
                    # the node's final output without re-executing it. One
                    # run_step per node visit: the n-th visit of a node is its
                    # n-th occurrence, however many retries the run needed.
                    output = await run_durable_node(
                        self, checkpoint, handler, node, context
                    )
                else:
                    output = await self._run_node_attempts(handler, node, context)
            else:
                # Default: pass through
                output = context.get_last_output()
                logger.warning(f"No handler for node type: {node.type}")

        except Exception as e:
            from baselith.core.orchestration.autonomy import ApprovalPendingError

            if isinstance(e, ApprovalPendingError):
                # Durable pause, not a node failure: no FAILED record, the
                # typed exception must reach the orchestrator intact.
                raise
            error = str(e)
            status = ExecutionStatus.FAILED

        duration = (time.perf_counter() - start_time) * 1000
        # Re-insert on revisit (cycles) so get_last_output tracks execution
        # order, not first-visit order.
        context.node_results.pop(node.id, None)
        context.node_results[node.id] = NodeResult(
            node_id=node.id,
            status=status,
            output=output,
            error=error,
            duration_ms=duration,
        )
        if in_branch():
            note_branch_output(output)

        if status == ExecutionStatus.FAILED:
            raise Exception(error)
        return output

    async def _run_node_attempts(
        self, handler: NodeHandler, node: WorkflowNode, context: ExecutionContext
    ) -> Any:
        """Run one node's handler with its timeout and retry/backoff policy.

        Extracted from :meth:`_execute_single_node` so durable mode can wrap
        the whole attempt sequence in a single checkpoint step. Timeouts are
        not retried (a node that hit its deadline will likely hit it again).
        """
        for attempt in range(max(0, node.retries) + 1):
            try:
                if node.timeout:
                    try:
                        return await asyncio.wait_for(
                            self._invoke_handler(handler, node, context),
                            timeout=node.timeout,
                        )
                    except TimeoutError as err:
                        raise TimeoutError(
                            f"Node execution timed out after {node.timeout}s"
                        ) from err
                return await self._invoke_handler(handler, node, context)
            except TimeoutError:
                raise
            except Exception as exc:
                from baselith.core.orchestration.autonomy import ApprovalPendingError
                from baselith.core.orchestration.idempotency import ToolCallInFlight

                if isinstance(exc, ApprovalPendingError | ToolCallInFlight):
                    raise  # a durable pause, or an effect nobody may repeat
                if attempt >= max(0, node.retries):
                    raise
                delay = node.retry_backoff * (2**attempt)
                logger.warning(
                    "workflow_node_retry node=%s attempt=%d/%d in %.1fs: %s",
                    node.id,
                    attempt + 1,
                    node.retries + 1,
                    delay,
                    exc,
                )
                await asyncio.sleep(delay)
        raise RuntimeError("unreachable: every attempt path returns or raises")

    def _pick_condition_edge(
        self,
        condition_result: Any,
        edges: list[WorkflowEdge],
    ) -> WorkflowEdge | None:
        """Pick the correct edge based on condition result."""
        for edge in edges:
            if edge.condition_label == "true" and condition_result:
                return edge
            if edge.condition_label == "false" and not condition_result:
                return edge
        # Default: first edge
        return edges[0] if edges else None

    async def _execute_parallel(
        self,
        workflow: WorkflowDefinition,
        edges: list[WorkflowEdge],
        context: ExecutionContext,
        halt: Halt | None = None,
    ) -> WorkflowNode | None:
        """Execute branches; return their convergence MERGE node.

        Body in :func:`baselith.core.workflows.parallel.execute_parallel`
        (module size cap): how the branches are run — overlapped, or one after
        the other in a durable run — and why.
        """
        from .parallel import execute_parallel

        return await execute_parallel(self, workflow, edges, context, halt)

    async def _invoke_handler(
        self, handler: NodeHandler, node: WorkflowNode, context: ExecutionContext
    ) -> Any:
        """Invoke handler handling both sync and async."""
        result = handler(node, context)
        if asyncio.iscoroutine(result):
            return await result
        return result
