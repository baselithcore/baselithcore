"""Compatibility path: ``baselith.core.world_model.mandate_conditions`` is now :mod:`baselith.core.ap2.mandate_conditions`.

The AP2 payment authorisation chain moved out of ``world_model`` into its own
package. Every public name keeps importing from here, and is the same object as
the one in the new location, so ``isinstance`` checks and module-level state are
shared between the two paths.
"""

from baselith.core.ap2.mandate_conditions import (
    conditions_enforced,
    evaluate_intent_conditions,
)

__all__ = [
    "conditions_enforced",
    "evaluate_intent_conditions",
]
