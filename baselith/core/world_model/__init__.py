"""
World Model Module

Provides predictive planning capabilities for agents.
Enables "what-if" analysis and simulation of future states
before taking actions.

Key Concepts:
- State: Representation of current world/context
- Action: Possible action an agent can take
- Transition: State -> Action -> Next State
- Simulation: Monte Carlo exploration of action paths

The AP2 payment authorisation chain (signed mandates, payment execution,
delegated purchasing, replay protection) used to live here and is now
:mod:`baselith.core.ap2`. The payment names below, and the modules
``mandates``, ``mandate_conditions``, ``payments``, ``delegated`` and
``replay_guard``, still import from this package and are the same objects.
"""

from .delegated import DelegatedPurchaseAgent, DelegationRegistryFullError
from .payments import (
    InMemoryReceiptStore,
    PaymentExecutionError,
    PaymentExecutor,
    PaymentReceipt,
    PaymentStatus,
    ReceiptStore,
    execute_payment,
)
from .risk_assessor import RiskAssessor
from .rollback import RollbackPlanner
from .simulation import MCTSSimulator
from .state_predictor import StatePredictor
from .types import Action, RiskLevel, SimulationResult, State, Transition

__all__ = [
    "Action",
    "DelegatedPurchaseAgent",
    "DelegationRegistryFullError",
    "InMemoryReceiptStore",
    "MCTSSimulator",
    "PaymentExecutionError",
    "PaymentExecutor",
    "PaymentReceipt",
    "PaymentStatus",
    "ReceiptStore",
    "RiskAssessor",
    "RiskLevel",
    "RollbackPlanner",
    "SimulationResult",
    "State",
    "StatePredictor",
    "Transition",
    "execute_payment",
]
