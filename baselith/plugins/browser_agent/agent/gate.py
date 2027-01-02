"""The gate in front of every action the model chooses in a browser task.

A browser task is gated once, when something calls it as a tool. What the model
then clicks and types was decided by nobody: a hook that forbids a click never
saw one, and the audit trail held a single record for the whole task. Each action
now passes the same gate as a tool call, under the name of the equivalent MCP
tool (``browser_click``), and leaves its own record.

It answers to the hooks, the tool contract and the tool-call budget of the
request it runs in. It is **not** held for approval action by action: the task
was approved as a whole, and a person cannot be asked about each click of a page
only the browser has open.

The MCP tools that perform one action (``browser_click``) are gated by the server
and do not come through here, so no action is recorded twice.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import Any

from baselith.core.observability.logging import get_logger

from ..types import BrowserAction, BrowserActionType
from .durable import EFFECT_ACTIONS, mark_effect, task_scope

logger = get_logger(__name__)

__all__ = [
    "action_tool_name",
    "note_action_failure",
    "run_gated_action",
    "sealed_page",
]

#: Actions another site can see; the others move the view or wait.
_OUTWARD = frozenset(
    {BrowserActionType.NAVIGATE, BrowserActionType.CLICK, BrowserActionType.TYPE}
)


def action_tool_name(action: BrowserAction) -> str:
    """The name hooks, contracts and the audit trail know ``action`` by."""
    return f"browser_{action.action_type.value}"


def sealed_page(url: str, title: str) -> str:
    """What the page says about itself, for the prompt: its author's text, so data."""
    from baselith.core.orchestration.tool_output import (
        UNTRUSTED_OUTPUT_SYSTEM_RULE,
        sanitize_tool_output,
        truncate_tool_output,
        wrap_untrusted,
    )

    text = sanitize_tool_output(
        truncate_tool_output(f"Current URL: {url}\nPage Title: {title}"),
        source="browser_page",
    )
    sealed = wrap_untrusted(text, source="browser_page")
    return f"{UNTRUSTED_OUTPUT_SYSTEM_RULE}\n{sealed}"


def note_action_failure(action: BrowserAction, exc: BaseException) -> None:
    """Say on the action's record how it failed; ``execute_action`` only logs it.

    A click whose page stopped answering was perhaps made, so its outcome is
    ``unknown``, as for any tool whose answer was lost.

    Raises:
        Exception: ``exc`` itself, when it pauses or ends the run.
    """
    from baselith.core.orchestration.governed_call import (
        current_tool_call,
        outcome_of_error,
    )
    from baselith.core.orchestration.run_failure import steers_run

    if steers_run(exc):
        raise exc
    record = current_tool_call()
    if record is None or record.tool_name != action_tool_name(action):
        return
    record.note(outcome_of_error(exc, _category(action)), error_type=type(exc).__name__)


def _category(action: BrowserAction) -> str:
    return "external_side_effect" if action.action_type in _OUTWARD else "read_only"


def _gate_context() -> dict[str, Any]:
    from baselith.core.orchestration.budget_context import (
        get_active_budget,
        with_request_controls,
    )
    from baselith.core.orchestration.hook_identity import ambient_tenant

    return with_request_controls(
        {
            "tenant_id": ambient_tenant(),
            "agent_id": "browser_agent",
            "loop_budget": get_active_budget(),
        }
    )


async def run_gated_action(
    step: int,
    action: BrowserAction,
    execute: Callable[[BrowserAction], Awaitable[bool]],
    history: list[str],
) -> bool:
    """Gate, perform and record one action of a browser task.

    Args:
        step: The task's step, for the write-ahead marker.
        action: What the model decided.
        execute: Performs it; ``False`` means it failed.
        history: What the model is shown of its past actions. A refusal and a
            failure are added, so it can choose something else.

    Returns:
        Whether the action was performed.

    Raises:
        Exception: What pauses or ends the run (a spent budget, a stop, a lost
            lease), which is not the task's to handle.
    """
    from baselith.core.orchestration.effect_once import effect_once
    from baselith.core.orchestration.governed_call import (
        current_tool_call,
        governed_call,
    )
    from baselith.core.orchestration.run_failure import steers_run

    started = False

    async def perform(args: dict[str, Any]) -> dict[str, bool]:
        nonlocal started
        started = True
        final = replace(action, selector=args["selector"], value=args["value"])
        await mark_effect(step, final)

        async def act() -> dict[str, bool]:
            ok = await execute(final)
            record = current_tool_call()
            lost = not ok and record is not None and record.noted == "unknown"
            return {"ok": ok, "lost": lost}

        # A task that starts again opens its page again, so only what the page
        # acts on is recorded as done once.
        once = action.action_type in EFFECT_ACTIONS
        return dict(
            await effect_once(
                act,
                tool=action_tool_name(action),
                category=_category(action) if once else "read_only",
                scope=task_scope(),
                args={"step": step, **args},
            )
        )

    try:
        done = await governed_call(
            _gate_context(),
            action_tool_name(action),
            _category(action),
            perform,
            args={
                "selector": action.selector,
                "value": action.value,
                "coordinates": action.coordinates,
            },
        )
    except Exception as exc:
        if started or steers_run(exc):
            raise
        logger.warning(
            "browser_action_refused", action=action.action_type.value, reason=str(exc)
        )
        history.append(f"{action.action_type.value}: refused, {exc}")
        return False
    if not done["ok"]:
        said = "no answer came back, it may have worked" if done["lost"] else "failed"
        history.append(f"{action.action_type.value}: {said}")
    return done["ok"]
