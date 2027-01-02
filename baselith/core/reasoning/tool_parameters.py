"""The JSON Schema of a tool's arguments, read off the callable behind it.

What the model is told a tool accepts, and what its arguments are checked
against (:mod:`baselith.core.reasoning.react_tool_gate`), is the same schema.
:mod:`baselith.core.reasoning.react_native` re-exports the two public functions.
"""

from __future__ import annotations

import inspect
import types
import typing
from collections.abc import Iterable, Mapping, Sequence
from typing import TYPE_CHECKING, Any

from baselith.core.observability.logging import get_logger

if TYPE_CHECKING:
    from baselith.core.reasoning.react_types import ToolDefinition
    from baselith.core.services.llm.tool_calling import LLMToolSpec

logger = get_logger(__name__)

__all__ = ["build_tool_specs", "infer_tool_parameters"]

# Scalars, most specific first: ``bool`` is a subclass of ``int``, so the
# identity/issubclass walk below must meet it earlier.
_SCALAR_JSON_TYPES: tuple[tuple[type, str], ...] = (
    (bool, "boolean"),
    (int, "integer"),
    (float, "number"),
    (str, "string"),
)

#: Bare annotation *names* → JSON type. Reached when a callable is defined
#: under ``from __future__ import annotations`` and the name cannot be
#: resolved back to an object (a local alias, a TYPE_CHECKING-only import), so
#: the shape has to be read off the text.
_TEXT_JSON_TYPES: dict[str, str] = {
    "str": "string",
    "int": "integer",
    "float": "number",
    "bool": "boolean",
    "dict": "object",
    "mapping": "object",
    "mutablemapping": "object",
    "ordereddict": "object",
    "defaultdict": "object",
    "typeddict": "object",
    "list": "array",
    "tuple": "array",
    "set": "array",
    "frozenset": "array",
    "sequence": "array",
    "mutablesequence": "array",
    "iterable": "array",
    "collection": "array",
}


def _resolved_hints(fn: Any) -> dict[str, Any]:
    """Real annotation objects for ``fn``, or ``{}`` when they cannot resolve.

    ``get_type_hints`` is what turns the *string* annotations a module with
    ``from __future__ import annotations`` produces back into types. It raises
    on any name it cannot import, and it raises for the whole signature, so a
    failure falls back to reading the remaining annotations as text.
    """
    try:
        return typing.get_type_hints(fn)
    except Exception as exc:
        logger.debug(
            "tool_annotations_unresolved fn=%s error=%s; reading them as text",
            getattr(fn, "__name__", fn),
            exc,
        )
        return {}


def _unwrap_optional(annotation: Any) -> tuple[Any, bool]:
    """``(inner, is_optional)`` for ``X | None`` / ``Optional[X]``.

    A parameter typed ``X | None`` is optional by declaration even without a
    default, and its JSON type is X's — describing it as required, or as the
    union, refuses calls the tool would have accepted.
    """
    origin = typing.get_origin(annotation)
    if origin is not typing.Union and origin is not types.UnionType:
        return annotation, False
    args = typing.get_args(annotation)
    non_none = [arg for arg in args if arg is not type(None)]
    optional = len(non_none) != len(args)
    if len(non_none) == 1:
        return non_none[0], optional
    # A genuine multi-type union has no single JSON type: leave it
    # unconstrained rather than pick one of its members.
    return None, optional


