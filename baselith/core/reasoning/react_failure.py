"""The tool-authored part of a failure observation.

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

from typing import Final

from baselith.core.orchestration.tool_output import (
    sanitize_tool_output,
    truncate_tool_output,
    wrap_untrusted,
)

__all__ = ["MAX_FAILURE_CHARS", "failure_fragment"]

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
