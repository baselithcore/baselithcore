"""Kill an agent mid-order, stop one over budget, hold one for approval.

Run with Python 3.12+ and baselith-core installed. No model key, no database:

    python order_demo.py            # all three parts
    python order_demo.py crash      # one part: crash, budget or approval

A scripted model stands in for a provider and the tools only print. Everything
else is the framework: the agent loop, the SQLite checkpoints, the budget and
the approval gate.
"""

import asyncio
import os
import signal
import sys
import tempfile
from pathlib import Path

# A killed process leaves its lease behind, and a second one may take the run
# only after it expires. Two seconds keeps the demo short. The ledger stays in
# memory so that no PostgreSQL is needed: the checkpoint does the work here.
os.environ.setdefault("ORCHESTRATOR_CHECKPOINT_LEASE_SECONDS", "2")
os.environ.setdefault("ORCHESTRATOR_TOOL_LEDGER", "memory")

from baselith import Agent, AutonomyPolicy, LoopBudget, ToolDefinition
from baselith.core.orchestration import record_approval_decision
from baselith.core.orchestration.autonomy import ApprovalPendingError, AutonomyLevel
from baselith.core.orchestration.budget_context import (
    activate_request_gate,
    deactivate_request_gate,
)
from baselith.core.orchestration.checkpoint import init_checkpoint
from baselith.core.orchestration.checkpoint_sqlite import SQLiteCheckpointStore
from baselith.core.orchestration.limits import BudgetExceededError, LoopLimits
from baselith.core.services.llm.tool_calling import LLMResult, ToolCall

ORDER = {"order_id": "A-7"}
PAYMENT = {"order_id": "A-7", "amount": 79}
BUDGET_USD = 0.50
COST_PER_STEP = 0.06


class ScriptedModel:
    """Asks for the next tool on the list, then answers."""

    def __init__(self, *turns: tuple[str, dict[str, object]] | str) -> None:
        self.turns = list(turns)
        self.calls = 0

    async def generate(self, *_args: object, **_kwargs: object) -> LLMResult:
        turn = self.turns.pop(0)
        self.calls += 1
        if isinstance(turn, str):
            return LLMResult(text=turn)
        name, arguments = turn
        call = ToolCall(id=f"call-{name}", name=name, arguments=arguments)
        return LLMResult(text="", tool_calls=[call])


def order_tools(folder: Path, *, crash: bool) -> list[ToolDefinition]:
    """Three tools. Each one prints when it really runs."""

    def find_order(order_id: str) -> str:
        print("  find_order    ran")
        return "79 USD"

    def charge_card(order_id: str, amount: int) -> str:
        with (folder / "charges.log").open("a") as log:
            log.write(f"{order_id} {amount}\n")
        print(f"  charge_card   ran   ${amount}")
        return "charged"

    def ship_order(order_id: str) -> str:
        if crash:
            print("  ship_order    killed", flush=True)
            os.kill(os.getpid(), signal.SIGKILL)
        print("  ship_order    ran")
        return "shipped"

    return [
        ToolDefinition("find_order", find_order, "Find an order", category="read_only"),
        ToolDefinition("charge_card", charge_card, "Charge it", category="mutating"),
        ToolDefinition("ship_order", ship_order, "Ship it", category="mutating"),
    ]


async def ship(folder: Path, *, resume: bool) -> None:
    """One process working on the order: the first is killed, the second is not."""
    # The resumed process is given only the turns that were never recorded.
    # Everything before them has to come from the checkpoint, or it would fail.
    turns = [
        ("find_order", ORDER),
        ("charge_card", PAYMENT),
        ("ship_order", ORDER),
        "Order A-7 is on its way.",
    ]
    model = ScriptedModel(*(turns[3:] if resume else turns))
    store = SQLiteCheckpointStore(folder / "runs.db")
    run = await init_checkpoint(
        store, "Ship A-7", {}, None, LoopBudget(), run_id="order-7", resume=resume
    )
    agent = Agent(tools=order_tools(folder, crash=not resume), llm_service=model)
    result = await agent.run("Ship A-7", checkpoint=run)
    await run.complete(result.output)
    print(f"  {result.output}")


