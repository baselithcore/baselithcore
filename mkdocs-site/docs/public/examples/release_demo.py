"""Rehearse a rollout with BaselithCore. No model calls or deployments.

Run with Python 3.12+ and baselith-core installed. Change PILOT_PERCENT
to 20 to try a branch that still exceeds the exposure limit.
"""

import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory

from baselith.core.loops import AttemptContext, EngineeredLoop, LoopOutcome
from baselith.core.orchestration.checkpoint import Checkpoint, InMemoryCheckpointStore
from baselith.core.orchestration.checkpoint_history import fork_run
from baselith.core.skill_evolution import ManagedSkillWriter, SkillGate, SkillProposal
from baselith.core.swarm import AgentProfile, Capability, Task, TaskAuction
from baselith.core.world_model import Action, State, StatePredictor

PILOT_PERCENT = 5
MAX_EXPOSURE = 100


def assign() -> str:
    """Bid with three fictional profiles using the built-in scoring function."""
    task = Task(description="Plan release", required_capabilities=["rollout"])
    auction = TaskAuction()
    auction.announce_task(task)
    for name, proficiency, load in [
        ("Build", 0.8, 0.6),
        ("Release", 1.0, 0.2),
        ("QA", 0.7, 0.4),
    ]:
        agent = AgentProfile(
            name, name, [Capability("rollout", proficiency)], current_load=load
        )
        bid = auction.calculate_bid(agent, task)
        auction.submit_bid(bid)
        print(f"{name:8} bid {bid.combined_score:.2f}")
    winner = auction.resolve(task.id)
    if winner is None:
        raise RuntimeError("No bids accepted")
    return winner


def simulate(state: State, action: Action) -> State:
    """A transparent, deterministic model of initial user exposure."""
    result = action.apply(state)
    return result.set("exposed", result.get("users") * result.get("percent") // 100)


async def check(plan: State) -> LoopOutcome:
    # A fixed proposal stands in for a model that keeps suggesting the same plan.
    proposal = 0

    async def propose(ctx: AttemptContext) -> None:
        nonlocal proposal
        proposal = plan.get("exposed")
        print(f"  Attempt {ctx.attempt}: {proposal} users")

    async def verify() -> tuple[bool, str]:
        if proposal <= MAX_EXPOSURE:
            return True, "Within limit"
        return False, "FAILED test_exposure: rollout exceeds the limit"

    async def escalate(outcome: LoopOutcome) -> None:
        print(
            f"  {outcome.status} after {outcome.attempts} attempts. Review requested."
        )

    loop = EngineeredLoop(
        act=propose, verify=verify, stall_threshold=3, escalate=escalate
    )
    return await loop.run(f"Expose at most {MAX_EXPOSURE} users")


async def evaluate_skill(root: Path) -> None:
    """Check coverage of four required instructions in two hand-written drafts."""
    writer = ManagedSkillWriter(root)
    gate = SkillGate(writer)
    rules = ["Count users", "Check exposure", "Ask for approval", "Plan rollback"]

    async def score(name: str) -> float:
        draft = await writer.read_staged(name)
        if not draft:
            raise ValueError("Missing draft")
        return sum(rule in draft.splitlines() for rule in rules) / len(rules)

    name = "release-checklist"
    await writer.stage(
        SkillProposal(
            name=name, description="Review a rollout plan", body="\n".join(rules[:3])
        )
    )
    baseline = await gate.review(name, score)
    print(f"Baseline coverage: {baseline.score:.0%}")
    for revision in [rules[:2], rules]:
        await writer.stage_revision(name, "\n".join(revision))
        decision = await gate.review(name, score)
        print(
            f"Revision: {decision.score:.0%} — {'published' if decision.accepted else 'rejected'}"
        )


async def main() -> None:
    winner = assign()
    print(f"Assigned to {winner}")
    state = State(variables={"users": 1000, "percent": 0})
    predictor = StatePredictor(custom_predictor=simulate)
    plans = await predictor.compare_outcomes(
        state,
        [
            Action(name="full", effects={"percent": 100}),
            Action(name="pilot", effects={"percent": PILOT_PERCENT}),
        ],
    )
    store = InMemoryCheckpointStore(history_enabled=True)
    original = Checkpoint(run_id="full", query="Plan release", inputs={"owner": winner})
    await store.save(original)
    snapshot = original.version
    for name, plan in plans.items():
        print(f"{name}: {plan.get('percent')}% of {plan.get('users')} users")
        run = (
            original
            if name == "full"
            else await fork_run(
                store, original.run_id, version=snapshot, new_run_id=name
            )
        )
        if run is None:
            raise RuntimeError("Missing planning snapshot")
        outcome = await check(plan)
        run.plugin_data = {"exposure": plan.get("exposed"), "verdict": outcome.status}
        await store.save(run)

    for name in plans:
        saved = await store.load(name)
        if saved is not None:
            print(f"{name} verdict: {saved.plugin_data['verdict']}")
    with TemporaryDirectory() as tmp:
        await evaluate_skill(Path(tmp) / "skills")
    print("Simulation complete. No release deployed.")


if __name__ == "__main__":
    asyncio.run(main())
