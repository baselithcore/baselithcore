"""
Parallel Tool Execution.

Implements the LLMCompiler pattern for executing independent tool calls
concurrently to reduce end-to-end latency.
"""

import asyncio
import time
from collections.abc import Callable
from typing import Any

from baselith.core.observability.logging import get_logger
from baselith.core.orchestration._categories import UNDECLARED_DESTRUCTIVE
from baselith.core.orchestration.effect_once import effect_once, reported_failure
from baselith.core.orchestration.governed_call import (
    NOT_MADE,
    ToolCallRecord,
    gate_call,
    outcome_of_error,
)
from baselith.core.orchestration.hook_identity import ambient_tenant
from baselith.core.orchestration.parallel_types import (
    ExecutionPlan,
    ToolCall,
    ToolResult,
    ToolStatus,
)
from baselith.core.orchestration.tool_effects import OUTCOME_UNKNOWN_NOTE
from baselith.core.orchestration.tool_output import (
    sanitize_tool_output,
    truncate_tool_output,
)
from baselith.core.utils.fanout import Halt

logger = get_logger(__name__)

__all__ = [
    "ExecutionPlan",
    "ParallelToolExecutor",
    "ToolCall",
    "ToolResult",
    "ToolStatus",
]


class ParallelToolExecutor:
    """
    Execute independent tool calls in parallel.

    Implements the LLMCompiler pattern:
    1. Analyze tool call dependencies
    2. Group independent calls for parallel execution
    3. Execute groups sequentially, calls within groups in parallel

    Example:
        >>> executor = ParallelToolExecutor()
        >>> executor.register_tool("search", search_fn)
        >>> executor.register_tool("fetch", fetch_fn)
        >>> calls = [ToolCall(tool_name="search", ...), ToolCall(tool_name="fetch", ...)]
        >>> results = await executor.execute_parallel(calls)
    """

    def __init__(
        self,
        max_parallel: int = 5,
        default_timeout: float = 30.0,
        autonomy_policy: Any | None = None,
        human_intervention: Any | None = None,
        loop_budget: Any | None = None,
        contract_validator: Any | None = None,
        tool_hooks: Any | None = None,
        *,
        agent_id: str | None = None,
        run_id: str | None = None,
    ):
        """
        Initialize parallel executor.

        Args:
            max_parallel: Maximum concurrent tool executions
            default_timeout: Default timeout for tool calls
            autonomy_policy: Optional ``AutonomyPolicy``. When set, tools whose
                registered category requires approval at the policy's level are
                gated through ``enforce_approval`` before execution
                (fail-closed when no ``human_intervention`` channel exists).
            human_intervention: Optional ``baselith.core.human.HumanIntervention``-like
                approval channel consulted by the gate.
            loop_budget: Optional ``baselith.core.orchestration.limits.LoopBudget``. When
                set, each executed tool call is recorded against the per-request
                tool-call cap; exceeding it aborts further calls (fail-closed).
                ``None`` counts against the running request's budget, if any.
            contract_validator: Optional
                ``baselith.core.orchestration.contract.ContractValidator``. When set, a
                tool absent from ``allowed_tools`` or listed in ``must_not`` is
                rejected before execution. ``None`` uses the running
                request's contract, if any.
            tool_hooks: Optional
                ``baselith.core.orchestration.hooks.ToolHookRegistry`` whose
                ``pre`` hooks may veto a call (it is then skipped) and whose
                ``post`` hooks observe every finished call. ``None`` uses the
                running request's registry, else the process-wide one (a no-op
                when empty).
            agent_id: The calling agent, put on both hook phases; defaults to
                the name ``contract_validator`` declares, else ``None``.
            run_id: The run-level id the calls belong to, on both phases.
        """
        self.max_parallel = max_parallel
        self.default_timeout = default_timeout
        if autonomy_policy is None:
            from baselith.core.orchestration.autonomy import AutonomyPolicy

            # Fail-closed: an executor constructed without a policy runs
            # SUPERVISED (side-effect categories require approval).
            autonomy_policy = AutonomyPolicy()
        self.autonomy_policy = autonomy_policy
        self.human_intervention = human_intervention
        self.loop_budget = loop_budget
        self.contract_validator = contract_validator
        self.tool_hooks = tool_hooks
        from baselith.core.orchestration.hook_identity import declared_agent_name

        self.agent_id = agent_id or declared_agent_name(contract_validator)
        self.run_id = run_id
        self._tools: dict[str, Callable] = {}
        self._tool_categories: dict[str, str] = {}
        self._tool_scopes: dict[str, str | None] = {}
        # Lazy-init: ``asyncio.Semaphore`` binds to the loop active at
        # construction. Defer creation until first use so the executor can be
        # constructed at module import or shared across loops in tests.
        self._semaphore: asyncio.Semaphore | None = None

    def _get_semaphore(self) -> asyncio.Semaphore:
        if self._semaphore is None:
            self._semaphore = asyncio.Semaphore(self.max_parallel)
        return self._semaphore

    def register_tool(
        self,
        name: str,
        handler: Callable,
        category: str = UNDECLARED_DESTRUCTIVE,
        required_scope: str | None = None,
    ) -> None:
        """
        Register a tool handler.

        Args:
            name: Tool name
            handler: Async callable that executes the tool
            category: Autonomy category (read_only | mutating | destructive |
                external_side_effect) consulted by the approval gate when an
                ``autonomy_policy`` is configured. Defaults to the most
                *restrictive* category (``destructive``) so an omitted category
                fails safe — an undeclared tool is gated, never silently waved
                through. Declare ``read_only`` explicitly for side-effect-free
                tools.
            required_scope: The scope a delegation needs to run the tool.
        """
        self._tools[name] = handler
        self._tool_categories[name] = category
        self._tool_scopes[name] = required_scope

    def analyze_dependencies(self, calls: list[ToolCall]) -> ExecutionPlan:
        """
        Deconstruct tool calls into an optimal parallel execution plan.

        Analyzes the dependency graph of tool invocations to identify
        groups of calls that can be safely run concurrently without
        violating ordering constraints.

        Args:
            calls: A collection of tool call requests, potentially with
                   cross-dependencies.

        Returns:
            ExecutionPlan: A structured plan containing sequential groups
                          of parallel tool-call IDs.
        """
        if not calls:
            return ExecutionPlan(calls=[], parallel_groups=[])

        # Build dependency graph
        call_map = {c.id: c for c in calls}
        completed: set[str] = set()
        groups: list[list[str]] = []

        remaining = set(call_map.keys())

        while remaining:
            # Find calls with satisfied dependencies
            ready = []
            for call_id in remaining:
                call = call_map[call_id]
                deps_satisfied = all(d in completed for d in call.dependencies)
                if deps_satisfied:
                    ready.append(call_id)

            if not ready:
                # Circular dependency or invalid deps - force progress
                ready = [next(iter(remaining))]
                logger.warning(
                    f"Forcing execution of {ready[0]} due to unresolved deps"
                )

            groups.append(ready)
            for call_id in ready:
                completed.add(call_id)
                remaining.discard(call_id)

        # Calculate parallelization factor
        sequential_count = len(calls)
        parallel_count = len(groups)
        factor = sequential_count / parallel_count if parallel_count > 0 else 1.0

        return ExecutionPlan(
            calls=calls,
            parallel_groups=groups,
            parallelization_factor=factor,
        )

    async def execute_parallel(
        self,
        calls: list[ToolCall],
    ) -> list[ToolResult]:
        """
        High-concurrency dispatcher for tool execution.

        Generates an execution plan and iteratively dispatches parallel
        groups to the event loop. Uses an internal semaphore to bound
        global concurrency.

        Args:
            calls: Detailed list of tool calls to satisfy.

        Returns:
            List[ToolResult]: Results mapped back to the original call
                             order, including success/failure telemetry.

        Raises:
            Exception: What pauses or ends the run (a pending approval, a spent
                budget, a lost lease, an administrator's stop). Calls under way
                finish first; no later one starts.
        """
        from baselith.core.orchestration.checkpoint_scope import enclosing_unit
        from baselith.core.orchestration.durable_fanout import restore_pause
        from baselith.core.orchestration.run_failure import steers_run

        plan = self.analyze_dependencies(calls)
        results_map: dict[str, ToolResult] = {}

        # Index calls by id once so per-group lookup is O(group) instead of
        # rescanning the full call list for every parallel group (O(G*N)).
        call_map = {c.id: c for c in calls}
        unit = enclosing_unit()
        scope = unit.scope("parallel_tools") if unit is not None else None
        halt = Halt()

        for group in plan.parallel_groups:
            # Execute group in parallel
            group_calls = [call_map[cid] for cid in group]
            group_results = await asyncio.gather(
                *[self._execute_single(c, scope, halt) for c in group_calls],
                return_exceptions=True,
            )
            steering = [
                r for r in group_results if isinstance(r, Exception) and steers_run(r)
            ]
            if steering:
                await restore_pause(scope)
                raise steering[0]

            # Process results
            for call, result in zip(group_calls, group_results, strict=True):
                if isinstance(result, BaseException):
                    results_map[call.id] = ToolResult(
                        call_id=call.id,
                        tool_name=call.tool_name,
                        success=False,
                        error=str(result),
                    )
                else:
                    results_map[call.id] = result

        # Return in original order
        return [results_map[c.id] for c in calls if c.id in results_map]

    async def _execute_single(
        self, call: ToolCall, scope: Any | None, halt: Halt
    ) -> ToolResult:
        """
        Execute a single tool call within a concurrency-guarded scope.

        Manages registration lookup, parameter injection, error handling,
        and execution timing logic.

        Args:
            call: The tool invocation request.
            scope: The batch's checkpoint scope, to record its effects in.
            halt: Set once the run has to pause or end.

        Returns:
            ToolResult: Enriched metadata about the call's outcome.
        """
        from baselith.core.orchestration.run_failure import steers_run

        start = time.perf_counter()
        call.status = ToolStatus.RUNNING

        # The gates below (lookup, contract, autonomy approval, budget) run
        # OUTSIDE the concurrency semaphore on purpose: the autonomy gate can
        # block on a human decision (enforce_approval waits on the intervention
        # channel with a configurable timeout). Holding a slot across that would
        # let max_parallel pending approvals stall every other tool call of the
        # request — a practical deadlock in SUPERVISED mode. Only the actual
        # tool execution, which is what concurrency is meant to bound, acquires
        # the slot.
        handler = self._tools.get(call.tool_name)
        if not handler:
            call.status = ToolStatus.FAILED
            return ToolResult(
                call_id=call.id,
                tool_name=call.tool_name,
                success=False,
                error=f"Unknown tool: {call.tool_name}",
            )

        # One chokepoint for every control -- agent contract, plugin capability,
        # autonomy approval, tool-call budget, rate limit, veto-capable
        # pre-hooks and the audit trail -- the same call the Agent and ReAct
        # loops make. This used to re-implement three of them by hand and skip
        # the rest. A denial skips the call (fail-closed); only what pauses or
        # ends the whole run is raised.
        category = self._tool_categories.get(call.tool_name, UNDECLARED_DESTRUCTIVE)
        context = self._gate_context()
        record = ToolCallRecord()
        try:
            rewritten = await gate_call(
                context,
                call.tool_name,
                category,
                args=call.parameters,
                accepts_rewrite=True,
                record=record,
                required_scope=self._tool_scopes.get(call.tool_name),
            )
            if rewritten is not None and not isinstance(rewritten, dict):
                # Never fall back to the unredacted arguments.
                record.abandon("redacted arguments are not a mapping")
                raise PermissionError("redacted arguments are not a mapping")
        except Exception as e:
            call.status = ToolStatus.SKIPPED
            if steers_run(e):
                halt.set()
                raise
            logger.warning(
                "tool_blocked_by_gate",
                tool_name=call.tool_name,
                reason=str(e),
            )
            return self._failed(call, str(e))

        # A pre-hook's redaction changes what the tool receives, never the
        # call record: ``call.parameters`` stays what was asked for.
        run_parameters = rewritten if rewritten is not None else call.parameters
        loop_budget = context["loop_budget"]
        # The place of this call among the batch's identical ones: drawn before
        # the slot is waited for, so a resumed batch draws the same one.
        occurrence = (
            scope.next_occurrence(call.tool_name, call.parameters)
            if scope is not None
            else 0
        )

        async def run() -> Any:
            timeout = call.timeout_seconds or self.default_timeout
            # Clamp to the request's remaining wall-clock budget so a
            # parallel tool cannot outlive ``LoopLimits.max_seconds``
            # (the sequential react_tools path already does this).
            remaining = loop_budget.remaining_seconds() if loop_budget else None
            if remaining is not None:
                timeout = max(min(timeout, remaining), 0.001)
            return await effect_once(
                lambda: asyncio.wait_for(handler(**run_parameters), timeout=timeout),
                tool=call.tool_name,
                category=category,
                scope=scope,
                args=call.parameters,
                occurrence=occurrence,
            )

        try:
            async with self._get_semaphore():
                if halt.is_set():
                    call.status = ToolStatus.SKIPPED
                    return self._failed(call, NOT_MADE)
                result = await record.run(run, post=True)
        except Exception as e:
            call.status = ToolStatus.FAILED
            if steers_run(e):
                halt.set()
                raise
            error = (
                f"Timeout after {call.timeout_seconds}s"
                # An effect whose answer was lost is raised from the time limit.
                if isinstance(e, TimeoutError) or isinstance(e.__cause__, TimeoutError)
                else str(e)
            )
            logger.error(f"Tool {call.tool_name} failed: {error}")
            if outcome_of_error(e, category) == "unknown":
                # Nothing repeats a call here, and whoever reads the result
                # must not either before looking.
                error = f"{error}\n{OUTCOME_UNKNOWN_NOTE}"
            return self._failed(call, error)
        finally:
            # Cancelled while it waited for a slot: allowed, never made.
            record.abandon(NOT_MADE)

        failure = reported_failure(result)
        if failure is not None:
            call.status = ToolStatus.FAILED
            return self._failed(call, failure, result)
        call.status = ToolStatus.COMPLETED
        if isinstance(result, str):
            # Same observation hygiene as the sequential ReAct path: bound the
            # size first (an oversized result overflows the next reasoning
            # turn), then scan it for indirect-injection smuggling. Non-string
            # results are structured payloads for downstream code, not prompt
            # text, and are left untouched.
            result = sanitize_tool_output(
                truncate_tool_output(result), source=call.tool_name
            )
        return ToolResult(
            call_id=call.id,
            tool_name=call.tool_name,
            success=True,
            result=result,
            execution_time_ms=(time.perf_counter() - start) * 1000,
        )

    def _gate_context(self) -> dict[str, Any]:
        """The executor's own controls, and the request's where it has none."""
        from baselith.core.orchestration.budget_context import (
            get_active_budget,
            get_request_gate,
            with_request_controls,
        )

        # Imposed policies come with their approval channel and checkpoint: an
        # approval then pauses the run. An executor with its own asks its own.
        gate = get_request_gate()
        imposed = gate is not None and self.autonomy_policy is gate.autonomy_policy
        budget = self.loop_budget
        context = {
            "contract_validator": self.contract_validator,
            "autonomy_policy": self.autonomy_policy,
            "human_intervention": self.human_intervention,
            "loop_budget": budget if budget is not None else get_active_budget(),
            "tool_hooks": self.tool_hooks,
            # Read once per call: the pre event, the rate limiter, the audit
            # record and the post event all name the same tenant.
            "tenant_id": ambient_tenant(),
            "agent_id": self.agent_id,
            "run_id": self.run_id,
        }
        return with_request_controls(context, approvals=imposed)

    @staticmethod
    def _failed(call: ToolCall, error: str, result: Any = None) -> ToolResult:
        return ToolResult(
            call_id=call.id,
            tool_name=call.tool_name,
            success=False,
            result=result,
            error=error,
        )

    def get_stats(self) -> dict[str, Any]:
        """
        Collect performance statistics for the parallel executor.

        Returns:
            Dict[str, Any]: Aggregated metrics for auditing throughput
                           and latency efficiency.
        """
        return {
            "registered_tools": list(self._tools.keys()),
            "max_parallel": self.max_parallel,
            "default_timeout": self.default_timeout,
        }
