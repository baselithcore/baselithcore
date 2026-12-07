"""Compatibility path: ``baselith.core.world_model.delegated`` is now :mod:`baselith.core.ap2.delegated`.

The AP2 payment authorisation chain moved out of ``world_model`` into its own
package. Every public name keeps importing from here, and is the same object as
the one in the new location, so ``isinstance`` checks and module-level state are
shared between the two paths.
"""

from baselith.core.ap2.delegated import (
    DelegatedPurchaseAgent,
    DelegationRegistryFullError,
)

__all__ = [
    "DelegatedPurchaseAgent",
    "DelegationRegistryFullError",
]
