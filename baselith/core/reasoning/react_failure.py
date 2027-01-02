"""What a tool's failure means to the loop: the words the model reads, and when it is no failure.

A failed tool call reaches the model as runtime narration (``Error executing
'<tool>': ...``), deliberately outside the untrusted envelope: it is the loop
speaking, and a model taught to distrust its own runtime is worse off. But the
text *after* the colon is not the runtime's. It is the tool's own exception
message or failure detail, and a tool that fetches a remote page can put the
whole response body in it. Interpolated unbounded into the region the system
prompt tells the model to believe, that is a way to write operator-looking
text, and a way to flood the context, from outside.

:func:`failure_fragment` treats that fragment the way the success path treats a
tool result: bounded, scanned for indirect injection, sealed in the envelope.
The ``Error`` prefix and the tool name stay outside it, so the failure flag
(:func:`~baselith.core.reasoning.react_ledger.observation_is_error`) and the
model's reading of what failed are unchanged.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Final

from baselith.core.observability.logging import get_logger
from baselith.core.orchestration.tool_effects import EffectState, effect_of_failure
from baselith.core.orchestration.tool_output import (
    escape_untrusted_markers,
    sanitize_tool_output,
    truncate_tool_output,
    wrap_untrusted,
)

if TYPE_CHECKING:  # pragma: no cover - typing only
    from baselith.core.reasoning.react_types import ToolDefinition

logger = get_logger(__name__)

__all__ = [
    "MAX_FAILURE_CHARS",
    "ToolObservation",
    "admit_call",
    "control_flow_errors",
    "failure_fragment",
    "failure_observation",
    "lost_answer",
    "unknown_tool_message",
]

#: Longest tool-authored failure text kept (characters, before the cut marker).
#: A reason a model can act on fits in a sentence or two; the rest of a body is
#: what makes the fragment a vehicle.
MAX_FAILURE_CHARS: Final = 300


def failure_fragment(tool_name: str, text: str, *, fallback: str = "") -> str:
    """Bound, scan and seal the tool-authored text of a failure.

    The same three steps :func:`~baselith.core.reasoning.react_tool_gate.render_observation`
    applies to a result: cut to :data:`MAX_FAILURE_CHARS` (head and tail kept,
    the cut announced), scanned with the indirect-injection scanner, wrapped in
    the untrusted envelope with every marker inside it neutralised.

    Args:
        tool_name: The tool that failed, recorded in the envelope.
        text: What the tool said (an exception message, a failure detail).
        fallback: Runtime-authored words used, outside the envelope, when the
            tool said nothing (an exception raised without a message).

    Returns:
        The envelope around the bounded text, or ``fallback`` when ``text`` is
        empty.
    """
    stripped = text.strip()
    if not stripped:
        return fallback
    bounded = truncate_tool_output(stripped, max_chars=MAX_FAILURE_CHARS)
    return wrap_untrusted(
        sanitize_tool_output(bounded, source=tool_name), source=tool_name
    )


def failure_observation(name: str, exc: Exception) -> str:
    """``Error executing '<tool>': <what it said>``, the tool's words sealed.

    The prefix and the tool name are the runtime's and stay outside the
    envelope; the exception message is the tool's (an HTTP tool may put the
    remote response body in it), so it is bounded, scanned and enveloped.
    """
    return (
        f"Error executing '{escape_untrusted_markers(name)}': "
        f"{failure_fragment(name, str(exc), fallback=type(exc).__name__)}"
    )


def unknown_tool_message(name: str, tools: Mapping[str, ToolDefinition]) -> str:
    """Runtime narration for a tool the model invented.

    ``name`` is whatever the model wrote, so it is tool-adjacent content being
    interpolated into a string that lands outside the untrusted envelope; its
    markers are neutralised. The registered names are the operator's own and
    need no scrubbing.
    """
    return (
        f"Error: unknown tool '{escape_untrusted_markers(name)}'. "
        f"Available tools: {list(tools)}"
    )


def admit_call(
    agent: Any, name: str, kwargs: dict[str, Any] | None
) -> tuple[ToolDefinition | None, str]:
    """The tool to gate, or ``None`` and what to tell the model instead.

    Before the gate: a call the model got wrong must not consume an approval or a
    budget entry. The run still records it, or its turn would look idle.

    Args:
        agent: The loop (its tools and the primitives of its gate context).
        name: The tool as the model spelled it.
        kwargs: The arguments to check, ``None`` when no schema applies to them.
    """
    from baselith.core.orchestration.step_record import note_rejected_call
    from baselith.core.reasoning.react_tool_gate import (
        build_gate_context,
        invalid_arguments_message,
    )

    tool: ToolDefinition | None = agent._tools.get(name)
    if tool is None:
        note_rejected_call(build_gate_context(agent), name, "unknown_tool")
        return None, unknown_tool_message(name, agent._tools)
    invalid = None if kwargs is None else invalid_arguments_message(tool, kwargs)
    if invalid is None:
        return tool, ""
    note_rejected_call(
        build_gate_context(agent),
        name,
        "invalid_arguments",
        category=tool.normalized_category(),
    )
    return None, invalid


def lost_answer(tool: ToolDefinition, exc: BaseException) -> bool:
    """Whether ``exc`` leaves the effect of a call to ``tool`` unknown.

    Never for a tool that may be repeated: for a read there is no effect to
    wonder about, and an ``idempotent`` tool can simply be called again.
    """
    return not tool.may_repeat and effect_of_failure(exc) == "unknown"


class ToolObservation(str):
    """An observation that also says what is known about the call's effect.

    The text alone cannot: a payment that was refused and one whose answer was
    lost are both an ``Error ...`` line to the model. Plain text everywhere it is
    shown or stored; only the ledger half of the executor reads ``effect``.
    """

    effect: EffectState

    def __new__(cls, text: str, effect: EffectState) -> ToolObservation:
        observation = super().__new__(cls, text)
        observation.effect = effect
        return observation


def control_flow_errors() -> tuple[type[BaseException], ...]:
    """The exceptions that steer a run, which a tool body must never absorb.

    A tool that raises one of these is not reporting that it failed: the run
    has to stop, or pause, and the loop is the one that knows how.

    * ``ApprovalPendingError`` -- a nested gate paused the run durably for a
      human; absorbing it would let the run carry on, and the next recorded
      step would write ``running`` over the persisted ``awaiting_approval``.
    * ``BudgetExceededError`` -- a cap was hit; the run's budget is the caller's
      to enforce, not the tool's to report as an error the model may retry.
    * ``CheckpointConflictError`` -- another executor owns the run; every
      further write from this copy would clobber the newer state.
    * ``RunStoppedError`` -- an administrator stopped what runs here.

    The gate in front of a call already lets them all out. This is the same
    rule for the call itself. Imported on use, so the loop modules stay cheap.
    Note that ``ApprovalPendingError`` is an ``OSError`` (``PermissionError``):
    a handler for these must come before any ``except OSError`` retry.

    Returns:
        The exception classes, for an ``except`` clause.
    """
    from baselith.core.orchestration.autonomy import ApprovalPendingError
    from baselith.core.orchestration.checkpoint_errors import CheckpointConflictError
    from baselith.core.orchestration.limits import BudgetExceededError
    from baselith.core.orchestration.run_control import RunStoppedError

    return (
        ApprovalPendingError,
        BudgetExceededError,
        CheckpointConflictError,
        RunStoppedError,
    )
