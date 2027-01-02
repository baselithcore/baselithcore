"""Fail-closed defaults for the MCP autonomy gate."""

import pytest
from fastapi.testclient import TestClient

import baselith.core.config.mcp as mcp_config_module
from baselith.core.mcp.server import MCPServer
from baselith.core.mcp.types import MCPTool
from baselith.core.orchestration.autonomy import (
    DESTRUCTIVE,
    AutonomyLevel,
    AutonomyPolicy,
)


async def _noop() -> str:
    return "ok"


@pytest.fixture
def fresh_mcp_config(monkeypatch):
    """Force MCPConfig re-read from env for each test."""
    monkeypatch.setattr(mcp_config_module, "_mcp_config", None)
    yield
    monkeypatch.setattr(mcp_config_module, "_mcp_config", None)


def test_mcp_tool_category_defaults_to_destructive():
    tool = MCPTool(name="t", description="d", input_schema={})
    assert tool.category == DESTRUCTIVE


def test_register_tool_category_defaults_to_destructive(fresh_mcp_config):
    server = MCPServer(name="s", version="1")
    server.register_tool(
        name="undeclared", description="d", input_schema={}, handler=_noop
    )
    assert server._tools["undeclared"].category == DESTRUCTIVE


def test_server_default_policy_is_supervised(monkeypatch, fresh_mcp_config):
    monkeypatch.delenv("MCP_AUTONOMY_LEVEL", raising=False)
    server = MCPServer(name="s", version="1")
    assert server._autonomy_policy is not None
    assert server._autonomy_policy.level == AutonomyLevel.SUPERVISED


def test_server_policy_level_from_env(monkeypatch, fresh_mcp_config):
    monkeypatch.setenv("MCP_AUTONOMY_LEVEL", "fully_autonomous")
    server = MCPServer(name="s", version="1")
    assert server._autonomy_policy.level == AutonomyLevel.FULLY_AUTONOMOUS


def test_server_unknown_level_falls_back_to_supervised(monkeypatch, fresh_mcp_config):
    monkeypatch.setenv("MCP_AUTONOMY_LEVEL", "yolo")
    server = MCPServer(name="s", version="1")
    assert server._autonomy_policy.level == AutonomyLevel.SUPERVISED


def test_explicit_policy_still_wins(fresh_mcp_config):
    policy = AutonomyPolicy(level=AutonomyLevel.SEMI_AUTONOMOUS)
    server = MCPServer(name="s", version="1", autonomy_policy=policy)
    assert server._autonomy_policy is policy


@pytest.mark.parametrize(
    ("level", "runs"), [(None, False), ("fully_autonomous", True), ("yolo", False)]
)
def test_the_level_applies_over_http(monkeypatch, fresh_mcp_config, level, runs):
    """The mounted server used to pin the supervised policy, whatever was set."""
    from baselith.core.api.factory import create_app

    monkeypatch.setenv("MCP_HTTP_TRANSPORT_ENABLED", "true")
    monkeypatch.setenv("MCP_HTTP_REQUIRE_AUTH", "false")
    if level is None:
        monkeypatch.delenv("MCP_AUTONOMY_LEVEL", raising=False)
    else:
        monkeypatch.setenv("MCP_AUTONOMY_LEVEL", level)
    app = create_app()
    app.state.mcp_server.register_tool("wipe", "destructive", {}, _noop)
    call = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "wipe", "arguments": {}},
    }
    headers = {"Accept": "application/json, text/event-stream"}

    # Not entered as a context manager: the lifespan would reach for a database.
    client = TestClient(app)
    hello = client.post(
        "/mcp",
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": 0,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": {"name": "t", "version": "1"},
            },
        },
    )
    headers["Mcp-Session-Id"] = hello.headers["mcp-session-id"]
    reply = client.post("/mcp", headers=headers, json=call)

    assert reply.status_code == 200
    assert ("ok" in reply.text and "requires human approval" not in reply.text) is runs
