"""The same rule on the paths that are not a chat run: jobs, tools, nodes.

Each path is asked twice. An upstream's text, with a synthetic key in it, must
not come back. What this framework wrote about the request (a file that is
missing, a page that was refused) must, or the caller cannot correct it; so must
what a sandboxed program printed, which is the answer itself.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from baselith.core.mcp.server import MCPServer
from baselith.core.mcp.tools import MCPToolAdapter
from baselith.core.orchestration.run_failure import failure_text
from baselith.core.workflows.builder import (
    NodeType,
    WorkflowDefinition,
    WorkflowEdge,
    WorkflowNode,
)
from baselith.core.workflows.executor import WorkflowExecutor

#: Synthetic, and in no known credential format.
KEY = "acme_live_7f3c9d0e5b2a4861"  # gitleaks:allow (fake fixture)
TEXT = f"401 from https://api.acme.test/?token={KEY}"


def _raises(text: str = TEXT) -> AsyncMock:
    return AsyncMock(side_effect=RuntimeError(text))


# -- queued jobs --------------------------------------------------------------


@pytest.fixture
def indexing(monkeypatch: pytest.MonkeyPatch) -> tuple[Any, Any]:
    """The indexing service and the tracker of the document jobs."""
    from baselith.core.task_queue.jobs import documents

    service, tracker = MagicMock(), MagicMock()
    monkeypatch.setattr(
        "baselith.core.services.indexing.get_indexing_service", lambda: service
    )
    monkeypatch.setattr(documents, "get_task_tracker", lambda: tracker)
    monkeypatch.setattr(documents, "update_job_progress", lambda *a, **k: None)
    return service, tracker


def test_a_document_job_does_not_quote_its_upstream(indexing: tuple[Any, Any]) -> None:
    from baselith.core.task_queue.jobs.documents import ingest_document_task

    service, tracker = indexing
    service.ingest_file = _raises()
    with pytest.raises(RuntimeError):
        ingest_document_task("a.txt")
    assert tracker.mark_failed.call_args.args[1] == "RuntimeError"


def test_a_document_batch_does_not_quote_its_upstream(
    indexing: tuple[Any, Any],
) -> None:
    from baselith.core.task_queue.jobs.documents import batch_ingest_task

    service, _ = indexing
    service.ingest_file = _raises()
    result = batch_ingest_task(["a.txt"])
    assert KEY not in json.dumps(result)
    assert "RuntimeError" in json.dumps(result)


# -- MCP tools ------------------------------------------------------------------


def _handler(name: str, register: Any) -> Any:
    server = MCPServer()
    register(server)
    return server._tools[name].handler


def _vision(service: Any) -> Any:
    from baselith.core.services.vision.tools import register_vision_tools

    return _handler("analyze_image", lambda s: register_vision_tools(s, service))


async def test_a_vision_tool_does_not_quote_its_provider() -> None:
    tool = _vision(SimpleNamespace(analyze=_raises()))
    result = await tool("aGVsbG8=")
    assert result == {"status": "error", "error": "RuntimeError"}


async def test_a_vision_tool_says_which_provider_is_unsupported() -> None:
    from baselith.core.services.vision import media_backends

    def unsupported(_request: Any) -> None:
        code = compile("raise ValueError('Unsupported provider: acme')", "x", "exec")
        exec(code, vars(media_backends))

    tool = _vision(SimpleNamespace(analyze=AsyncMock(side_effect=unsupported)))
    assert (await tool("aGVsbG8="))["error"] == "Unsupported provider: acme"


@pytest.mark.parametrize(
    ("error", "told"),
    [(RuntimeError(TEXT), "RuntimeError"), ("own", "speech provider is not set up")],
)
async def test_a_voice_tool(
    monkeypatch: pytest.MonkeyPatch, error: Any, told: str
) -> None:
    from baselith.core.services.voice import tools
    from baselith.core.services.voice.errors import VoiceError

    if error == "own":
        error = VoiceError(told)
    monkeypatch.setattr(
        "baselith.core.services.voice.service.VoiceService.text_to_speech",
        AsyncMock(side_effect=error),
    )
    tool = _handler("text_to_speech", tools.register_voice_tools)
    assert await tool("hello") == {"status": "error", "error": told}


def _core_tool(name: str) -> Any:
    def register(server: MCPServer) -> None:
        adapter = MCPToolAdapter(server)
        adapter.register_scraper_tools()
        adapter.register_reasoning_tools()

    return _handler(name, register)


async def test_scrape_url_does_not_quote_the_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from baselith.core.scraper.scraper import Scraper

    monkeypatch.setattr(Scraper, "scrape", _raises())
    result = await _core_tool("scrape_url")("https://example.com")
    assert result["status"] == "error" and result["error"] == "RuntimeError"


async def test_scrape_url_says_why_an_address_is_refused() -> None:
    result = await _core_tool("scrape_url")("http://127.0.0.1/")
    assert result["status"] == "error"
    assert "127.0.0.1" in result["error"] and "blocked" in result["error"]


@pytest.mark.parametrize("error", [httpx.ConnectError(TEXT), RuntimeError(TEXT)])
async def test_a_fetch_error_does_not_quote_the_client(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    from baselith.plugins.web_scraper.fetchers import httpx_fetcher
    from baselith.plugins.web_scraper.fetchers.base import FetchError

    monkeypatch.setattr(
        httpx_fetcher, "get_pinned_url_for_host", MagicMock(side_effect=error)
    )
    fetcher = httpx_fetcher.HttpxFetcher()
    with pytest.raises(FetchError) as caught:
        await fetcher.fetch("https://example.com")
    assert KEY not in str(caught.value)
    assert type(error).__name__ in str(caught.value)


# -- the sandbox ------------------------------------------------------------------


async def test_execute_code_does_not_quote_the_container_runtime(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from baselith.core.services.sandbox import SandboxService

    monkeypatch.setattr(SandboxService, "execute_code_async", _raises())
    result = await _core_tool("execute_code")("print(1)")
    assert result == {"status": "error", "error": "RuntimeError"}


async def test_execute_code_returns_what_the_program_printed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A program's own traceback is the tool's product, whatever it contains."""
    from baselith.core.services.sandbox import SandboxService

    ran = SimpleNamespace(stdout="", stderr=f"ValueError: {KEY}")
    monkeypatch.setattr(
        SandboxService, "execute_code_async", AsyncMock(return_value=ran)
    )
    result = await _core_tool("execute_code")("raise ValueError(...)")
    assert result["error"] == f"ValueError: {KEY}"


