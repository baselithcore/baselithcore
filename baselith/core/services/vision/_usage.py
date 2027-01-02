"""Token usage of the vision providers that are called over plain HTTP.

Their answers arrive as decoded JSON. The rules are those of the text
providers, applied to the same fields under their wire names.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from baselith.core.services.llm.usage import Usage, reported_model

__all__ = ["anthropic_usage", "gemini_usage"]


def anthropic_usage(data: dict[str, Any]) -> Usage:
    """Usage of a decoded Messages API answer."""
    raw = data.get("usage")
    return Usage.from_anthropic(
        SimpleNamespace(**raw) if isinstance(raw, dict) else None,
        model=reported_model(data),
    )


def gemini_usage(data: dict[str, Any]) -> Usage:
    """Usage of a decoded ``generateContent`` answer."""
    from baselith.core.services.llm.providers._gemini_response import (
        usage_from_gemini,
    )

    raw = data.get("usageMetadata")
    meta = raw if isinstance(raw, dict) else {}
    return usage_from_gemini(
        SimpleNamespace(
            model_version=data.get("modelVersion"),
            usage_metadata=SimpleNamespace(
                prompt_token_count=meta.get("promptTokenCount"),
                cached_content_token_count=meta.get("cachedContentTokenCount"),
                tool_use_prompt_token_count=meta.get("toolUsePromptTokenCount"),
                candidates_token_count=meta.get("candidatesTokenCount"),
                thoughts_token_count=meta.get("thoughtsTokenCount"),
            ),
        )
    )