async def crash(folder: Path) -> None:
    """Kill the process during the last step and finish the run in another."""
    for step in ("start", "resume"):
        print(f"\n{step}: a new process", flush=True)
        command = [sys.executable, __file__, "--worker", step, str(folder)]
        worker = await asyncio.create_subprocess_exec(
            *command, stderr=asyncio.subprocess.DEVNULL
        )
        exit_code = await worker.wait()
        if step == "start":
            print(f"  exit code {exit_code}: the process is gone")
            await asyncio.sleep(2.5)
    charges = (folder / "charges.log").read_text().splitlines()
    print(f"\nCharges on the card: {len(charges)}")


async def budget(_folder: Path) -> None:
    """Spend six cents a step until the budget stops the run."""
    spend = LoopBudget(limits=LoopLimits(budget_usd=BUDGET_USD))
    try:
        while True:
            spend.tick()
            spend.charge(COST_PER_STEP)
            print(f"  ${spend.snapshot().cost_usd:.2f} of ${BUDGET_USD:.2f}")
    except BudgetExceededError as stop:
        spent = stop.snapshot.cost_usd
        print(f"  ${spent:.2f}: BudgetExceededError ({stop.reason})")


async def approval(folder: Path) -> None:
    """Pause a refund, ask you, then resume the same run."""
    store = SQLiteCheckpointStore(folder / "approvals.db")

    def refund_payment(order_id: str, amount: int) -> str:
        print(f"  refund_payment ran   ${amount}")
        return "refunded"

    async def attempt(*, resume: bool) -> None:
        run = await init_checkpoint(
            store,
            "Refund A-7",
            {},
            None,
            LoopBudget(),
            run_id="refund-7",
            resume=resume,
        )
        turns = [("refund_payment", PAYMENT), "Refunded."]
        tool = ToolDefinition(
            "refund_payment", refund_payment, "Refund", category="external_side_effect"
        )
        # The orchestrator publishes these controls for every request it serves.
        gate = activate_request_gate(
            {"checkpoint": run},
            autonomy_policy=AutonomyPolicy(level=AutonomyLevel.SEMI_AUTONOMOUS),
        )
        try:
            model = ScriptedModel(*(turns[1:] if resume else turns))
            result = await Agent(tools=[tool], llm_service=model).run(
                "Refund A-7", checkpoint=run
            )
        finally:
            deactivate_request_gate(gate)
        await run.complete(result.output)

    try:
        await attempt(resume=False)
    except ApprovalPendingError:
        saved = await store.load("refund-7")
        assert saved is not None and saved.pending_approval is not None
        print(f"  {saved.pending_approval['tool_name']}   {saved.status}")
        print(f"  {saved.pending_approval['args_preview']}")
    if sys.stdin.isatty():
        answer = await asyncio.to_thread(input, "  Approve? [y/N] ")
        approved = answer.strip().lower() == "y"
    else:
        approved = True
        print("  Approve? [y/N] y")
    await record_approval_decision(store, "refund-7", approved, approver="you")
    if approved:
        await asyncio.sleep(2.5)
        await attempt(resume=True)
    else:
        print("  The refund stays where it is.")


PARTS = {"crash": crash, "budget": budget, "approval": approval}


def main() -> None:
    if sys.argv[1:2] == ["--worker"]:
        step, folder = sys.argv[2], Path(sys.argv[3])
        asyncio.run(ship(folder, resume=step == "resume"))
        return
    names = sys.argv[1:] or list(PARTS)
    if unknown := [name for name in names if name not in PARTS]:
        sys.exit(f"Unknown part {unknown[0]!r}. Choose from: {', '.join(PARTS)}")
    for name in names:
        print(f"\n== {name}")
        with tempfile.TemporaryDirectory() as folder:
            asyncio.run(PARTS[name](Path(folder)))


if __name__ == "__main__":
    main()