# -- workflow nodes -----------------------------------------------------------------


def _workflow(kind: NodeType, **config: Any) -> Any:
    return WorkflowDefinition(
        id="w",
        name="w",
        nodes=[
            WorkflowNode(id="s", type=NodeType.START, label="s"),
            WorkflowNode(id="n", type=kind, label="n", config=config),
            WorkflowNode(id="z", type=NodeType.END, label="z"),
        ],
        edges=[
            WorkflowEdge(id="a", source_id="s", target_id="n"),
            WorkflowEdge(id="b", source_id="n", target_id="z"),
        ],
    )


async def test_a_custom_node_does_not_quote_its_upstream() -> None:
    executor = WorkflowExecutor()

    def broken(node: Any, context: Any) -> None:
        raise ValueError(TEXT)

    executor.register_handler(NodeType.LIST, broken)
    result = await executor.execute(_workflow(NodeType.LIST, ops=[{"limit": 1}]), "x")
    assert result.error == "ValueError"
    assert KEY not in str(result)


async def test_a_node_of_this_package_says_what_is_wrong_with_it() -> None:
    result = await WorkflowExecutor().execute(
        _workflow(NodeType.LIST, items=[1], ops=[{"filter": ""}]), "x"
    )
    assert "filter needs an expression" in (result.error or "")


# -- the swarm -------------------------------------------------------------------------


async def test_a_swarm_task_does_not_quote_its_upstream() -> None:
    from baselith.core.swarm.types import Task
    from tests.unit.core.swarm.test_colony_handoff_budget import _colony

    task = Task(description="t", required_capabilities=["cap1"])
    result = await _colony().execute_batch([task], _raises())
    assert list(result.failed.values()) == ["RuntimeError"]


# -- whose text it is -----------------------------------------------------------------


def _caught(module: str, body: str) -> Exception:
    """The error ``body`` raises when it runs as code of ``module``."""
    try:
        exec(compile(body, "x", "exec"), {"__name__": module})
    except Exception as exc:
        return exc
    raise AssertionError("nothing was raised")


@pytest.mark.parametrize(
    ("module", "body", "kept"),
    [
        ("acme.sub", f"raise ValueError('{KEY}')", True),
        ("acme_other", f"raise ValueError('{KEY}')", False),
        (
            "acme",
            f"try:\n raise KeyError('{KEY}')\nexcept KeyError as e:\n"
            " raise ValueError(str(e))",
            False,
        ),
        ("acme", f"open('/nowhere/{KEY}')", False),
    ],
    ids=["own", "similar-name", "quotes-another", "operating-system"],
)
def test_only_what_the_package_wrote_is_kept(
    module: str, body: str, kept: bool
) -> None:
    assert (KEY in failure_text(_caught(module, body), within="acme")) is kept
