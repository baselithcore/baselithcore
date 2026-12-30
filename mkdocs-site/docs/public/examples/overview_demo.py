"""The README film's order examples. Run with Python 3.12+ and baselith-core.

The profiles, transit times, drafts and quality samples are fixtures.
No model calls, payments, network services or deployments are required.
"""

import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory

from baselith.core.auth.principal import AgentPrincipal
from baselith.core.evaluation.online_monitor import QualityMonitor
from baselith.core.loops import AttemptContext, EngineeredLoop, LoopOutcome
from baselith.core.models.routing import ModelRouter, TaskCategory
from baselith.core.orchestration.checkpoint import Checkpoint, InMemoryCheckpointStore
from baselith.core.orchestration.checkpoint_principal import PRINCIPAL_KEY
from baselith.core.plugins.registry import PluginRegistry
from baselith.core.plugins.skills_service import SkillService
from baselith.core.skill_evolution import ManagedSkillWriter, SkillGate, SkillProposal
from baselith.core.swarm import AgentProfile, Capability, Task, TaskAuction
from baselith.core.world_model import Action, State, StatePredictor


async def skills(root: Path) -> None:
    name = "refund-check"
    rules = ["Find order", "Check amount", "Ask for approval", "Record refund"]
    writer = ManagedSkillWriter(root)
    gate = SkillGate(writer)

    async def coverage(skill: str) -> float:
        body = await writer.read_staged(skill)
        assert body
        return sum(step in body.splitlines() for step in rules) / len(rules)

    def draft(n: int) -> str:
        return "\n".join(
            [
                "## Clarification",
                "Which order is this for?",
                "## Process",
                *rules[:n],
                "## Rationalizations",
                "Do not skip checks for small amounts.",
                "## Verification",
                "Compare the recorded decision with the request.",
            ]
        )

    await writer.stage(
        SkillProposal(name=name, description="Check a refund", body=draft(3))
    )
    for n in (3, 2, 4):
        if n != 3:
            await writer.stage_revision(name, draft(n))
        result = await gate.review(name, coverage)
        print(
            name,
            f"{result.score * len(rules):.0f}/4",
            "published" if result.accepted else "rejected",
        )
    service = SkillService(PluginRegistry(), extra_roots=[("managed", root)])
    assert name in service.render_catalog() and rules[0] not in service.render_catalog()
    activated = await service.activate(name)
    print("Activated", activated.data["name"], activated.data["body"])


def auction() -> None:
    task = Task(description="Ship A-7", required_capabilities=["shipping"])
    market = TaskAuction()
    market.announce_task(task)
    for name, ability, load in [
        ("Clerk", 0.8, 0.6),
        ("Courier", 1, 0.2),
        ("Support", 0.7, 0.4),
    ]:
        agent = AgentProfile(
            name, name, [Capability("shipping", ability)], current_load=load
        )
        bid = market.calculate_bid(agent, task)
        market.submit_bid(bid)
        print(name, f"{bid.combined_score:.2f}")
    print("Assigned to", market.resolve(task.id))


async def delivery() -> None:
    def transit(state: State, action: Action) -> State:
        plan = action.apply(state)
        return plan.set("arrival", plan.get("start") + plan.get("days"))

    plans = await StatePredictor(custom_predictor=transit).compare_outcomes(
        State(variables={"start": 0}),
        [
            Action(name=service, effects={"days": days})
            for service, days in [("Standard", 3), ("Express", 1)]
        ],
    )
    for name, plan in plans.items():
        print(name, "day", plan.get("arrival"))

    # A deliberately stuck planner keeps proposing standard shipping.
    arrival = 0

    async def propose(ctx: AttemptContext) -> None:
        nonlocal arrival
        arrival = plans["Standard"].get("arrival")
        print(ctx.attempt, "Standard", "late" if arrival > 1 else "on time")

    async def verify() -> tuple[bool, str]:
        return (
            arrival <= 1,
            "FAILED test_delivery: missed deadline" if arrival > 1 else "on time",
        )

    async def escalate(result: LoopOutcome) -> None:
        print(result.status, "Review requested")

    await EngineeredLoop(
        act=propose, verify=verify, stall_threshold=3, escalate=escalate
    ).run("Deliver by day one")


async def steer() -> None:
    try:
        from baselith.core.orchestration.run_inbox import stored_messages
        from baselith.core.orchestration.run_messages import send_run_message
    except ModuleNotFoundError as exc:
        if exc.name not in {
            "baselith.core.orchestration.run_inbox",
            "baselith.core.orchestration.run_messages",
        }:
            raise
        print("Run messages not installed. Use the 1.10.0 checkout for this part.")
        return

    owner = AgentPrincipal(user_id="customer", tenant_id="default")
    store = InMemoryCheckpointStore()
    run = Checkpoint(
        run_id="A-7",
        query="Replace it.",
        inputs={PRINCIPAL_KEY: owner.to_dict()},
        status="awaiting_approval",
    )
    await store.save(run)
    await send_run_message(store, run.run_id, "Refund it instead.", owner=owner)
    saved = await store.load(run.run_id)
    print(run.query, stored_messages(saved)[0]["text"])


async def main() -> None:
    with TemporaryDirectory() as folder:
        await skills(Path(folder))
    auction()
    await delivery()
    router = ModelRouter()
    for task in (TaskCategory.CLASSIFICATION, TaskCategory.PLANNING):
        print(task.value, router.select(task).model_id)
    await steer()
    monitor = QualityMonitor(window=3, min_samples=3, floor=0.8)
    for score in [1, 1, 1, 1, 1, 0]:
        event = monitor.observe("orders", "checks", score)
        if event:
            print(event.state, event.reason, f"{event.window_mean:.2f}")


if __name__ == "__main__":
    asyncio.run(main())
