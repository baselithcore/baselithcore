"""Five checks on what surrounds an agent: tools, peers, documents, traces, law.

Run with Python 3.12+ and baselith-core installed. No model key, no database:

    python service_demo.py             # all five parts
    python service_demo.py trace       # one part, by name

mcp        a tool served by another process, called over MCP
a2a        an agent on another port: read its card, send it a question
search     a question answered from documents, with the source
trace      every step of a run with its time, and what the model calls cost
clocks     one incident, and the reporting deadline of four EU laws

A scripted model stands in for a provider. The parts called mcp and a2a start a
second process or a local port, and stop it when they finish.
"""

import asyncio
import logging
import os
import secrets
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import httpx
import uvicorn

os.environ.setdefault("ORCHESTRATOR_TOOL_LEDGER", "memory")
# No server starts without a secret. This one lasts as long as the script.
os.environ.setdefault("SECRET_KEY", secrets.token_urlsafe(64))
# A client starts no program that you did not allow: this folder only.
os.environ.setdefault("MCP_STDIO_ALLOWED_DIRS", str(Path(__file__).resolve().parent))

from baselith import Agent, LoopBudget, ToolDefinition
from baselith.core.a2a import AgentCard, EchoA2AServer, create_standalone_app
from baselith.core.a2a.client import A2AClient, A2AClientConfig
from baselith.core.a2a.protocol import JSONRPCRequest
from baselith.core.a2a.types import Message, TaskState
from baselith.core.config.services import LLMConfig
from baselith.core.incidents import (
    AiActSeriousIncident,
    DoraClassification,
    DoraImpactAssessment,
    DoraIncident,
    IncidentSeverity,
    PersonalDataBreach,
    SecurityIncident,
)
from baselith.core.mcp.client import MCPClient
from baselith.core.mcp.server import MCPServer
from baselith.core.memory.hybrid_search import BM25Index, HybridSearcher, ScoredHit
from baselith.core.models.domain import Document, SearchResult
from baselith.core.observability.agent_spans import agent_span
from baselith.core.observability.metrics import GEN_AI_COST_USD
from baselith.core.observability.span_sink import SpanRecord, register_span_sink
from baselith.core.orchestration.checkpoint import (
    InMemoryCheckpointStore,
    init_checkpoint,
)
from baselith.core.orchestration.handlers.rag import StandardRagHandler
from baselith.core.services.llm.service import LLMService
from baselith.core.services.llm.tool_calling import LLMResult, ToolCall
from baselith.core.services.llm.usage import Usage

QUESTION = "How long do I have to return it?"
POLICIES = {
    "returns-policy": "Items can be returned within 30 days of delivery.",
    "shipping": "Orders leave the warehouse within one working day.",
    "warranty": "Headphones are covered for two years.",
}
# Stands in for an embedding model: one axis for each subject.
SUBJECTS = (("return", "refund"), ("order", "warehouse"), ("cover", "warranty"))


async def order_status(order_id: str) -> str:
    """Where an order is."""
    return f"{order_id} has shipped"


async def serve_tools() -> None:
    """The other end of the `mcp` part: any function can be a tool."""
    server = MCPServer("orders")
    # A tool that changes something would need a person to approve each call.
    server.tool("order_status", "Where an order is", category="read_only")(order_status)
    await server.run_stdio()


async def mcp() -> None:
    """Start a tool server as its own process, list its tools, call one."""
    async with MCPClient(
        command=[sys.executable, str(Path(__file__).resolve()), "--serve"]
    ) as client:
        for listed in await client.list_tools():
            print(f"  tool: {listed.name}: {listed.description}")
        print(
            f"  answer: {await client.call_tool('order_status', {'order_id': 'A-7'})}"
        )


class CourierAgent(EchoA2AServer):
    """An agent that somebody else runs."""

    async def handle_message(self, message, context_id, metadata=None):
        task = self.create_task(TaskState.WORKING, context_id)
        task.add_artifact(self.create_text_artifact("A-7 arrives on Tuesday", "eta"))
        task.update_state(TaskState.COMPLETED)
        return task


async def a2a() -> None:
    """Publish an agent on a local port, read its card, send it a message."""
    card = AgentCard(name="courier", description="Knows when a parcel arrives")
    card.add_skill("eta", "Arrival date", "When a parcel arrives")
    config = uvicorn.Config(
        create_standalone_app(CourierAgent(card)), port=0, log_level="error"
    )
    peer = uvicorn.Server(config)
    running = asyncio.create_task(peer.serve())
    while not peer.started:  # noqa: ASYNC110 - uvicorn has no event for this
        await asyncio.sleep(0.02)
    url = f"http://127.0.0.1:{peer.servers[0].sockets[0].getsockname()[1]}"
    try:
        async with httpx.AsyncClient() as web:
            found = (await web.get(f"{url}/.well-known/agent-card.json")).json()
        print(f"  card: {found['name']}: {found['skills'][0]['name']}")
        client = A2AClient(
            AgentCard.from_dict({**found, "url": url}),
            # Addresses on your own network are refused unless you say so.
            A2AClientConfig(allow_internal_endpoints=True),
        )
        ask = JSONRPCRequest.message_send(
            Message.user_message("When does A-7 arrive?").to_dict()
        )
        reply = await client.invoke(ask.method, ask.params)
        print(
            f"  {reply.result['status']['state']}: {reply.result['artifacts'][0]['parts'][0]['text']}"
        )
        await client.close()
    finally:
        peer.should_exit = True
        await running


