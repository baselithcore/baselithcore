"""The old ``world_model`` mandate paths are the same objects as the ``ap2`` ones."""

from __future__ import annotations

import importlib

import pytest

pytestmark = [pytest.mark.unit]

MODULES = ["mandates", "mandate_conditions", "payments", "delegated", "replay_guard"]


@pytest.mark.parametrize("module", MODULES)
def test_every_public_name_is_the_same_object_on_both_paths(module):
    old = importlib.import_module(f"baselith.core.world_model.{module}")
    new = importlib.import_module(f"baselith.core.ap2.{module}")

    assert new.__all__, f"ap2.{module} must declare __all__"
    assert set(new.__all__) <= set(old.__all__)
    for name in new.__all__:
        assert getattr(old, name) is getattr(new, name), name


def test_the_old_mandates_path_still_offers_the_condition_helpers():
    # The old module had no ``__all__``, so everything public in its namespace
    # was importable, the two helpers it imported from its sibling included.
    from baselith.core.ap2 import mandate_conditions
    from baselith.core.world_model import mandates

    assert mandates.conditions_enforced is mandate_conditions.conditions_enforced
    assert (
        mandates.evaluate_intent_conditions
        is mandate_conditions.evaluate_intent_conditions
    )
    namespace: dict[str, object] = {}
    exec("from baselith.core.world_model.mandates import *", namespace)
    assert {"verify_chain", "conditions_enforced"} <= set(namespace)


def test_the_package_surfaces_agree():
    import baselith.core.ap2 as ap2
    import baselith.core.world_model as world_model

    shared = set(ap2.__all__) & set(world_model.__all__)
    assert shared, "the two packages share the payment names"
    for name in shared:
        assert getattr(world_model, name) is getattr(ap2, name), name


def test_a_receipt_built_through_one_path_passes_isinstance_through_the_other():
    from baselith.core.ap2.payments import InMemoryReceiptStore as new_store
    from baselith.core.world_model.payments import InMemoryReceiptStore as old_store

    assert old_store is new_store
    assert isinstance(new_store(), old_store)


def test_the_default_replay_guard_is_one_shared_instance_across_both_paths():
    from baselith.core.ap2 import mandates as new
    from baselith.core.world_model import mandates as old

    assert old.InMemoryReplayGuard is new.InMemoryReplayGuard
    # The module-level state lives in ap2 only; the shim holds no copy of it.
    assert not hasattr(old, "_DEFAULT_REPLAY_GUARD")


def test_the_shims_define_nothing_of_their_own():
    import ast
    import inspect

    for module in MODULES:
        old = importlib.import_module(f"baselith.core.world_model.{module}")
        tree = ast.parse(inspect.getsource(old))
        own = [
            n
            for n in tree.body
            if isinstance(n, ast.FunctionDef | ast.ClassDef | ast.AsyncFunctionDef)
        ]
        assert own == [], f"{module} shim defines {[n.name for n in own]}"
