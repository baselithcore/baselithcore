"""The compiled argument validator of a tool, built once.

Every model-written tool call is checked against the tool's JSON Schema.
``jsonschema.validate`` re-resolves the dialect, re-checks the *schema* and
builds a new validator on each call: 446 µs per call, where checking the
arguments against a validator that already exists takes 4.3 µs. A tool's schema
does not change from one call to the next, so the validator is built on the
first call and kept on the :class:`~baselith.core.reasoning.react_types.ToolDefinition`.

What it is keyed on, so it never outlives the schema it was built from:

* the **callable**, held by reference and compared with ``is``: an inferred
  schema (and its closing to unknown keys) is a function of the signature, and
  holding the reference means the callable's id cannot be reused by another;
* the **declared parameters**, by value: a tool whose ``parameters`` is
  reassigned *or edited in place* is rebuilt on its next call.
"""

from __future__ import annotations

import inspect
import json
from typing import TYPE_CHECKING, Any

from baselith.core.observability.logging import get_logger

if TYPE_CHECKING:
    from baselith.core.reasoning.react_types import ToolDefinition

logger = get_logger(__name__)

__all__ = ["arguments_validator"]


def _accepts_extra_kwargs(fn: Any) -> bool:
    """Whether ``fn`` really would swallow keys its signature does not name."""
    try:
        signature = inspect.signature(fn)
    except (TypeError, ValueError):  # builtins, C callables, mocks
        return True
    return any(
        p.kind is inspect.Parameter.VAR_KEYWORD for p in signature.parameters.values()
    )


def _strictened(tool: ToolDefinition, schema: dict[str, Any]) -> dict[str, Any]:
    """Close an *inferred* schema to extra keys.

    An inferred schema mirrors the callable's signature exactly, so a key it
    does not name is one the call will reject anyway — as a bare ``TypeError``
    raised *after* the invocation consumed an approval, a rate-limit slot and a
    tool-call budget entry. Refusing it up front turns a hallucinated argument
    into a message the model can correct on its next turn.

    Two schemas are deliberately left alone: one the tool author declared
    (``parameters`` is their contract, and tightening it would change their
    meaning) and one whose callable takes ``**kwargs`` (which genuinely does
    accept extra keys).
    """
    if tool.parameters is not None or _accepts_extra_kwargs(tool.fn):
        return schema
    if "additionalProperties" in schema:
        return schema
    return {**schema, "additionalProperties": False}


def _declared_token(tool: ToolDefinition) -> str | None:
    """The declared parameters as comparable text; ``None`` when there are none.

    Raises:
        TypeError: The parameters cannot be reduced to text (the caller then
            does not cache).
    """
    if tool.parameters is None:
        return None
    return json.dumps(tool.parameters, sort_keys=True, default=repr)


def _build(tool: ToolDefinition) -> Any | None:
    """A validator for ``tool``'s arguments, or ``None`` when nothing is checked."""
    schema = tool.json_schema()
    # A schema with no ``properties`` — a permissive ``{"type": "object"}`` from
    # an uninspectable callable, or a ``**kwargs``-only tool — describes nothing
    # to check against, so nothing here is validated. That is not a gap being
    # tolerated: there is no declared contract to hold the model to, and
    # inventing one would reject calls the tool would have accepted.
    if not isinstance(schema, dict) or not schema.get("properties"):
        return None
    try:
        import jsonschema
    except ImportError:  # pragma: no cover - jsonschema is a hard dependency
        logger.debug("jsonschema unavailable; skipping tool argument validation")
        return None
    strict = _strictened(tool, schema)
    try:
        validator_class = jsonschema.validators.validator_for(strict)
        validator_class.check_schema(strict)
    except jsonschema.SchemaError as exc:  # pragma: no cover - malformed tool
        logger.warning("Tool '%s' declares an invalid schema: %s", tool.name, exc)
        return None
    return validator_class(strict)


def arguments_validator(tool: ToolDefinition) -> Any | None:
    """The validator for ``tool``'s arguments, built on first use and kept.

    Args:
        tool: The tool about to be invoked.

    Returns:
        A ``jsonschema`` validator, or ``None`` when the tool declares nothing
        to validate against.
    """
    try:
        token = _declared_token(tool)
    except (TypeError, ValueError):
        return _build(tool)  # parameters that are not plain data: never cached
    held = tool._validator_cache
    if held is not None and held[0] is tool.fn and held[1] == token:
        return held[2]
    validator = _build(tool)
    tool._validator_cache = (tool.fn, token, validator)
    return validator
