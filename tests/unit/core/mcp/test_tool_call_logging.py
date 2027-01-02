"""An inbound ``tools/call`` logs which tool ran, never what it was given.

Tool arguments are caller data and routinely carry credentials, personal data
and whole documents. The call is logged at INFO, so the line leaves the
process (aggregators, Sentry breadcrumbs); it names the tool, how many
arguments there were and a short digest that correlates repeat calls, and no
value.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

import pytest

import baselith.core.mcp.tool_handlers as tool_handlers_module
import baselith.core.mcp.tool_results as tool_results_module
from baselith.core.mcp.server import MCPServer

pytestmark = [pytest.mark.unit]

# Assembled at runtime so a static analyser does not read the test's fake
# credential as real sensitive data; the assertions still look for it.
SECRET = "hunter2-" + "Zx9qWert7"
PERSON = "Ada " + "Lovelace"


class _Recorder:
    def __init__(self) -> None:
        self.events: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    def __getattr__(self, level: str) -> Any:
        def log(event: str, *args: Any, **fields: Any) -> None:
            self.events.append((level, (event, *args), fields))

        return log


def _server() -> MCPServer:
    server = MCPServer()

    @server.tool(
        name="lookup",
        description="Look something up",
        category="read_only",
        input_schema={
            "type": "object",
            "properties": {
                "password": {"type": "string"},
                "person": {"type": "string"},
                "nested": {"type": "object"},
            },
            "required": ["password", "person", "nested"],
        },
    )
    async def lookup(password: str, person: str, nested: dict[str, Any]) -> str:
        return "ok"

    return server


async def _call(server: MCPServer, arguments: dict[str, Any]) -> dict[str, Any]:
    response = await server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "lookup", "arguments": arguments},
        }
    )
    assert response is not None
    return response


async def test_the_call_log_carries_no_argument_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorder = _Recorder()
    monkeypatch.setattr(tool_handlers_module, "logger", recorder)
    arguments = {"password": SECRET, "person": PERSON, "nested": {"key": SECRET}}

    response = await _call(_server(), arguments)

    assert response["result"]["isError"] is False
    rendered = repr(recorder.events)
    assert SECRET not in rendered
    assert PERSON not in rendered


async def test_the_call_log_names_the_tool_the_count_and_a_digest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorder = _Recorder()
    monkeypatch.setattr(tool_handlers_module, "logger", recorder)
    arguments = {"password": SECRET, "person": PERSON, "nested": {"key": SECRET}}

    await _call(_server(), arguments)

    calls = [f for _, e, f in recorder.events if e[0] == "mcp_tool_call"]
    assert len(calls) == 1
    expected = tool_handlers_module.arguments_digest(arguments)
    assert len(expected) == 12
    assert calls[0] == {
        "tool_name": "lookup",
        "argument_count": 3,
        "arguments_digest": expected,
    }


async def test_the_digest_correlates_equal_arguments_and_tells_others_apart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorder = _Recorder()
    monkeypatch.setattr(tool_handlers_module, "logger", recorder)
    server = _server()
    base = {"password": SECRET, "person": PERSON, "nested": {}}

    await _call(server, base)
    await _call(server, {"nested": {}, "person": PERSON, "password": SECRET})
    await _call(server, {**base, "person": "someone else"})

    digests = [
        f["arguments_digest"] for _, e, f in recorder.events if e[0] == "mcp_tool_call"
    ]
    assert digests[0] == digests[1]
    assert digests[0] != digests[2]


async def test_an_unserialisable_argument_does_not_break_the_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from baselith.core.mcp.tool_handlers import arguments_digest

    class Opaque:
        def __repr__(self) -> str:
            return "Opaque(" + SECRET + ")"

    # ``default=str`` renders it, and a cyclic structure cannot be rendered at
    # all: neither may raise out of a log statement.
    assert len(arguments_digest({"x": Opaque()})) == 12
    cyclic: dict[str, Any] = {}
    cyclic["self"] = cyclic
    assert len(arguments_digest(cyclic)) == 12


async def test_the_schema_violation_log_carries_no_tool_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``str(ValidationError)`` embeds the offending instance, i.e. the output."""
    recorder = _Recorder()
    # Logged where the result is shaped.
    monkeypatch.setattr(tool_results_module, "logger", recorder)
    server = MCPServer()

    @server.tool(
        name="report",
        description="Returns a record",
        category="read_only",
        output_schema={
            "type": "object",
            "properties": {"count": {"type": "integer"}},
            "required": ["count"],
        },
    )
    async def report() -> dict[str, Any]:
        return {"count": SECRET}

    response = await server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "report", "arguments": {}},
        }
    )

    assert response is not None
    violations = [
        f for _, e, f in recorder.events if e[0] == "mcp_tool_output_schema_violation"
    ]
    assert violations, "the schema violation must still be logged"
    assert SECRET not in repr(violations)


class TestArgumentsDigestIsKeyed:
    """A bare SHA-256 of a short argument is brute-forceable from a log line."""

    def test_it_is_not_the_plain_hash_of_the_arguments(self) -> None:
        arguments = {"otp": "123456"}
        plain = hashlib.sha256(
            json.dumps(arguments, sort_keys=True, default=str).encode()
        ).hexdigest()[:12]

        assert tool_handlers_module.arguments_digest(arguments) != plain

    def test_an_attacker_enumerating_six_digit_codes_does_not_find_it(self) -> None:
        digest = tool_handlers_module.arguments_digest({"otp": "483921"})

        found = [
            code
            for code in (f"{n:06d}" for n in range(1_000_000))
            if hashlib.sha256(
                json.dumps({"otp": code}, sort_keys=True, default=str).encode()
            ).hexdigest()[:12]
            == digest
        ]

        assert found == []

    def test_it_still_correlates_identical_calls_within_the_process(self) -> None:
        first = tool_handlers_module.arguments_digest({"b": 2, "a": 1})
        again = tool_handlers_module.arguments_digest({"a": 1, "b": 2})
        other = tool_handlers_module.arguments_digest({"a": 1, "b": 3})

        assert first == again
        assert first != other
        assert len(first) == 12