def _json_type_of(annotation: Any) -> str | None:
    """JSON-Schema type for a resolved annotation, or None when unconstrained.

    ``None`` is a deliberate answer, not a failure: an unconstrained property
    accepts whatever the tool would have accepted, while a wrong guess now
    *refuses* a correct call (inferred schemas are closed to extra keys and
    their types are enforced).
    """
    if annotation is None or annotation is type(None) or annotation is Any:
        return None
    origin = typing.get_origin(annotation) or annotation
    if not isinstance(origin, type):
        return None
    for base, json_type in _SCALAR_JSON_TYPES:
        if origin is base:
            return json_type
    try:
        # str is a Sequence; ask about it before the container checks.
        if issubclass(origin, str):
            return "string"
        if issubclass(origin, Mapping):
            return "object"
        if issubclass(origin, Sequence | set | frozenset) and not issubclass(
            origin, bytes | bytearray
        ):
            return "array"
        for base, json_type in _SCALAR_JSON_TYPES:
            if issubclass(origin, base):
                return json_type
    except TypeError:  # pragma: no cover - exotic metaclasses
        return None
    return None


def _json_type_of_text(text: str) -> tuple[str | None, bool]:
    """``(json type, is_optional)`` read off a textual annotation."""
    cleaned = text.strip()
    optional = False
    if cleaned.lower().startswith("optional[") and cleaned.endswith("]"):
        cleaned = cleaned[len("optional[") : -1].strip()
        optional = True
    elif "|" in cleaned:
        parts = [part.strip() for part in cleaned.split("|")]
        named = [p for p in parts if p.lower() not in ("none", "nonetype")]
        optional = len(named) != len(parts)
        cleaned = named[0] if len(named) == 1 else ""
    # ``typing.Dict[str, int]`` / ``t.Mapping[...]`` → the bare container name.
    base = cleaned.split("[", 1)[0].strip().rsplit(".", 1)[-1]
    return _TEXT_JSON_TYPES.get(base.lower()), optional


def _describe_parameter(annotation: Any, empty: Any) -> tuple[str | None, bool]:
    """``(json type, is_optional)`` for one parameter's annotation."""
    if annotation is empty:
        return None, False
    if isinstance(annotation, str):
        return _json_type_of_text(annotation)
    inner, optional = _unwrap_optional(annotation)
    return _json_type_of(inner), optional


def infer_tool_parameters(tool: ToolDefinition) -> dict[str, Any]:
    """Return the JSON-Schema object describing *tool*'s arguments.

    An explicit ``tool.parameters`` wins. Otherwise the schema is inferred
    from the callable's signature: each named parameter becomes a property
    whose JSON type is read from its annotation, and parameters that are
    neither defaulted nor optional-typed are required. Uninspectable callables
    get the permissive ``{"type": "object"}``.

    An annotation the runtime cannot place gets a property with **no** type.
    That matters more than it used to: the schema is no longer advisory —
    :mod:`baselith.core.reasoning.react_tool_gate` validates against it and closes
    inferred schemas to unknown keys — so an over-confident guess rejects calls
    the tool would happily have served, while an unconstrained property costs
    only the check it never makes.
    """
    if tool.parameters is not None:
        return tool.parameters

    try:
        signature = inspect.signature(tool.fn)
    except (TypeError, ValueError):
        return {"type": "object"}

    hints = _resolved_hints(tool.fn)
    properties: dict[str, Any] = {}
    required: list[str] = []
    for name, param in signature.parameters.items():
        if param.kind in (param.VAR_POSITIONAL, param.VAR_KEYWORD):
            continue
        annotation = hints.get(name, param.annotation)
        json_type, optional = _describe_parameter(annotation, param.empty)
        properties[name] = {"type": json_type} if json_type else {}
        if param.default is param.empty and not optional:
            required.append(name)

    schema: dict[str, Any] = {"type": "object", "properties": properties}
    if required:
        schema["required"] = required
    return schema


def build_tool_specs(tools: Iterable[ToolDefinition]) -> list[LLMToolSpec]:
    """Adapt :class:`ToolDefinition` objects to native ``LLMToolSpec``s."""
    from baselith.core.services.llm.tool_calling import LLMToolSpec

    return [
        LLMToolSpec(
            name=tool.name,
            description=tool.description,
            parameters=infer_tool_parameters(tool),
            deferred=tool.searchable,
        )
        for tool in tools
    ]
