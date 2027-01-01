"""Request shaping for the OpenAI Responses provider (pure, no client).

What differs from Chat Completions, and is therefore decided here:

* the system prompt is ``instructions``; the conversation is ``input`` items;
* tools are flat (``{"type": "function", "name", ...}``) and ``strict`` is
  sent **explicitly**: omitted, the Responses API tries strict mode and
  silently falls back, where Chat Completions is non-strict by default;
* structured output is ``text.format``, not ``response_format``;
* the output cap is ``max_output_tokens`` and it **includes reasoning tokens**,
  with a floor of 16 the API enforces;
* every call is stateless: ``store=false``, no ``previous_response_id``. A
  tenant's prompts are not kept in OpenAI's stored responses, and the neutral
  history already replays what the model needs;
* reasoning effort is ``reasoning.effort``. This is the one OpenAI path that
  honours the cross-provider per-call ``effort`` hint.

Only a fixed set of caller kwargs is forwarded. The SDK's ``create`` has named
parameters and raises ``TypeError`` for anything else, so an unknown kwarg
(another provider's) is dropped rather than passed through.
"""

from __future__ import annotations

from typing import Any

from baselith.core.services.llm.providers._openai_mapping import response_format_kwarg
from baselith.core.services.llm.providers._openai_request import (
    _NON_REASONING,
    _REASONING,
    apply_reasoning_defaults,
    token_cap,
)
from baselith.core.services.llm.providers._unsupported import report_unsupported
from baselith.core.services.llm.tool_calling import (
    LLMToolSpec,
    ResponseFormat,
    ToolChoice,
)

__all__ = [
    "MIN_OUTPUT_TOKENS",
    "build_request",
    "effort_for",
    "to_responses_tool_choice",
    "to_responses_tools",
]

#: The smallest ``max_output_tokens`` the API accepts. A caller capping a short
#: classification answer at 5 tokens is legal on Chat Completions and an HTTP
#: 400 here, so the cap is raised to the floor.
MIN_OUTPUT_TOKENS = 16

#: Per-call ``effort`` tiers (``off/low/medium/high/xhigh/max``) mapped to
#: ``reasoning.effort``. ``max`` is sent as ``xhigh``: which models take ``max``
#: is per model, and a value a model rejects is an HTTP 400 on the whole call.
_EFFORT_TO_REASONING = {
    "off": "none",
    "none": "none",
    "minimal": "minimal",
    "low": "low",
    "medium": "medium",
    "high": "high",
    "xhigh": "xhigh",
    "max": "xhigh",
}

#: Caller kwargs sent on as they are. Everything else is the caller's concern
#: or another provider's (``system``, ``effort``, ``usage_sink``, ...).
_PASSTHROUGH = ("temperature", "top_p", "extra_body")

#: ``include`` value that returns the encrypted reasoning items needed to
#: replay a stateless turn. Current docs say it is returned by default with
#: ``store=false`` and the value is legacy; it is still accepted, and sent only
#: to the reasoning families where it means something.
_ENCRYPTED_REASONING = "reasoning.encrypted_content"


def to_responses_tools(tools: list[LLMToolSpec]) -> list[dict[str, Any]]:
    """Map neutral tool specs to flat Responses ``function`` tools."""
    return [
        {
            "type": "function",
            "name": spec.name,
            "description": spec.description,
            "parameters": spec.parameters or {"type": "object"},
            # Always explicit; see the module docstring.
            "strict": bool(spec.strict),
        }
        for spec in tools
    ]


def to_responses_tool_choice(choice: ToolChoice) -> Any:
    """Map a neutral :class:`ToolChoice` to the Responses ``tool_choice``."""
    if choice.mode == "tool":
        return {"type": "function", "name": choice.name}
    if choice.mode == "any":
        return "required"
    return choice.mode  # "auto" | "none"


def effort_for(kwargs: dict[str, Any], default: str | None, model: str) -> str | None:
    """The ``reasoning.effort`` to send, or ``None`` to send none.

    Precedence: a caller-supplied ``reasoning_effort`` (as given), then the
    per-call ``effort`` hint, then the provider default
    (``LLM_OPENAI_REASONING_EFFORT``). Never for the families that predate
    reasoning, which answer HTTP 400 to the field.

    Args:
        kwargs: Caller kwargs.
        default: The provider-level default.
        model: Target model id.

    Returns:
        The effort string, or ``None``.
    """
    if _NON_REASONING.match(model):
        return None
    explicit = kwargs.get("reasoning_effort")
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()
    hint = kwargs.get("effort")
    if hint is not None:
        # An ``EffortLevel`` is a ``str`` enum; either spelling is accepted.
        name = str(getattr(hint, "value", hint)).strip().lower()
        mapped = _EFFORT_TO_REASONING.get(name)
        if mapped:
            return mapped
    return default or None


def _text_format(
    response_format: ResponseFormat | None, json_mode: bool
) -> dict[str, Any] | None:
    """The ``text`` request field for a structured-output or JSON-mode request."""
    if response_format is not None:
        schema = response_format_kwarg(response_format)["json_schema"]
        return {"format": {"type": "json_schema", **schema}}
    if json_mode:
        return {"format": {"type": "json_object"}}
    return None


def build_request(
    items: list[dict[str, Any]],
    model: str,
    *,
    instructions: str | None,
    tools: list[LLMToolSpec] | None,
    tool_choice: ToolChoice | None,
    response_format: ResponseFormat | None,
    json_mode: bool,
    kwargs: dict[str, Any],
    default_effort: str | None,
) -> dict[str, Any]:
    """Shape the keyword arguments of one ``responses.create`` call.

    Args:
        items: The ``input`` items.
        model: Target model id.
        instructions: System prompt, when there is one.
        tools: Tools the model may call.
        tool_choice: Selection policy; only sent when tools are.
        response_format: Structured-output constraint.
        json_mode: Request a JSON object (ignored when *response_format* is set).
        kwargs: Caller kwargs (``temperature``, ``max_tokens``, ``effort``,
            ``reasoning_effort``, ``extra_body`` ...).
        default_effort: The provider-level ``reasoning.effort`` default.

    Returns:
        dict: Keyword arguments for ``client.responses.create``.
    """
    request: dict[str, Any] = {
        "model": model,
        "input": items,
        # Stateless on purpose: nothing is stored provider-side, nothing is
        # chained with ``previous_response_id``.
        "store": False,
    }
    if instructions:
        request["instructions"] = instructions
    for name in _PASSTHROUGH:
        if kwargs.get(name) is not None:
            request[name] = kwargs[name]
    if kwargs.get("seed") is not None:  # no such field in this API
        report_unsupported("openai", model, ["seed"])
    cap = token_cap(kwargs)
    if cap:
        request["max_output_tokens"] = max(cap, MIN_OUTPUT_TOKENS)
    if tools:
        request["tools"] = to_responses_tools(tools)
        request["tool_choice"] = to_responses_tool_choice(
            tool_choice or ToolChoice(mode="auto")
        )
    text = _text_format(response_format, json_mode)
    if text is not None:
        request["text"] = text
    effort = effort_for(kwargs, default_effort, model)
    if effort:
        request["reasoning"] = {"effort": effort}
    if _REASONING.match(model):
        request["include"] = [_ENCRYPTED_REASONING]
    # A reasoning model answers 400 to any temperature but the default.
    return apply_reasoning_defaults(request, model, None)
