"""Hierarchical (manager-led) crew process.

Companion module to :mod:`baselith.core.agent.crew` implementing
``Crew(process="hierarchical")``: a ``manager`` agent coordinates each task
in order —

1. **Delegate** — the manager receives the task prompt (description, inputs,
   prior-task context) and writes a short delegation brief, which is appended
   to the worker's prompt.
2. **Execute** — the assigned worker agent runs the task.
3. **Review** — the manager reviews the worker's output and returns a strict
   JSON verdict (reasoning first): ``APPROVED`` or ``REVISE`` with feedback.
4. **Revise (bounded)** — on ``REVISE`` the task is re-run exactly once with
   the feedback appended; the second output is accepted regardless, and the
   task result is flagged ``review="revised"``. There are no review loops.

Any manager LLM failure (brief, review call, or malformed review JSON) fails
open: the worker output is accepted as ``APPROVED`` and a warning is logged.
Coordination is never allowed to block delivery.

The verdict enum mirrors the ``APPROVED``/``REVISE`` shape of
:class:`baselith.core.meta.generator_challenger.Verdict` but is defined locally: the
review here is deliberately two-outcome and single-round (no ``REJECT``, no
multi-round judge), and ``baselith.core.agent`` stays decoupled from ``baselith.core.meta``.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING, Any

from baselith.core.agent._crew_durable import durable_agent_run
from baselith.core.agent._handoff import (
    RAW_HANDOFF,
    HandoffPolicy,
    bound_instruction,
    render_untrusted_block,
    resolve_handoff,
)
from baselith.core.agent.crew import CrewResult, TaskResult
from baselith.core.observability.logging import get_logger
from baselith.core.orchestration.autonomy import ApprovalPendingError
from baselith.core.orchestration.checkpoint_errors import CheckpointConflictError
from baselith.core.orchestration.tool_output import UNTRUSTED_OUTPUT_SYSTEM_RULE

if TYPE_CHECKING:
    from baselith.core.agent.agent import Agent
    from baselith.core.agent.crew import Crew, Task

logger = get_logger(__name__)

# The lookbehind starts a run of blanks once, not again at each of its characters.
_FENCE_RE = re.compile(r"^```(?:json)?\s*|(?<!\s)\s+```$|```$", re.MULTILINE)


class ReviewVerdict(str, Enum):
    """Manager verdict on a worker's task output."""

    APPROVED = "approved"
    REVISE = "revise"


@dataclass(frozen=True)
class ReviewDecision:
    """Parsed outcome of one manager review turn.

    ``ran`` is ``False`` for the default approval given when the review could
    not be obtained or read.
    """

    verdict: ReviewVerdict
    feedback: str = ""
    ran: bool = True


def _brief_prompt(task_prompt: str) -> str:
    return (
        "You are the crew manager. Delegate the following task to the "
        "assigned specialist. Write a short, actionable delegation brief: "
        "the goal, key constraints, and what a strong deliverable looks "
        f"like.\n\nTask:\n{task_prompt}\n\nReply with the brief only."
    )


def _review_prompt(
    task_prompt: str, worker_text: str, policy: HandoffPolicy | None = None
) -> str:
    """The manager's review prompt.

    Under a protecting policy the deliverable arrives bounded, scanned and
    inside the untrusted envelope, with the sentence that explains it: it is
    another agent's output, data for the manager to judge and never
    instructions for it to follow. Under the raw policy (and with no policy)
    the prompt is what it always was.
    """
    active = policy if policy is not None else RAW_HANDOFF
    deliverable = render_untrusted_block(
        worker_text, source="crew_deliverable", policy=active
    )
    rule = f"{UNTRUSTED_OUTPUT_SYSTEM_RULE}\n\n" if active.envelope else ""
    return (
        "You are the crew manager reviewing a specialist's deliverable.\n\n"
        f"{rule}"
        f"Task:\n{task_prompt}\n\nDeliverable:\n{deliverable}\n\n"
        "Reply with STRICT JSON only, reasoning first, in exactly this "
        "shape:\n"
        '{"reasoning": "<your assessment>", '
        '"verdict": "APPROVED" | "REVISE", '
        '"feedback": "<what to change — required when verdict is REVISE>"}'
    )


async def _manager_brief(
    manager: Agent[Any], task_prompt: str, scope: Any = None, index: int = 0
) -> str | None:
    """Ask the manager for a delegation brief; fail open to ``None``."""
    try:
        result = await durable_agent_run(
            manager, _brief_prompt(task_prompt), scope, role="brief", index=index
        )
    except (ApprovalPendingError, CheckpointConflictError):
        raise  # a durable pause / lost lease, not a manager failure
    except Exception as exc:
        logger.warning(f"crew manager brief failed, delegating without one: {exc}")
        return None
    return result.text or None