class SubjectVectors:
    """Turns a text into three numbers: how much it is about each subject."""

    def encode(self, texts, **_options):
        rows = [
            [float(any(word in text.lower() for word in axis)) for axis in SUBJECTS]
            for text in ([texts] if isinstance(texts, str) else texts)
        ]
        return rows[0] if isinstance(texts, str) else rows


class PolicyStore:
    """Three documents, searched by meaning and by word, in one merged list."""

    async def search(self, query_vector, query_text, k, **_options):
        vectors = SubjectVectors().encode(list(POLICIES.values()))
        likeness = {
            name: sum(a * b for a, b in zip(query_vector, row, strict=True))
            for name, row in zip(POLICIES, vectors, strict=True)
        }
        words = BM25Index()
        words.index(POLICIES)
        merged = HybridSearcher().fuse(
            bm25=words.search(query_text, top_k=3),
            dense=[ScoredHit(n, s) for n, s in likeness.items() if s],
            top_k=k,
        )
        return [
            SearchResult(
                document=Document(
                    id=hit.doc_id,
                    content=POLICIES[hit.doc_id],
                    metadata={"document_id": hit.doc_id, "source": hit.doc_id},
                ),
                score=likeness[hit.doc_id],
            )
            for hit in merged
        ]


class ScriptedProvider:
    """Answers in place of a model provider, and reports the tokens it used."""

    supports_native_tools = True

    def __init__(self, *turns: tuple[str, dict[str, str]] | str) -> None:
        self.turns = list(turns)

    async def generate_structured(self, *_args, **_options) -> LLMResult:
        await asyncio.sleep(0.12)
        usage = Usage(input_tokens=1200, output_tokens=180)
        turn = self.turns.pop(0)
        if isinstance(turn, str):
            return LLMResult(text=turn, usage=usage, tokens_used=usage.total)
        call = ToolCall(id=f"call-{turn[0]}", name=turn[0], arguments=turn[1])
        return LLMResult(tool_calls=[call], usage=usage, tokens_used=usage.total)

    async def generate(self, *_args, **_options) -> tuple[str, int]:
        return self.turns.pop(0), 0


class ScriptedService(LLMService):
    """The real model service, prices and traces included, without a provider."""

    def __init__(self, *turns: tuple[str, dict[str, str]] | str) -> None:
        self.script = turns
        super().__init__(LLMConfig(provider="anthropic", model="claude-sonnet-5"))

    def _create_provider(self) -> ScriptedProvider:
        return ScriptedProvider(*self.script)


async def search() -> None:
    """Ask the default question handler, with the scripted model answering."""
    handler = StandardRagHandler(
        vector_store=PolicyStore(),
        llm_service=ScriptedService("You have 30 days. [returns-policy]"),
        embedder=SubjectVectors(),
    )
    result = await handler.handle(QUESTION, {})
    print(f"  {QUESTION}")
    print(f"  {result['response']}")
    print(f"  source: {result['sources'][0]}")


async def trace() -> None:
    """Run an order with spans collected in the process, then read the cost."""
    spans: list[SpanRecord] = []
    register_span_sink(spans.append)

    def slow(seconds: float):
        def run(order_id: str) -> str:
            time.sleep(seconds)
            return f"{order_id} done"

        return run

    tools = [
        ToolDefinition("find_order", slow(0.05), "Find", category="mutating"),
        ToolDefinition("charge_card", slow(0.2), "Charge", category="mutating"),
    ]
    order = {"order_id": "A-7"}
    model = ScriptedService(("find_order", order), ("charge_card", order), "Paid.")
    run = await init_checkpoint(
        InMemoryCheckpointStore(),
        "Pay for A-7",
        {},
        None,
        LoopBudget(),
        run_id="A-7",
        resume=False,
    )
    with agent_span("order-agent"):
        await Agent(tools=tools, llm_service=model).run("Pay for A-7", checkpoint=run)
    first = min(span.start_time for span in spans)
    for span in sorted(spans, key=lambda s: s.start_time):
        begin = 1000 * (span.start_time - first)
        print(f"  {span.name:<28} at {begin:4.0f} ms for {span.duration_ms:4.0f} ms")
    for family in GEN_AI_COST_USD.collect():
        for sample in family.samples:
            if sample.name.endswith("_total"):
                print(f"  {sample.name} {sample.labels} {sample.value:.4f}")


async def clocks() -> None:
    """Compute the first deadline of each law from the same moment."""
    now = datetime.now(UTC)
    major = DoraClassification(DoraImpactAssessment(), now, major_override=True)
    title = "Card data exposed"
    first = {
        "DORA": DoraIncident(title, detected_at=now, classification=major),
        "NIS2": SecurityIncident(title, IncidentSeverity.HIGH, detected_at=now),
        "GDPR": PersonalDataBreach(title, became_aware_at=now),
        "AI Act": AiActSeriousIncident(title, "order-agent", became_aware_at=now),
    }
    for law, incident in first.items():
        due = incident.milestones()[0]
        hours = (due.due_at - now).total_seconds() / 3600
        print(f"  {law:<7} {hours:5.0f} h  {due.kind.value}")


PARTS = {"mcp": mcp, "a2a": a2a, "search": search, "trace": trace, "clocks": clocks}


def main() -> None:
    logging.disable(logging.CRITICAL)
    if sys.argv[1:] == ["--serve"]:
        asyncio.run(serve_tools())
        return
    names = sys.argv[1:] or list(PARTS)
    if unknown := [name for name in names if name not in PARTS]:
        sys.exit(f"Unknown part {unknown[0]!r}. Choose from: {', '.join(PARTS)}")
    for name in names:
        print(f"\n== {name}")
        asyncio.run(PARTS[name]())


if __name__ == "__main__":
    main()
