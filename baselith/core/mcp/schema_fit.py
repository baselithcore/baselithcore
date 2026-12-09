"""Fit an already-cleaned MCP tool schema into the byte budget.

The cleaner shrinks a schema first by tightening its caps (prose, enum values,
examples); only a schema that is still over the budget after that reaches this
module. It keeps what a caller needs to use the tool: the root ``type``, and as
many of the root ``properties`` as fit, **in their original order**, the required
ones first so that the one parameter a tool cannot run without is the last to go.
A property that does not fit is skipped and the next one is tried, so one outlier
does not take the rest with it.
"""

from __future__ import annotations

import json
from typing import Any, Final

__all__ = ["fit_properties", "schema_size"]

#: Root keywords other keywords point into; without them a ``$ref`` dangles.
_REFERENCED: Final = ("$defs", "definitions")


def schema_size(schema: Any) -> int:
    """The UTF-8 size of *schema* serialised as JSON (what a model is sent)."""
    return len(json.dumps(schema, ensure_ascii=False, default=str).encode("utf-8"))


def fit_properties(cleaned: dict[str, Any], budget: int) -> dict[str, Any]:
    """*cleaned* cut so that, as JSON, it is at most *budget* bytes.

    The other root keywords (``$defs``, combinators, ``if``/``then``/``else``) are
    kept while the bare skeleton fits with them; when it does not, the schema falls
    back to ``{"type": "object"}`` plus the properties that fit, and a property
    that pointed into a dropped ``$defs`` goes with them.

    Args:
        cleaned: A schema the allowlist walk already cleaned.
        budget: The most bytes the result may take.

    Returns:
        A schema of at most *budget* bytes whenever the bare ``{"type": "object"}``
        fits, always with ``type: object``.
    """
    raw = cleaned.get("properties")
    properties: dict[str, Any] = raw if isinstance(raw, dict) else {}
    listed = cleaned.get("required")
    required = [n for n in listed if isinstance(n, str)] if listed else []

    base = {k: v for k, v in cleaned.items() if k not in ("properties", "required")}
    base["type"] = "object"
    dangling = False
    if schema_size({**base, "properties": {}}) > budget:
        dangling = any(key in base for key in _REFERENCED)
        base = {"type": "object"}

    def build(names: set[str]) -> dict[str, Any]:
        built: dict[str, Any] = {
            **base,
            "properties": {n: p for n, p in properties.items() if n in names},
        }
        survivors = [n for n in required if n in names]
        if survivors:
            built["required"] = survivors
        return built

    kept: set[str] = set()
    for name in [*(n for n in properties if n in required), *properties]:
        if name in kept or (dangling and '"$ref"' in json.dumps(properties[name])):
            continue
        if schema_size(build(kept | {name})) <= budget:
            kept.add(name)
    return build(kept)
