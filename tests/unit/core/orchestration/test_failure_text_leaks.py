"""What an upstream wrote in an error never leaves the process.

A provider's error can quote the prompt it was sent, or the credential it was
called with. Each case here plants a synthetic key in such an error and looks
for it everywhere a caller can read: the response, the checkpoint, the run feed,
the stream, the queued job and its webhook, a workflow, an MCP client. The key
is shaped like none of the patterns the log redactor knows, because a masked
message passes a test a novel key would fail.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from baselith.core.orchestration import BUILTIN_INTENTS
from baselith.core.orchestration.autonomy import ApprovalRequiredError
from baselith.core.orchestration.checkpoint_memory import InMemoryCheckpointStore
from baselith.core.orchestration.orchestrator import Orchestrator
from baselith.core.orchestration.run_failure import failure_text
from baselith.core.services.llm.errors import map_provider_exception
from baselith.core.services.llm.exceptions import LLMProviderError
from tests.unit.core.orchestration.test_failed_run_outcome import (
    _context,
    _Down,
    _orchestrator,
)

#: Synthetic, and in no known credential format.
KEY = "acme_live_7f3c9d0e5b2a4861"  # gitleaks:allow (fake fixture)
TEXT = f"Incorrect API key provided: {KEY}. Prompt was: 'my salary is 42'"


class _ProviderStatusError(Exception):
    """An SDK error as a provider raises it: a status and the upstream's text."""

    status_code = 401


ERRORS: list[Any] = [
    pytest.param(lambda: _ProviderStatusError(TEXT), id="raw-sdk-error"),
    pytest.param(
        lambda: map_provider_exception(_ProviderStatusError(TEXT), provider="Acme"),
        id="mapped-error",
    ),
    pytest.param(lambda: LLMProviderError(TEXT), id="third-party-provider"),
    pytest.param(lambda: ConnectionError(TEXT), id="transport"),
]


def _assert_clean(where: str, *values: Any) -> None:
    for value in values:
        text = value if isinstance(value, str) else repr(value)
        for planted in (KEY, "my salary"):
            assert planted not in text, f"{where} carries the upstream's text"


