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
# minimum. Skip obviously-tiny prompts so we don't spend a cache breakpoint on
# something that can never be cached. This is the general floor (~1024 tokens at
# ~4 chars/token); callers pass the family's own through ``min_chars``, which
# is lower on the families that cache shorter prefixes (see
# ``model_capabilities.prompt_cache_min_chars``).
_PROMPT_CACHE_MIN_CHARS = 4096


def _build_system_param(
    system_prompt: str,
    *,
    prefix_chars: int = 0,
    min_chars: int = _PROMPT_CACHE_MIN_CHARS,
) -> Any:
    """Return the Anthropic ``system`` argument, cacheable when worthwhile.

    Emits a single ``text`` block carrying an ephemeral ``cache_control``
    breakpoint when caching is enabled and the prefix it closes is long enough
    to be cacheable; otherwise the plain string (or ``NOT_GIVEN`` when empty).

    The minimum applies to the **cumulative** prefix. Tools render ahead of
    ``system``, so a small tool block plus a small system prompt, each under
    the floor and together over it, is one cacheable prefix: measuring the
    system prompt alone left it unmarked, and every new run (whose first
    message differs) then paid for both in full.

    Args:
        system_prompt: The system prompt text.
        prefix_chars: Serialized size of what renders ahead of it (the tools
            the model is shown).
        min_chars: The cacheable minimum for the target model.
    """
    if not system_prompt:
        return anthropic.NOT_GIVEN
    if _PROMPT_CACHE_ENABLED and prefix_chars + len(system_prompt) >= min_chars:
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


def _build_user_content(
    prompt: str,
    *,
    prefix_chars: int = 0,
    min_chars: int = _PROMPT_CACHE_MIN_CHARS,
) -> Any:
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
        min_chars: The cacheable minimum for the target model.

    Returns:
        ``str`` or a list of Anthropic text blocks.
    """
    marks = getattr(prompt, "breakpoints", ())
    if not marks or not _PROMPT_CACHE_ENABLED:
        return str(prompt)
    eligible = [m for m in marks if prefix_chars + m >= min_chars]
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


def _apply_tool_cache_control(
    entries: list[dict[str, Any]], *, min_chars: int = _PROMPT_CACHE_MIN_CHARS
) -> list[dict[str, Any]]:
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
    if shown_tool_chars(entries) < min_chars:
        return entries
    marked = list(entries)
    marked[shown[-1]] = {**marked[shown[-1]], "cache_control": {"type": "ephemeral"}}
    return marked


def _build_prefix(
    entries: list[dict[str, Any]] | None,
    system_prompt: str,
    *,
    min_chars: int = _PROMPT_CACHE_MIN_CHARS,
) -> tuple[list[dict[str, Any]] | None, Any, int]:
    """Place the breakpoints of the part of a request that precedes the messages.

    Args:
        entries: The mapped ``tools`` entries, or ``None`` when there are none.
        system_prompt: The system prompt text.
        min_chars: The cacheable minimum for the target model.

    Returns:
        ``(tools, system, prefix_chars)``: the tool entries with their
        breakpoint, the ``system`` argument with its own (measured over tools
        plus system), and the serialized size of both, which is what a
        breakpoint further down the request has ahead of it.
    """
    tool_chars = shown_tool_chars(entries) if entries else 0
    marked = (
        _apply_tool_cache_control(entries, min_chars=min_chars) if entries else None
    )
    system_param = _build_system_param(
        system_prompt, prefix_chars=tool_chars, min_chars=min_chars
    )
    return marked, system_param, tool_chars + len(system_prompt or "")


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
    "_build_prefix",
    "_build_system_param",
    "_build_user_content",
    "_to_anthropic_tool_choice",
    "_to_anthropic_tools",
    "shown_tool_chars",
]
