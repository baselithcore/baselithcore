"""A tool's argument validator is built once, and says what ``jsonschema.validate`` said.

``jsonschema.validate`` re-resolves the dialect, re-checks the schema and builds
a validator on every call: 446 µs, against 4.3 µs for a validator that already
exists. The validator is now kept on the tool, keyed on the callable and on the
declared parameters, so it is rebuilt exactly when the schema it came from has
changed and the model sees the same message as before.
"""

from __future__ import annotations

import dataclasses
import time
from typing import Any

import jsonschema
import pytest

from baselith.core.reasoning import react_schema
from baselith.core.reasoning.react_tool_gate import (
    ToolArgumentError,
    validate_arguments,
)
from baselith.core.reasoning.react_types import ToolDefinition

pytestmark = pytest.mark.unit


async def search(q: str, limit: int = 5, tags: list[str] | None = None) -> str:
    """search"""
    return q


def inferred() -> ToolDefinition:
    return ToolDefinition(name="search", fn=search, description="d")


def declared() -> ToolDefinition:
    return ToolDefinition(
        name="declared",
        fn=search,
        description="d",
        parameters={
            "type": "object",
            "properties": {"q": {"type": "string"}, "n": {"type": "integer"}},
            "required": ["q"],
        },
    )


def _old_message(tool: ToolDefinition, arguments: dict[str, Any]) -> str | None:
    """What the validation said before the cache: ``jsonschema.validate`` per call."""
    schema = tool.json_schema()
    if not isinstance(schema, dict) or not schema.get("properties"):
        return None
    try:
        jsonschema.validate(
            instance=arguments, schema=react_schema._strictened(tool, schema)
        )
    except jsonschema.ValidationError as exc:
        path = ".".join(str(p) for p in exc.absolute_path) or "<arguments>"
        return f"{path}: {exc.message}"
    return None


def _new_message(tool: ToolDefinition, arguments: dict[str, Any]) -> str | None:
    try:
        validate_arguments(tool, arguments)
    except ToolArgumentError as exc:
        return str(exc)
    return None


CASES: list[dict[str, Any]] = [
    {"q": "hello"},
    {"q": "hello", "limit": 3, "tags": ["a", "b"]},
    {},
    {"q": 5},
    {"q": "x", "limit": "many"},
    {"q": "x", "tags": "not-a-list"},
    {"q": "x", "tags": [1, 2]},
    {"q": "x", "invented": True},
    {"limit": 2, "other": 1},
    {"q": None},
    {"q": "x", "n": "7"},
    {"q": "x", "n": 7, "extra": 1},
]


@pytest.mark.parametrize("make", [inferred, declared], ids=["inferred", "declared"])
@pytest.mark.parametrize("arguments", CASES)
def test_the_message_is_the_one_jsonschema_validate_gave(
    make: Any, arguments: dict[str, Any]
) -> None:
    tool = make()

    assert _new_message(tool, arguments) == _old_message(tool, arguments)
    # and the second call, answered from the kept validator
    assert _new_message(tool, arguments) == _old_message(tool, arguments)


def test_the_validator_is_built_once(monkeypatch: pytest.MonkeyPatch) -> None:
    builds = 0
    real = react_schema._build

    def counting(tool: ToolDefinition) -> Any:
        nonlocal builds
        builds += 1
        return real(tool)

    monkeypatch.setattr(react_schema, "_build", counting)
    tool = inferred()

    for _ in range(50):
        validate_arguments(tool, {"q": "x"})

    assert builds == 1


def test_reassigning_the_parameters_rebuilds_it() -> None:
    tool = declared()
    assert _new_message(tool, {"q": "x", "n": "7"}) is not None

    tool.parameters = {
        "type": "object",
        "properties": {"q": {"type": "string"}, "n": {"type": "string"}},
    }

    assert _new_message(tool, {"q": "x", "n": "7"}) is None


def test_editing_the_parameters_in_place_rebuilds_it() -> None:
    tool = declared()
    assert _new_message(tool, {"q": "x", "n": "7"}) is not None

    assert tool.parameters is not None
    tool.parameters["properties"]["n"] = {"type": "string"}

    assert _new_message(tool, {"q": "x", "n": "7"}) is None


def test_replacing_the_callable_rebuilds_it() -> None:
    tool = inferred()
    assert _new_message(tool, {"q": "x", "extra": 1}) is not None

    async def accepts_anything(**kwargs: Any) -> str:
        return "ok"

    tool.fn = accepts_anything

    assert _new_message(tool, {"q": "x", "extra": 1}) is None


def test_a_tool_with_nothing_to_validate_stays_unvalidated() -> None:
    async def anything(**kwargs: Any) -> str:
        return "ok"

    tool = ToolDefinition(name="any", fn=anything, description="d")

    assert _new_message(tool, {"whatever": object()}) is None
    assert tool._validator_cache is not None and tool._validator_cache[2] is None


def test_a_copy_does_not_share_the_kept_validator() -> None:
    tool = declared()
    validate_arguments(tool, {"q": "x"})
    twin = dataclasses.replace(tool, parameters={"type": "object", "properties": {}})

    assert twin._validator_cache is None
    assert tool._validator_cache is not None


def test_the_kept_validator_is_not_part_of_the_tools_identity() -> None:
    first, second = declared(), declared()
    validate_arguments(first, {"q": "x"})

    assert first == second
    assert "_validator_cache" not in repr(first)


def test_an_invalid_declared_schema_is_skipped_not_raised(
    caplog: pytest.LogCaptureFixture,
) -> None:
    tool = ToolDefinition(
        name="broken",
        fn=search,
        description="d",
        parameters={"type": "object", "properties": {"q": {"type": "nonsense"}}},
    )

    assert _new_message(tool, {"q": "x"}) is None


def test_parameters_that_are_not_plain_data_still_validate() -> None:
    params: dict[str, Any] = {
        "type": "object",
        "properties": {"q": {"type": "string"}},
        "x-meta": object(),
    }
    tool = ToolDefinition(name="odd", fn=search, description="d", parameters=params)

    assert _new_message(tool, {"q": 3}) is not None
    assert _new_message(tool, {"q": "ok"}) is None


def test_a_kept_validator_is_much_cheaper_than_validating_afresh() -> None:
    tool = declared()
    arguments = {"q": "x", "n": 3}
    validate_arguments(tool, arguments)

    started = time.perf_counter()
    for _ in range(200):
        validate_arguments(tool, arguments)
    kept = time.perf_counter() - started
    started = time.perf_counter()
    for _ in range(200):
        _old_message(tool, arguments)
    fresh = time.perf_counter() - started

    assert kept * 3 < fresh
