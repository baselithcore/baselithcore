"""The gate in front of every sandbox run of a coding task.

A coding task is gated once, when something calls it as a tool. The code the model then writes
ran in the sandbox without passing anything, attempt after attempt: a hook that forbids
``execute_code`` stopped the MCP tool of that name and not this. The sandbox run is the only
effect the agent has (it returns code, it never writes to a repository or opens a shell), and
each one now passes the same gate as a tool call, under that same name, with its own record.

It answers to the hooks, the tool contract and the tool-call budget of the request it runs in.
It is **not** held for approval run by run: the task was approved as a whole.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from baselith.core.observability.logging import get_logger
from baselith.core.orchestration.run_failure import steers_run

from .harness import TestReport

logger = get_logger(__name__)

#: The name of this action on every surface that runs code in the sandbox.
TOOL_NAME = "execute_code"
_CATEGORY = "mutating"


class SandboxRunRefused(Exception):
    """A control refused one sandbox run; nothing ran."""

    def report(self) -> TestReport:
        """The refusal as the evidence the next attempt reads."""
        return TestReport(problem=f"refused before running: {self}", reason="refused")


def note_sandbox_failure(exc: BaseException) -> None:
    """Say on the run's record that the sandbox failed; the agent only reports it."""
    from baselith.core.orchestration.governed_call import (
        current_tool_call,
        outcome_of_error,
    )

    record = current_tool_call()
    if record is not None and record.tool_name == TOOL_NAME:
        record.note(outcome_of_error(exc, _CATEGORY), error_type=type(exc).__name__)


async def gated_run(
    args: dict[str, Any], run: Callable[[dict[str, Any]], Awaitable[TestReport]]
) -> TestReport:
    """Gate, make and record one sandbox run.

    A run that ends with failing tests did its job and is a success; one that ends without a
    report (a crash, a timeout) is a failure.

    Args:
        args: What the hooks see: the code and the tests the model wrote.
        run: Makes the run with the arguments it is given (a hook may have masked them).

    Raises:
        SandboxRunRefused: A control said no. Raised, not returned, so a checkpoint never
            stores a refusal as the result of a test run and replays it once it is lifted.
        Exception: What pauses or ends the run (a spent budget, a stop, a lost lease).
    """
    from baselith.core.orchestration.budget_context import (
        get_active_budget,
        with_request_controls,
    )
    from baselith.core.orchestration.governed_call import (
        current_tool_call,
        governed_call,
    )
    from baselith.core.orchestration.hook_identity import ambient_tenant

    started = False

    async def perform(final: dict[str, Any]) -> TestReport:
        nonlocal started
        started = True
        report = await run(final)
        record = current_tool_call()
        if report.problem and record is not None and record.noted is None:
            record.note("failure")
        return report

    context = with_request_controls(
        {
            "tenant_id": ambient_tenant(),
            "agent_id": "coding_agent",
            "loop_budget": get_active_budget(),
        }
    )
    try:
        return await governed_call(context, TOOL_NAME, _CATEGORY, perform, args=args)
    except Exception as exc:
        if started or steers_run(exc):
            raise
        logger.warning("coding_run_refused", reason=str(exc))
        raise SandboxRunRefused(str(exc)) from exc


__all__ = ["TOOL_NAME", "SandboxRunRefused", "gated_run", "note_sandbox_failure"]
