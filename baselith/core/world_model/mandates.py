"""Compatibility path: ``baselith.core.world_model.mandates`` is now :mod:`baselith.core.ap2.mandates`.

The AP2 payment authorisation chain moved out of ``world_model`` into its own
package. Every public name keeps importing from here, and is the same object as
the one in the new location, so ``isinstance`` checks and module-level state are
shared between the two paths.
"""

from baselith.core.ap2.mandate_conditions import (
    conditions_enforced,
    evaluate_intent_conditions,
)
from baselith.core.ap2.mandates import (
    CartItem,
    CartMandate,
    InMemoryReplayGuard,
    IntentMandate,
    MandateChainError,
    MandateError,
    MandateReplayError,
    MandateSignatureError,
    ReplayGuard,
    SignedMandate,
    new_cart_id,
    new_intent_id,
    sign_cart,
    sign_intent,
    verify_chain,
    verify_signature,
)

__all__ = [
    "conditions_enforced",
    "evaluate_intent_conditions",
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
]
