"""Adapt a JSON Schema to the dialect Anthropic's structured outputs accept.

``output_config.format`` compiles the schema into a grammar, and the compiler
takes a narrower dialect than JSON Schema proper. A schema straight from
``model_json_schema()`` breaks it in two ways the moment a model has a nested
object or a length limit, and the request is rejected before a token is
generated::

    output_config.format.schema: For 'object' type, 'additionalProperties'
    must be explicitly set to false

* every object must say ``additionalProperties: false`` — Pydantic leaves it
  out unless the model forbids extras;
* numeric, string and most array constraints (``minimum``, ``maxLength``,
  ``maxItems``, ``minItems`` above 1, ...) are refused outright.

The adaptation is the one Anthropic's own SDK helpers apply: objects are
closed, an unsupported constraint is removed from the schema and restated in
the field's description (so the model still sees it), and ``oneOf`` becomes
``anyOf``. Nothing is lost on the way back: callers validate the answer against
the original model, so a removed constraint is still enforced — client side.

Unlike the OpenAI strict dialect (:mod:`baselith.core.services.llm._strict_schema`)
this one does not need every property in ``required``: Anthropic accepts
optional properties, and making them all required would only spend the
request's budget of optional parameters on nothing.
"""

from __future__ import annotations

from typing import Any

__all__ = ["json_schema_format", "to_anthropic_schema"]

#: String formats the grammar compiler knows; any other is advisory only.
_FORMATS = frozenset(
    {
        "date-time",
        "time",
        "date",
        "duration",
        "email",
        "hostname",
        "uri",
        "ipv4",
        "ipv6",
        "uuid",
    }
)

#: Scalar constraints the API refuses: removed and restated in the description.
_UNSUPPORTED_VALUES = frozenset(
    {
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "multipleOf",
        "minLength",
        "maxLength",
        "maxItems",
        "uniqueItems",
        "minProperties",
        "maxProperties",
        "minContains",
        "maxContains",
    }
)

#: Schema-valued keywords the API refuses: removed, named in the description.
_UNSUPPORTED_SCHEMAS = frozenset(
    {
        "not",
        "contains",
        "if",
        "then",
        "else",
        "patternProperties",
        "propertyNames",
        "dependentSchemas",
        "dependentRequired",
        "unevaluatedProperties",
        "unevaluatedItems",
    }
)

#: Beside ``anyOf`` only annotations may stay; anything else becomes a note.
_ANNOTATIONS = frozenset({"title", "description"})

_SCHEMA_MAPS = ("$defs", "definitions", "properties")
_SCHEMA_LISTS = ("anyOf", "allOf")


def to_anthropic_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of ``schema`` that Anthropic's grammar compiler accepts.

    Args:
        schema: A JSON Schema object, typically from ``model_json_schema()``.

    Returns:
        A new schema; the input is never mutated.
    """
    adapted: dict[str, Any] = _walk(schema)
    return adapted


def json_schema_format(schema: dict[str, Any]) -> dict[str, Any]:
    """The ``output_config.format`` value for a structured-output request."""
    return {"type": "json_schema", "schema": to_anthropic_schema(schema)}


def _walk(node: Any) -> Any:
    if isinstance(node, list):
        return [_walk(item) for item in node]
    if not isinstance(node, dict):
        return node

    # A reference stands alone: Pydantic puts `default` (and `title`) beside it
    # for a defaulted enum or nested model, and the referenced schema is the
    # contract anyway.
    if "$ref" in node:
        return {"$ref": node["$ref"]}

    out: dict[str, Any] = {}
    notes: list[str] = []
    for key, value in node.items():
        if key in _SCHEMA_MAPS and isinstance(value, dict):
            out[key] = {name: _walk(sub) for name, sub in value.items()}
        elif key in _SCHEMA_LISTS and isinstance(value, list):
            out[key] = [_walk(sub) for sub in value]
        elif key == "oneOf" and isinstance(value, list):
            out["anyOf"] = [_walk(sub) for sub in value]
        elif key == "items":
            out[key] = _walk(value)
        elif key in _UNSUPPORTED_VALUES:
            notes.append(f"{key}: {value}")
        elif key in _UNSUPPORTED_SCHEMAS:
            notes.append(key)
        elif key == "minItems" and value not in (0, 1):
            notes.append(f"minItems: {value}")
        elif key == "format" and value not in _FORMATS:
            notes.append(f"format: {value}")
        else:
            out[key] = value

    if "anyOf" in out:
        for key in [k for k in out if k != "anyOf" and k not in _ANNOTATIONS]:
            notes.append(f"{key}: {out.pop(key)}")

    if out.get("type") == "object" or isinstance(out.get("properties"), dict):
        extra = out.get("additionalProperties")
        if extra not in (None, False):
            # A map type: the compiler cannot express arbitrary keys, so the
            # model can only answer the keys that are listed (or `{}`).
            notes.append("additionalProperties")
        out["additionalProperties"] = False
        properties = out.get("properties")
        if isinstance(properties, dict) and isinstance(out.get("required"), list):
            out["required"] = [k for k in out["required"] if k in properties]

    if notes:
        described = out.get("description")
        note = "{" + ", ".join(notes) + "}"
        out["description"] = f"{described}\n\n{note}" if described else note
    return out
