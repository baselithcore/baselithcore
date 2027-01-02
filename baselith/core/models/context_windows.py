"""Context-window size per model, as the vendors publish it.

A model that is not listed answers ``None``: its window is unknown, and a
caller that needs a number has to say what it assumes. Ids resolve like the
pricing rows do (:func:`baselith.core.models.pricing.model_row`): vendor
prefixes, release dates and Bedrock versions are the same model, anything else
is a new one.

Read on 2027-01-02 from:

* Anthropic: https://platform.claude.com/docs/en/models/overview
* OpenAI: https://developers.openai.com/api/docs/models (one page per model)
* Google: https://aistudio.google.com/docs/models (one page per model; the
  input token limit)
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Final

from baselith.core.models.pricing import model_row

__all__ = ["CONTEXT_WINDOWS", "known_context_window"]


def _sized(tokens: int, *models: str) -> dict[str, int]:
    return dict.fromkeys(models, tokens)


CONTEXT_WINDOWS: Final[Mapping[str, int]] = {
    **_sized(
        1_000_000,
        "claude-fable-5-2",
        "claude-fable-5-1",
        "claude-fable-5",
        "claude-mythos-5-2",
        "claude-mythos-5-1",
        "claude-mythos-5",
        "claude-opus-5-6",
        "claude-opus-5-5",
        "claude-opus-5",
        "claude-opus-4-8",
        "claude-opus-4-7",
        "claude-opus-4-6",
        "claude-sonnet-5-6",
        "claude-sonnet-5-5",
        "claude-sonnet-5",
        "claude-sonnet-4-6",
        "claude-haiku-5-5",
    ),
    **_sized(200_000, "claude-haiku-4-5", "claude-opus-4-5", "claude-sonnet-4-5"),
    **_sized(
        1_050_000,
        "gpt-6.3-astra",
        "gpt-6.2-astra",
        "gpt-6-astra",
        "gpt-6.2-sol",
        "gpt-6.1-sol",
        "gpt-6-sol",
        "gpt-6.1-terra",
        "gpt-6-luna",
        "gpt-5.6-sol",
        "gpt-5.6-terra",
        "gpt-5.6-luna",
        "gpt-5.5",
        "gpt-5.5-pro",
        "gpt-5.4",
        "gpt-5.4-pro",
    ),
    **_sized(
        400_000,
        "gpt-5.4-mini",
        "gpt-5.4-nano",
        "gpt-5.2",
        "gpt-5.2-pro",
        "gpt-5.1",
        "gpt-5",
    ),
    **_sized(
        1_047_576,
        "gpt-4.1",
        "gpt-4.1-mini",
        "gpt-4.1-2025-04-14",
        "gpt-4.1-mini-2025-04-14",
    ),
    **_sized(
        128_000,
        "gpt-4o",
        "gpt-4o-mini",
        "gpt-4o-2024-08-06",
        "gpt-4o-mini-2024-07-18",
        "gpt-4o-audio-preview",
    ),
    **_sized(
        1_048_576,
        "gemini-4-carbon",
        "gemini-4-neon",
        "gemini-4-hydrogen",
        "gemini-4-argon",
        "gemini-helium",
        "gemini-3.8-flash",
        "gemini-3.6-flash",
        "gemini-3.5-flash-lite",
        "gemini-3.1-flash-lite",
        "gemini-3.1-pro-preview",
        "gemini-3-flash-preview",
        "gemini-2.5-pro",
        "gemini-2.5-flash",
        "gemini-2.5-flash-lite",
    ),
}


def known_context_window(model: str) -> int | None:
    """The published context window of *model*, in tokens.

    Args:
        model: A model id in any serving backend's spelling.

    Returns:
        int | None: ``None`` when the model is not in :data:`CONTEXT_WINDOWS`.
    """
    return model_row(model, CONTEXT_WINDOWS)