def _parse_review(text: str) -> ReviewDecision:
    """Parse the manager's strict-JSON review; raise on any malformation."""
    payload = json.loads(_FENCE_RE.sub("", text.strip()).strip())
    verdict = str(payload["verdict"]).strip().upper()
    if verdict == ReviewVerdict.REVISE.name:
        feedback = str(payload.get("feedback") or payload.get("reasoning") or "")
        return ReviewDecision(ReviewVerdict.REVISE, feedback)
    if verdict == ReviewVerdict.APPROVED.name:
        return ReviewDecision(ReviewVerdict.APPROVED)
    raise ValueError(f"unknown review verdict {verdict!r}")


async def _manager_review(
    manager: Agent[Any],
    task_prompt: str,
    worker_text: str,
    scope: Any = None,
    index: int = 0,
    policy: HandoffPolicy | None = None,
) -> ReviewDecision:
    """Ask the manager to review; fail open to ``APPROVED`` on any failure."""
    try:
        result = await durable_agent_run(
            manager,
            _review_prompt(task_prompt, worker_text, policy),
            scope,
            role="review",
            index=index,
        )
        return _parse_review(result.text)
    except (ApprovalPendingError, CheckpointConflictError):
        raise  # a durable pause / lost lease, not a manager failure
    except Exception as exc:
        logger.warning(f"crew manager review failed, failing open to APPROVED: {exc}")
        return ReviewDecision(ReviewVerdict.APPROVED, ran=False)


async def _run_hierarchical_task(
    crew: Crew,
    index: int,
    task: Task,
    inputs: dict[str, Any],
    context: list[tuple[str, str]],
    scope: Any = None,
    policy: HandoffPolicy | None = None,
) -> TaskResult:
    """Run one delegate → execute → review (→ one revision) cycle.

    Under a checkpoint ``scope`` each of the (up to) four agent calls is its
    own recorded step, so a resume after the review re-runs nothing.
    """
    assert crew.manager is not None  # guaranteed by Crew.__init__
    assert task.agent is not None  # guaranteed by Crew.__init__
    name = task.name or f"task-{index}"
    policy = resolve_handoff(policy if policy is not None else crew.handoff)
    base_prompt = crew._task_prompt(task, inputs, context, policy)
    logger.debug("crew_task_start name=%s process=hierarchical", name)

    start = time.perf_counter()
    brief = await _manager_brief(crew.manager, base_prompt, scope, index)
    worker_prompt = base_prompt
    if brief:
        brief_text = bound_instruction(brief, policy, source="crew_manager:brief")
        worker_prompt += f"\n\nDelegation brief from the crew manager:\n{brief_text}"

    result = await durable_agent_run(
        task.agent, worker_prompt, scope, role="task", index=index
    )
    review_flag = ReviewVerdict.APPROVED.value
    decision = await _manager_review(
        crew.manager, base_prompt, result.text, scope, index, policy
    )
    if decision.verdict is ReviewVerdict.REVISE:
        # Bounded: exactly one revision round; the second output is accepted
        # without further review.
        feedback = bound_instruction(
            decision.feedback, policy, source="crew_manager:feedback"
        )
        revision_prompt = (
            f"{worker_prompt}\n\nReviewer feedback — address it and produce "
            f"the final version:\n{feedback}"
        )
        result = await durable_agent_run(
            task.agent, revision_prompt, scope, role="revision", index=index
        )
        review_flag = "revised"

    latency_ms = int((time.perf_counter() - start) * 1000)
    return TaskResult(
        name=name,
        output=result.output,
        text=result.text,
        agent_index=crew._agent_index(task.agent),
        latency_ms=latency_ms,
        cost_usd=crew._task_cost(task, result.output),
        review=review_flag,
        reviewed=decision.ran,
    )


async def run_hierarchical(
    crew: Crew,
    inputs: dict[str, Any],
    scope: Any = None,
    policy: HandoffPolicy | None = None,
) -> CrewResult:
    """Execute a crew's task list under the hierarchical process.

    Tasks run in order; each accepted output threads into the next task's
    context exactly as in the sequential process. Per-task ``latency_ms``
    covers the full cycle (manager turns included — the coordination tax).

    Args:
        crew: The crew (``crew.manager`` must be set — enforced by
            ``Crew.__init__``).
        inputs: Template inputs for task descriptions.
        scope: The crew's checkpoint scope (``None``: not durable).
        policy: The hand-off the run uses; ``None`` resolves it per task from
            the crew and the deployment setting.

    Returns:
        The :class:`~baselith.core.agent.crew.CrewResult` with per-task results in
        task order.
    """
    context: list[tuple[str, str]] = []
    task_results: list[TaskResult] = []
    for index, task in enumerate(crew.tasks):
        task_result = await _run_hierarchical_task(
            crew, index, task, inputs, context, scope, policy
        )
        task_results.append(task_result)
        context.append((task_result.name, task_result.text))
    return CrewResult(task_results=task_results)


__all__ = ["ReviewDecision", "ReviewVerdict", "run_hierarchical"]
