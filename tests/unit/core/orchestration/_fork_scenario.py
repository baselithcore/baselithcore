"""A paid run and its fork, for the checkpoint store contract test."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from typing import Any

from baselith.core.orchestration.checkpoint_history import fork_run
from baselith.core.orchestration.orchestrator import Orchestrator
from baselith.core.orchestration.recovery import run_recovery_cycle

__all__ = ["Died", "Payer", "forked", "sweep"]


class Died(BaseException):
    """The process went away in the middle of the run."""


class Payer:
    """A handler with one effect; ``before`` runs ahead of it on every attempt."""

    def __init__(self) -> None:
        self.attempts: list[str] = []
        self.paid = 0
        self.before: Callable[[], Any] | None = None

    async def handle(self, query: str, context: dict[str, Any]) -> dict[str, Any]:
        self.attempts.append(context["checkpoint"].run_id)
        if self.before is not None:
            await self.before()

        async def _pay() -> str:
            self.paid += 1
            return "paid"

        await context["checkpoint"].run_step("pay", {}, _pay)
        return {"response": "done"}


async def forked(store: Any) -> tuple[Orchestrator, Payer, str]:
    """A finished run that paid once, and a fork of it from before the payment."""
    payer = Payer()
    orchestrator = Orchestrator(checkpoint_store=store, default_intent="pay")
    orchestrator.register_handler("pay", payer)
    source = f"source-{uuid.uuid4().hex[:8]}"
    await orchestrator.process("pay", intent="pay", run_id=source)
    fork = await fork_run(store, source, 1, f"fork-{uuid.uuid4().hex[:8]}")
    assert fork is not None and payer.paid == 1
    payer.attempts.clear()
    return orchestrator, payer, fork.run_id


async def sweep(orchestrator: Any, store: Any) -> None:
    """One recovery cycle that waits for nothing: any silence is long enough."""
    await run_recovery_cycle(
        orchestrator, store, stale_after_seconds=0.0, resume_after_seconds=0.0
    )
