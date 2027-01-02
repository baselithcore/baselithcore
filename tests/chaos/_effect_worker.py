"""Child process for the killed-while-charging chaos test.

Runs one request through ``Orchestrator.process`` with a handler that builds an
``Agent`` and passes it nothing of the run, against the Postgres checkpoint store
and the Postgres tool ledger. The agent's one tool writes a row (the "charge")
and then, in ``start`` mode, hangs before answering, so the test can kill the
process in the window where the effect landed and nobody was told.

Not collected by pytest (no ``test_`` prefix).
"""

from __future__ import annotations

import argparse
import asyncio
import os
import time
from pathlib import Path
from typing import Any

from tests.chaos._durable_worker import SideEffects, cursor_factory, write_json

CHARGE = "charge_card"
INTENT = "pay"

#: The ledger's table, as migration 009 creates it (without the tenant policy:
#: the test's schema is its own).
LEDGER_DDL = """
CREATE TABLE tool_invocations (
    key TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    tool TEXT NOT NULL,
    tenant_id TEXT NOT NULL DEFAULT 'default',
    status TEXT NOT NULL DEFAULT 'in_flight',
    result JSONB,
    error TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
)
"""


class _Model:
    """Asks for the charge until the conversation holds an answer about it."""

    def __init__(self) -> None:
        self.shown: list[str] = []

    async def generate(self, prompt: Any = "", **kwargs: Any) -> Any:
        from baselith.core.services.llm.tool_calling import LLMResult, ToolCall

        conversation = f"{prompt}{kwargs.get('messages') or ''}"
        self.shown.append(conversation)
        if CHARGE in conversation.partition("pay the invoice")[2]:
            return LLMResult(text="finished")
        return LLMResult(
            text="", tool_calls=[ToolCall(id="c1", name=CHARGE, arguments={})]
        )


def _agent(model: _Model, charge: Any) -> Any:
    from baselith.core.agent import Agent
    from baselith.core.orchestration.autonomy import AutonomyLevel, AutonomyPolicy
    from baselith.core.reasoning.react import ToolDefinition

    return Agent(
        llm_service=model,
        tools=[
            ToolDefinition(
                name=CHARGE,
                fn=charge,
                description="Charge the card.",
                category="external_side_effect",
                parameters={"type": "object", "properties": {}},
            )
        ],
        autonomy_policy=AutonomyPolicy(level=AutonomyLevel.FULLY_AUTONOMOUS),
    )


async def _main(args: argparse.Namespace) -> None:
    from baselith.core.orchestration import checkpoint_postgres, idempotency_postgres
    from baselith.core.orchestration.checkpoint import CheckpointLeaseHeldError
    from baselith.core.orchestration.orchestrator import Orchestrator

    cursor = cursor_factory(args.schema)
    checkpoint_postgres.get_async_cursor = cursor  # type: ignore[assignment]
    idempotency_postgres.get_async_cursor = cursor  # type: ignore[assignment]
    effects = SideEffects(cursor, args.run_id)
    model = _Model()

    async def charge() -> str:
        await effects.call(CHARGE)()
        if args.mode == "start":
            write_json(args.workdir / "ready.json", {"pid": os.getpid()})
            await asyncio.Event().wait()  # until SIGKILL
        return f"{CHARGE} done"

    class Handler:
        async def handle(self, query: str, context: dict[str, Any]) -> dict[str, Any]:
            answer = await _agent(model, charge).run(query)
            return {"response": str(answer.output)}

    orchestrator = Orchestrator(
        checkpoint_store=checkpoint_postgres.PostgresCheckpointStore(),
        default_intent=INTENT,
    )
    orchestrator.register_handler(INTENT, Handler())
    deadline = time.monotonic() + args.timeout
    while True:
        try:
            result = await orchestrator.process(
                "pay the invoice",
                intent=INTENT,
                run_id=args.run_id,
                resume=args.mode == "resume",
            )
            break
        except CheckpointLeaseHeldError:
            if time.monotonic() > deadline:
                raise
            await asyncio.sleep(0.1)
    write_json(
        args.workdir / "result.json",
        {
            "pid": os.getpid(),
            "effects": effects.ran,
            "response": str(result.get("response")),
            "error": bool(result.get("error")),
            "told": model.shown[-1] if model.shown else "",
        },
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=["start", "resume"], required=True)
    parser.add_argument("--schema", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--workdir", type=Path, required=True)
    parser.add_argument("--timeout", type=float, default=30.0)
    asyncio.run(_main(parser.parse_args()))


if __name__ == "__main__":
    main()