@pytest.fixture
def feed(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Every run event published, with its data."""
    seen: list[Any] = []
    from baselith.core.orchestration.mixins import (
        _failure_paths,
        _streaming,
        execution,
    )

    for module in (_failure_paths, execution, _streaming):
        monkeypatch.setattr(
            module, "publish_run_event", lambda *args, **kw: seen.append((args, kw))
        )
    return seen


@pytest.mark.parametrize("error", ERRORS)
@pytest.mark.parametrize("intent", BUILTIN_INTENTS)
async def test_no_builtin_intent_repeats_a_providers_error(
    intent: str,
    error: Callable[[], Exception],
    monkeypatch: pytest.MonkeyPatch,
    feed: list[Any],
) -> None:
    store = InMemoryCheckpointStore()
    orchestrator = _orchestrator(monkeypatch, _Down(error()), store)

    result = await orchestrator.process(
        "compare the two plans", _context(intent), intent, run_id="r1"
    )

    assert result["error"] is True and result["error_code"]
    checkpoint = await store.load("r1")
    assert checkpoint is not None and checkpoint.error
    assert feed, "nothing was published: the feed would be clean for no reason"
    _assert_clean("the response", result)
    _assert_clean("the checkpoint", json.dumps(checkpoint.to_dict(), default=str))
    _assert_clean("the run feed", feed)


@pytest.mark.parametrize("error", ERRORS)
@pytest.mark.parametrize(
    ("intent", "step"),
    [
        ("complex_reasoning", "_run_tot"),
        ("multimodal_reasoning", "_extract_images"),
        ("collaborative_task", "_execute_subtasks"),
        ("collaborative_task", "_execute_single"),
    ],
)
async def test_a_step_that_fails_inside_a_handler_is_named_not_quoted(
    intent: str,
    step: str,
    error: Callable[[], Exception],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The handlers that catch: their result holds the reason, part by part."""
    orchestrator = _orchestrator(monkeypatch, _Down(error()), InMemoryCheckpointStore())
    handler = orchestrator._flow_handlers[intent]
    subtasks = [{"description": part, "capability": "research"} for part in "ab"]
    worked = {"task": "b", "agent": "x", "result": "found", "success": True}
    monkeypatch.setattr(
        handler, "_decompose_task", AsyncMock(return_value=subtasks), raising=False
    )
    monkeypatch.setattr(
        handler, "_synthesize_results", AsyncMock(return_value="done"), raising=False
    )
    monkeypatch.setattr(handler, step, AsyncMock(side_effect=[error(), worked]))

    result = await handler.handle("compare the two plans", _context(intent))

    assert type(error()).__name__ in repr(result), "the kind of failure is kept"
    _assert_clean("the handler's result", result)


@pytest.mark.parametrize("error", ERRORS)
async def test_a_handler_that_raises_is_reported_by_code_and_run_id(
    error: Callable[[], Exception], feed: list[Any]
) -> None:
    class _Raises:
        async def handle(self, *_: Any) -> dict[str, Any]:
            raise error()

    store = InMemoryCheckpointStore()
    orchestrator = Orchestrator(checkpoint_store=store)
    orchestrator.register_handler("probe", _Raises())

    result = await orchestrator.process("q", {}, "probe", run_id="r1")

    assert result["run_id"] == "r1"
    assert result["error_code"] in {"run_failed", "provider_unavailable"}
    checkpoint = await store.load("r1")
    assert checkpoint is not None
    _assert_clean("the response", result)
    _assert_clean("the checkpoint", checkpoint.error or "")
    _assert_clean("the run feed", feed)


@pytest.mark.parametrize("error", ERRORS)
async def test_a_failed_stream_does_not_quote_the_provider(
    error: Callable[[], Exception],
    monkeypatch: pytest.MonkeyPatch,
    feed: list[Any],
) -> None:
    store = InMemoryCheckpointStore()
    orchestrator = _orchestrator(monkeypatch, _Down(error()), store)
    context: dict[str, Any] = {}

    chunks = [
        chunk
        async for chunk in orchestrator.process_stream(
            "where is the budget", context, "qa_docs", run_id="r1"
        )
    ]

    checkpoint = await store.load("r1")
    assert chunks and checkpoint is not None and checkpoint.error
    _assert_clean("the stream", "".join(chunks))
    _assert_clean("the checkpoint", checkpoint.error)
    _assert_clean("the run feed", feed)


@pytest.mark.parametrize("error", ERRORS)
def test_a_queued_run_tells_neither_its_owner_nor_the_webhook(
    error: Callable[[], Exception], monkeypatch: pytest.MonkeyPatch
) -> None:
    from baselith.core.task_queue.jobs import agent_run

    tracker, webhooks = MagicMock(), MagicMock()
    webhooks.publish = AsyncMock()
    monkeypatch.setattr(agent_run, "_get_tracker", lambda: tracker)
    monkeypatch.setattr(agent_run, "_get_webhooks", lambda: webhooks)
    monkeypatch.setattr(agent_run, "_handle_chat", AsyncMock(side_effect=error()))

    with pytest.raises(type(error())):
        agent_run.run_agent_task("q")

    tracker.mark_failed.assert_called_once()
    webhooks.publish.assert_awaited_once()
    _assert_clean("the job record", tracker.method_calls)
    _assert_clean("the webhook", webhooks.publish.await_args_list)


@pytest.mark.parametrize("error", ERRORS)
async def test_an_mcp_client_is_told_the_kind_of_failure(
    error: Callable[[], Exception], monkeypatch: pytest.MonkeyPatch
) -> None:
    from baselith.core.mcp.server import MCPServer

    async def prompt(**_: Any) -> Any:
        raise error()

    server = MCPServer()
    server.register_prompt(name="p", description="d", arguments=[], handler=prompt)

    reply = await server.handle_message(
        {"jsonrpc": "2.0", "id": 1, "method": "prompts/get", "params": {"name": "p"}}
    )

    assert reply is not None and reply["error"]["code"] == -32603
    assert type(error()).__name__ in reply["error"]["message"]
    _assert_clean("the MCP error", reply)


@pytest.mark.parametrize("error", ERRORS)
async def test_an_mcp_tool_that_raises_does_not_quote_its_upstream(
    error: Callable[[], Exception],
) -> None:
    from baselith.core.mcp.server import MCPServer

    async def tool() -> Any:
        raise error()

    server = MCPServer()
    server.register_tool("look_up", "d", {"type": "object"}, tool, category="read_only")

    reply = await server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "look_up", "arguments": {}},
        }
    )

    assert reply is not None
    assert "error" in reply or reply["result"]["isError"] is True
    _assert_clean("the tool result", reply)


def test_a_refusal_of_the_frameworks_own_keeps_its_wording() -> None:
    """It names the tool and what to change, and no upstream wrote it."""
    refusal = ApprovalRequiredError("wire_money", "destructive", "denied by policy")

    assert failure_text(refusal) == str(refusal)
    # The operating system's own permission error names a path.
    assert failure_text(PermissionError(13, "denied", f"/srv/{KEY}")) == (
        "PermissionError"
    )
