"""Pure request-shaping helpers for the Anthropic provider.

Maps neutral tool/format specs onto Anthropic's wire shapes and decides where
prompt-cache breakpoints are worth spending. Split out of
``anthropic_provider`` to keep that module under the file-size cap; these are
side-effect-free functions with no client dependency, so they test standalone.
"""

from __future__ import annotations

from itertools import pairwise
from typing import Any

from baselith.core.services.llm.tool_calling import LLMToolSpec, ToolChoice
from baselith.core.utils.env_flags import env_bool

try:
    import anthropic
except ImportError:  # pragma: no cover - optional dependency
    anthropic = None  # type: ignore[assignment]

# Prompt caching: the system prompt is the stable prefix (instructions +
# tool/RAG/memory context), re-sent on every call. Marking it with an ephemeral
# cache breakpoint lets Anthropic reuse it (~5 min TTL) instead of re-billing it
# in full — typically a large input-cost and latency win on long prefixes.
_PROMPT_CACHE_ENABLED = env_bool("BASELITH_LLM_PROMPT_CACHE", True)
# Anthropic silently ignores cache_control on a prefix shorter than the model
# minimum (~1024 tokens Sonnet / 2048 Haiku). Skip obviously-tiny prompts so we
# don't spend a cache breakpoint on something that can never be cached
# (~4 chars/token heuristic → ~1024 tokens).
_PROMPT_CACHE_MIN_CHARS = 4096


def _build_system_param(system_prompt: str) -> Any:
    """Return the Anthropic ``system`` argument, cacheable when worthwhile.

    Emits a single ``text`` block carrying an ephemeral ``cache_control``
    breakpoint when caching is enabled and the prompt is long enough to be
    cacheable; otherwise the plain string (or ``NOT_GIVEN`` when empty).
    """
    if not system_prompt:
        return anthropic.NOT_GIVEN
    if _PROMPT_CACHE_ENABLED and len(system_prompt) >= _PROMPT_CACHE_MIN_CHARS:
        return [
            {
                "type": "text",
                "text": system_prompt,
                "cache_control": {"type": "ephemeral"},
            }
        ]
    return system_prompt


#: ``cache_control`` blocks a request may carry in all (the API allows four).
#: The system prompt can take one, so the user turn is limited to the rest.
_MAX_CONTENT_BREAKPOINTS = 3


def _build_user_content(prompt: str, *, prefix_chars: int = 0) -> Any:
    """Return the user turn's ``content``, split at the prompt's cache boundaries.

    A plain ``str`` prompt, and a :class:`~baselith.core.services.llm.prompt_parts.SegmentedPrompt`
    whose boundaries are not worth a breakpoint, come back as the same plain
    string they always were. Otherwise the turn becomes text blocks that
    concatenate to exactly the prompt, with an ephemeral ``cache_control`` on
    every block that ends a stable prefix.

    A boundary is spent only when the **cumulative** prefix (system prompt plus
    the text up to it) reaches the cacheable minimum: Anthropic ignores a
    shorter one, and an ignored breakpoint is a slot a caller could have used.
    Only the last few eligible boundaries are kept, so the longest prefixes win
    when a prompt offers more than the request can mark.

    Args:
        prompt: The user turn.
        prefix_chars: Size of everything rendered ahead of it (the system
            prompt).

    Returns:
        ``str`` or a list of Anthropic text blocks.
    """
    marks = getattr(prompt, "breakpoints", ())
    if not marks or not _PROMPT_CACHE_ENABLED:
        return str(prompt)
    eligible = [m for m in marks if prefix_chars + m >= _PROMPT_CACHE_MIN_CHARS]
    if not eligible:
        return str(prompt)
    marked = set(eligible[-_MAX_CONTENT_BREAKPOINTS:])
    text = str(prompt)
    edges = (0, *sorted(marked), len(text))
    blocks: list[dict[str, Any]] = []
    for start, end in pairwise(edges):
        block: dict[str, Any] = {"type": "text", "text": text[start:end]}
        if end in marked:
            block["cache_control"] = {"type": "ephemeral"}
        blocks.append(block)
    return blocks


def _to_anthropic_tools(
    tools: list[LLMToolSpec], *, defer: bool = False
) -> list[dict[str, Any]]:
    """Map neutral tool specs to Anthropic ``tools`` entries.

    Anthropic's ``input_schema`` is a JSON-Schema object, matching
    :attr:`LLMToolSpec.parameters` directly. ``strict`` is a top-level field on
    the tool definition (not on ``tool_choice``). With ``defer`` a deferred tool
    is sent with ``defer_loading``: the model sees it once a ``tool_reference`` in
    the conversation names it.
    """
    result: list[dict[str, Any]] = []
    for spec in tools:
        entry: dict[str, Any] = {
            "name": spec.name,
            "description": spec.description,
            "input_schema": spec.parameters or {"type": "object"},
        }
        if spec.strict:
            entry["strict"] = True
        if defer and spec.deferred:
            entry["defer_loading"] = True
        result.append(entry)
    return result


def _apply_tool_cache_control(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Mark the last tool the model is shown with an ephemeral cache breakpoint.

    Tools render *ahead of* ``system`` in Anthropic's prompt, so a breakpoint on
    the final tool caches the whole tool block independently of how long the
    system prompt is — previously the only breakpoint hung off ``system``, so a
    large tool schema was re-billed in full on every call whenever the system
    prompt was short or absent (the common shape in an agentic loop).

    The breakpoint is only spent when the serialized schema is plausibly long
    enough to cache; Anthropic silently ignores a breakpoint on a shorter prefix
    (no error, no charge), but skipping it keeps one of the four available
    breakpoints free for a caller that can use it.

    A deferred tool is not part of the prefix, and the API refuses a breakpoint
    on one, so neither the size nor the mark counts them.
    """
    shown = [i for i, entry in enumerate(entries) if not entry.get("defer_loading")]
    if not shown or not _PROMPT_CACHE_ENABLED:
        return entries
    if shown_tool_chars(entries) < _PROMPT_CACHE_MIN_CHARS:
        return entries
    marked = list(entries)
    marked[shown[-1]] = {**marked[shown[-1]], "cache_control": {"type": "ephemeral"}}
    return marked


def shown_tool_chars(entries: list[dict[str, Any]]) -> int:
    """Serialized size of the tools that open the prompt (deferred ones do not)."""
    return sum(len(str(e)) for e in entries if not e.get("defer_loading"))


def _to_anthropic_tool_choice(choice: ToolChoice) -> dict[str, Any]:
    """Map a neutral :class:`ToolChoice` to Anthropic's ``tool_choice`` object."""
    if choice.mode == "tool":
        return {"type": "tool", "name": choice.name}
    # "auto" | "any" | "none" map 1:1 to Anthropic's tool_choice types.
    return {"type": choice.mode}


__all__ = [
    "_PROMPT_CACHE_ENABLED",
    "_PROMPT_CACHE_MIN_CHARS",
    "_apply_tool_cache_control",
    "_build_system_param",
    "_build_user_content",
    "_to_anthropic_tool_choice",
    "_to_anthropic_tools",
    "shown_tool_chars",
]
