"""Running the swarm's sub-tasks: auction, virtual agent, collected results.

Split from :mod:`baselith.core.orchestration.handlers.swarm_handler` (module
size cap).

A sub-task that fails is reported as failed, never as a contribution: its
error text would otherwise be recorded as a finished step, replayed by every
resume and merged into the answer. The others still count, so a partial result
is an answer; when none succeeded there is nothing to synthesize and the run
fails. An exhausted budget, a pause or a lost lease stops the whole fan-out.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from functools import partial
from typing import Any

from baselith.core.config.swarm import SwarmConfig
from baselith.core.observability.agent_spans import agent_span
from baselith.core.observability.logging import get_logger
from baselith.core.orchestration.autonomy import ApprovalPendingError
from baselith.core.orchestration.checkpoint_scope import (
    current_checkpoint,
    durable_step,
)
from baselith.core.orchestration.enforcement import enforce_iteration
from baselith.core.orchestration.governed_call import governed_call
from baselith.core.orchestration.handlers.swarm_agents import (
    VirtualAgentSpec,
    gather_memory_context,
    resolve_agent_persona,
)
from baselith.core.orchestration.run_failure import failure_text, steers_run
from baselith.core.swarm.colony import Colony
from baselith.core.swarm.types import AgentProfile, Task, TaskPriority
from baselith.core.utils.fanout import Halt, run_fanout

logger = get_logger(__name__)

__all__ = ["SubtaskExecutionMixin", "SwarmFailedError"]


class SwarmFailedError(RuntimeError):
    """No sub-task of the swarm succeeded (the first failure is the cause)."""


class SubtaskExecutionMixin:
    """Executes the decomposed sub-tasks on the request's colony."""

    colony_config: SwarmConfig
    _virtual_agents: list[VirtualAgentSpec]
    _colony: Colony
    llm_service: Any

    async def _execute_subtasks(
        self,
        sub_tasks: list[dict[str, Any]],
        original_query: str,
        context: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """
        Execute sub-tasks through the swarm colony in parallel.

        Concurrency is bounded (``max_concurrent_subtasks``): each sub-task is a
        full LLM call, and the loop budget caps how many run in total, not how
        many run at once.

        Args:
            sub_tasks: List of task specifications.
            original_query: The root goal for context.
            context: Orchestration context carrying the per-request loop
                budget; each sub-task is counted against the iteration and
                tool-call caps (fail-closed) so a runaway decomposition cannot
                fan out unbounded LLM work.

        Returns:
            One result per sub-task, in order: ``task``, ``agent``, ``result``
            and ``success``.

        Raises:
            SwarmFailedError: Every sub-task failed.
            BudgetExceededError: A cap was hit; the sub-tasks still running
                were cancelled.
            ApprovalPendingError: A sub-task paused for a human, after the ones
                in flight finished.
        """
        checkpoint = current_checkpoint()
        failures: list[Exception] = []

        async def _run(index: int, task_def: dict[str, Any]) -> dict[str, Any]:
            try:
                # A recorded sub-task replays: no auction, no LLM call, no
                # budget charge. Failures raise out of the step unrecorded.
                result: dict[str, Any] = await durable_step(
                    checkpoint,
                    "swarm_subtask",
                    {"index": index, "task": task_def},
                    lambda: self._execute_single(task_def, original_query, context),
                    category="swarm",
                )
                return result
            except Exception as exc:
                if steers_run(exc):
                    raise
                failures.append(exc)
                logger.warning("swarm_subtask_failed index=%d error=%s", index, exc)
                return {
                    "task": task_def["description"],
                    "agent": None,
                    "result": f"Error: {failure_text(exc)}",
                    "success": False,
                }

        def _unit(
            index: int, task_def: dict[str, Any]
        ) -> Callable[[Halt], Awaitable[dict[str, Any]]]:
            return lambda _halt: _run(index, task_def)

        results = await run_fanout(
            [_unit(i, task) for i, task in enumerate(sub_tasks)],
            limit=max(1, self.colony_config.max_concurrent_subtasks),
            drain=(ApprovalPendingError,),
        )
        if results and len(failures) == len(results):
            raise SwarmFailedError("no sub-task succeeded") from failures[0]
        return results

    async def _execute_single(
        self,
        task_def: dict[str, Any],
        original_query: str,
        context: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """Gate one sub-task and run it: one iteration, one tool call."""
        capability = task_def.get("capability", "analysis")
        enforce_iteration(context)
        return await governed_call(
            context,
            f"swarm_subtask:{capability}",
            "read_only",
            lambda _args: self._auction(task_def, capability, original_query, context),
            accepts_rewrite=False,
        )

    async def _auction(
        self,
        task_def: dict[str, Any],
        capability: str,
        original_query: str,
        context: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """Auction one sub-task to a capable agent and run it."""
        task = Task(
            description=task_def["description"],
            required_capabilities=[capability],
            priority=TaskPriority.NORMAL,
            parameters={"original_query": original_query},
        )
        assigned = await self._colony.submit_task(task)
        agent = self._colony.get_agent(assigned) if assigned else None
        if agent is None:
            raise LookupError(f"no agent available for {capability!r}")

        finish = partial(self._colony.complete_task, task.id)
        try:
            # The agent span records this sub-agent under the flow handler that
            # spawned it, the one place a real agent-to-agent edge is observable.
            # A model names the agents it makes up, so their spans share one name.
            label = "dynamic" if str(assigned).startswith("dynamic_") else None
            with agent_span(agent.name, kind="swarm", label=label):
                result = await self._execute_with_agent(task_def, agent, context)
        except Exception as exc:
            finish(success=False, result=str(exc))
            raise
        finish(success=True, result=result)
        return {
            "task": task_def["description"],
            "agent": agent.name,
            "result": result,
            "success": True,
        }

    async def _execute_with_agent(
        self,
        task_def: dict[str, Any],
        agent: AgentProfile,
        context: dict[str, Any] | None = None,
    ) -> str:
        """Run one sub-task as ``agent``; a failed model call raises."""
        if not self.llm_service:
            raise ConnectionError("no LLM service is available")

        # 1. Fetch memory context from the request's colony (recall + GraphRAG).
        memory_context = await gather_memory_context(
            self._colony, task_def["description"], context
        )

        # 2. Persona + per-agent model override (cheap executor / strong
        #    reviewer split), from the profile metadata or the static spec.
        system_prompt, model_override = resolve_agent_persona(
            self._virtual_agents, agent
        )

        prompt = f"""{system_prompt}

{memory_context}

Assigned task: {task_def["description"]}

Provide a detailed response, incorporating relevant memories and relationship data if provided.
"""
        answer: str = await self.llm_service.generate_response(
            prompt, model=model_override
        )
        return answer
