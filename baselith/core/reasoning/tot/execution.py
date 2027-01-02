"""Running the code a thought asks for (``[EXECUTE]…[/EXECUTE]``).

Model-written code is the most dangerous call in the framework, so it goes
through the same chokepoint as every other tool — contract, autonomy approval,
budget, audit — and what the sandbox printed (attacker-influenced text headed
for later prompts and the answer) is bounded, scanned and sealed as data.
"""

from __future__ import annotations

from collections.abc import Mapping
from contextvars import ContextVar
from typing import Any

from baselith.core.observability.logging import get_logger
from baselith.core.orchestration.autonomy import AutonomyPolicy
from baselith.core.orchestration.budget_context import with_request_controls
from baselith.core.orchestration.checkpoint_scope import enclosing_unit
from baselith.core.orchestration.effect_once import effect_once
from baselith.core.orchestration.governed_call import governed_call, note_outcome
from baselith.core.orchestration.ledger_factory import get_tool_ledger
from baselith.core.orchestration.run_failure import steers_run
from baselith.core.orchestration.tool_output import (
    sanitize_tool_output,
    truncate_tool_output,
    wrap_untrusted,
)

logger = get_logger(__name__)

#: The orchestration context gating ``[EXECUTE]`` for the search in progress
#: (a contextvar: the engine is shared and its expansions run concurrently).
ENFORCEMENT_CONTEXT: ContextVar[Mapping[str, Any] | None] = ContextVar(
    "tot_enforcement_context", default=None
)

__all__ = ["ENFORCEMENT_CONTEXT", "run_thought_code"]


async def run_thought_code(sandbox: Any, code: str) -> str:
    """Execute ``code`` in ``sandbox`` under the gate; return sealed output.

    With no orchestration context the default ``SUPERVISED`` policy applies, so
    an unattended search fails closed (no approval channel) rather than running
    code nobody approved. A refusal or a sandbox failure becomes the output
    text: the thought records it and the search carries on. What pauses or ends
    the run is raised. In a durable run a script that ran is not run again.
    """
    # The expansion being recorded; an interrupted one runs again as a whole.
    unit = enclosing_unit()
    asked = {"code": code}
    occurrence = unit.next_occurrence("execute_code", asked) if unit is not None else 0

    if unit is not None:
        # A deployment that demands a ledger and has none is misconfigured: say
        # so, instead of handing it to the model as a script that failed.
        get_tool_ledger()

    async def run(args: dict[str, Any]) -> Any:
        async def script() -> str:
            # ``args``, not ``code``: a pre-hook may have had it redacted.
            result = await sandbox.execute_code_async(args["code"])
            if result.exit_code != 0:
                note_outcome(False, "failed")
                failed = f"Error: the script exited with code {result.exit_code}"
                return f"{failed}\n{result.stderr}"
            return str(result.stdout)

        return await effect_once(
            script,
            tool="execute_code",
            category="mutating",
            scope=unit,
            args=asked,
            occurrence=occurrence,
        )

    try:
        output = await governed_call(
            ENFORCEMENT_CONTEXT.get()
            or with_request_controls({"autonomy_policy": AutonomyPolicy()}),
            "execute_code",
            "mutating",
            run,
            args=asked,
        )
    except Exception as exc:
        if steers_run(exc):
            raise
        logger.warning("ToT sandbox execution raised", exc_info=True)
        output = f"Error: {exc}"
    return wrap_untrusted(
        sanitize_tool_output(truncate_tool_output(str(output)), source="execute_code"),
        source="execute_code",
    )
