"""Request limits and answer text for Anthropic's raw Messages calls.

The current Claude families think before they answer unless told otherwise, and
decide per request whether to. That has two consequences for a caller that asks
for a short answer:

* the answer's ``content`` may open with a ``thinking`` block, so the text is
  not necessarily the first block;
* ``max_tokens`` covers the thinking **and** the answer, so a cap sized for the
  answer alone can be spent before a word of it is written.

Shared by the image and document backends; pure, so it tests without a client.
"""

from __future__ import annotations

from typing import Any

from baselith.core.services.llm.model_capabilities import (
    ThinkingMode,
    capabilities_for,
    clamp_effort,
    clamp_max_tokens,
)

__all__ = [
    "THINKING_HEADROOM_TOKENS",
    "answer_text",
    "joined_text",
    "output_limits",
]

#: Room for the thinking on top of the caller's cap, which sizes the answer.
#: A ceiling, not a spend: a request that does not think never uses it.
THINKING_HEADROOM_TOKENS = 4096


def output_limits(
    model: str, max_tokens: int, effort: str | None = None
) -> dict[str, Any]:
    """The ``max_tokens`` (and effort) part of a Messages request.

    Args:
        model: Target model id.
        max_tokens: The caller's cap on the visible answer.
        effort: Requested effort tier; dropped on a family without one.

    Returns:
        dict: ``max_tokens``, grown by the thinking head-room on a family that
        thinks by default, plus ``output_config`` when an effort applies.
    """
    limits: dict[str, Any] = {"max_tokens": max_tokens}
    if capabilities_for(model).thinking_mode is ThinkingMode.ADAPTIVE:
        limits["max_tokens"] = clamp_max_tokens(
            model, max_tokens + THINKING_HEADROOM_TOKENS
        )
    tier = clamp_effort(model, effort)
    if tier is not None:
        limits["output_config"] = {"effort": tier}
    return limits


def joined_text(data: dict[str, Any]) -> str:
    """The text blocks of a Messages response, joined; empty when there is none.

    Args:
        data: The decoded response body.

    Returns:
        str: The text, thinking blocks left out.
    """
    return "".join(
        block["text"]
        for block in data.get("content") or []
        if isinstance(block, dict) and isinstance(block.get("text"), str)
    )


def answer_text(data: dict[str, Any]) -> str:
    """The visible answer of a Messages response: its text blocks, joined.

    Args:
        data: The decoded response body.

    Returns:
        str: The text, thinking blocks left out.

    Raises:
        ValueError: The response carries no text; the message names the
            ``stop_reason`` (``max_tokens``, ``refusal``…).
    """
    text = joined_text(data)
    if not text:
        raise ValueError(
            f"Anthropic answered no text (stop_reason={data.get('stop_reason')})"
        )
    return text
