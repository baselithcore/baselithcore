"""The surface of ``world_model`` and of the AP2 mandate modules, pinned.

``world_model`` holds two unrelated things: a predictive simulation (state
predictor, MCTS, risk assessment, rollback planning) and the AP2 payment
authorisation chain (signed mandates, payment execution, delegated purchase,
replay protection). The second half is a security-sensitive protocol surface
with its own pace of change, and moved to its own package. These tests state
what the old import paths must keep offering, and that the two halves stay
independent, so the split cannot silently lose a name or grow a dependency.
"""

from __future__ import annotations

import ast
import importlib
import importlib.util
from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit]

CORE = Path(__file__).resolve().parents[4] / "baselith" / "core"

WORLD_MODEL_EXPORTS = [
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

#: What each mandate module offered as public names (everything not underscored).
MANDATE_MODULE_NAMES = {
    "mandates": [
        "CartItem",
        "CartMandate",
        "InMemoryReplayGuard",
        "IntentMandate",
        "MandateChainError",
        "MandateError",
        "MandateReplayError",
        "MandateSignatureError",
        "ReplayGuard",
        "SignedMandate",
        "new_cart_id",
        "new_intent_id",
        "sign_cart",
        "sign_intent",
        "verify_chain",
        "verify_signature",
    ],
    "mandate_conditions": ["conditions_enforced", "evaluate_intent_conditions"],
    "payments": [
        "InMemoryReceiptStore",
        "PaymentExecutionError",
        "PaymentExecutor",
        "PaymentReceipt",
        "PaymentStatus",
        "ReceiptStore",
        "execute_payment",
    ],
    "delegated": ["DelegatedPurchaseAgent", "DelegationRegistryFullError"],
    "replay_guard": [
        "RedisReplayGuard",
        "ReplayLedgerUnavailableError",
        "build_default_replay_guard",
    ],
}

SIMULATION_MODULES = [
    "risk_assessor",
    "rollback",
    "simulation",
    "state_predictor",
    "types",
]
#: Everything the mandate modules import from the rest of the framework.
MANDATE_EXTERNAL_IMPORTS = {
    "baselith.core.cache.redis_sync",
    "baselith.core.config",
    "baselith.core.config.environment",
    "baselith.core.observability",
    "baselith.core.observability.audit",
    "baselith.core.observability.logging",
    "baselith.core.utils.logsafe",
}


def _home() -> str:
    """The package the mandate modules are defined in right now."""
    return "ap2" if (CORE / "ap2" / "mandates.py").exists() else "world_model"


def _imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module and not node.level:
            found.add(node.module)
        elif isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
    return found


def test_the_world_model_package_exports_exactly_what_it_always_did():
    import baselith.core.world_model as world_model

    assert sorted(world_model.__all__) == WORLD_MODEL_EXPORTS
    for name in WORLD_MODEL_EXPORTS:
        assert getattr(world_model, name) is not None


@pytest.mark.parametrize("module", sorted(MANDATE_MODULE_NAMES))
def test_every_public_mandate_name_still_imports_from_the_old_path(module):
    old = importlib.import_module(f"baselith.core.world_model.{module}")

    for name in MANDATE_MODULE_NAMES[module]:
        assert hasattr(old, name), f"{module}.{name} is gone from the old path"


def test_the_mandate_modules_import_nothing_new_from_the_framework():
    home = CORE / _home()
    seen: set[str] = set()
    for module in MANDATE_MODULE_NAMES:
        for dotted in _imports(home / f"{module}.py"):
            if not dotted.startswith("baselith."):
                continue
            if dotted.startswith(("baselith.core.world_model", "baselith.core.ap2")):
                continue
            seen.add(dotted)

    assert seen == MANDATE_EXTERNAL_IMPORTS


def test_the_simulation_half_does_not_import_the_mandate_half():
    mandate_words = ("ap2", "mandates", "mandate_conditions", "payments", "delegated")
    for module in SIMULATION_MODULES:
        for dotted in _imports(CORE / "world_model" / f"{module}.py"):
            parts = dotted.split(".")
            assert not (
                dotted.startswith("baselith.core.ap2")
                or (
                    dotted.startswith("baselith.core.world_model")
                    and parts[-1] in mandate_words + ("replay_guard",)
                )
            ), f"{module} imports {dotted}"


def test_the_environment_variables_the_mandate_modules_read_are_unchanged():
    home = CORE / _home()
    names: set[str] = set()
    for module in MANDATE_MODULE_NAMES:
        tree = ast.parse((home / f"{module}.py").read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in {"getenv", "get"}
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
                and node.args[0].value.isupper()
            ):
                names.add(node.args[0].value)

    assert names == {"BASELITH_AP2_ENFORCE_CONDITIONS"}
