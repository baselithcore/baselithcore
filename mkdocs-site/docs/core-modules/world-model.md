---
title: World Model
description: Internal representation and prediction of world state
---

**Module**: `baselith/core/world_model/`

The World Model gives agents predictive planning: a `State` captures the current
context as variables, an `Action` declares effects/preconditions/cost/risk, and
the subsystem can predict next states, simulate action paths via MCTS, score
risk, and plan rollbacks — all before anything executes in the real world.

!!! note "Library API — not wired by default"
    The prediction, simulation, risk and rollback services are not invoked by
    the default app — call them from host or plugin code.

!!! info "The AP2 payment chain moved"
    The signed-mandate and payment chain (`mandates.py`, `payments.py`,
    `delegated.py`, `mandate_conditions.py`, `replay_guard.py`) is now its own
    package, [`baselith.core.ap2`](ap2.md). The old import paths and the payment
    names exported from this package keep working and are the same objects.

There is **no** `WorldModel` or `Entity` class; the public surface is a set of
data types plus four service classes.

---

## Public API

`baselith.core.world_model` exports:

```python
from baselith.core.world_model import (
    State, Action, Transition, SimulationResult, RiskLevel,  # types
    StatePredictor,    # predict next state from (state, action)
    MCTSSimulator,     # Monte Carlo Tree Search over action paths
    RiskAssessor,      # score action / path risk
    RollbackPlanner,   # plan inverse actions
)
```

| Symbol | Kind | Notes |
|--------|------|-------|
| `State` | dataclass | `variables` dict; `.get`, `.set` (returns new state), `.copy`, `.diff` |
| `Action` | dataclass | `name`, `action_type`, `effects`, `preconditions`, `cost`, `risk_level`, `reversible`; `.can_apply`, `.apply` |
| `Transition` | dataclass | `source_state`, `action`, `target_state`, `probability`, `reward` |
| `SimulationResult` | dataclass | `best_path`, `all_paths`, `goal_reached`; `.best_reward`, `.explored_paths` |
| `RiskLevel` | Enum | `MINIMAL` / `LOW` / `MEDIUM` / `HIGH` / `CRITICAL` |

---

## Usage

```python
from baselith.core.world_model import (
    State, Action, StatePredictor, RiskAssessor, RollbackPlanner,
)
from baselith.core.world_model.types import ActionType

# 1. Describe the current context as a State
state = State(name="deploy", variables={"version": "1.0", "load": 0.7})

# 2. Define an Action with explicit effects
deploy = Action(
    name="deploy_new_version",
    action_type=ActionType.UPDATE,
    effects={"version": "1.1"},
    reversible=True,
)

# 3. Predict the resulting state (async; uses action effects, or an LLM)
predictor = StatePredictor()
next_state = await predictor.predict(state, deploy)
print(next_state.get("version"))  # -> "1.1"

# 4. Assess risk before committing (sync; returns a dict with score + level)
assessor = RiskAssessor()
risk = assessor.assess_action(deploy, state)
if risk["level"].value >= 4:  # RiskLevel.HIGH
    log.warning("Predicted high risk for this deployment.")

# 5. Plan a rollback
planner = RollbackPlanner()
planner.record_action(deploy, state)
rollback = planner.create_rollback(deploy, state_before=state)
if rollback.can_rollback:
    log.info("Rollback is feasible.")
```

`StatePredictor` does not require a configured LLM. Passing
`custom_predictor=` (a deterministic `(state, action) -> state` model) skips
the LLM service entirely, and when no provider is usable — no API key, for
instance — the constructor logs a warning and falls back to applying action
effects instead of raising. A module that builds its predictor at import time
therefore stays importable in a deployment with no model credentials.

For multi-step lookahead, `MCTSSimulator` runs Monte Carlo Tree Search over
candidate action paths (`await simulator.search(...)` returns a
`SimulationResult`), and `StatePredictor.predict_sequence(...)` chains
predictions across a list of actions. `StatePredictor.compare_outcomes(state,
actions)` instead predicts every alternative concurrently from the *same*
state (see [Performance Optimizations](../advanced/performance-optimizations.md))
and pairs each result back to its action with `zip(actions, result_states,
strict=True)`, so a length mismatch between the two raises instead of
mis-attributing an outcome to the wrong action.

## Integration with Reasoning

The World Model is tightly integrated with the Tree-of-Thoughts (`baselith/core/reasoning/`) and MCTS (Monte Carlo Tree Search) logic. By predicting internal states, agents can explore different branches of thought and evaluate the "simulated consequences" of actions without executing them in the real world.

---

---

## Agent-Initiated Commerce

Signed mandates, payment execution, delegated purchasing and replay protection
are documented on their own page: [AP2 — Mandates and Payments](ap2.md).
