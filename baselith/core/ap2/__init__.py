"""AP2: signed payment mandates for agent-initiated commerce.

An agent that buys something on a person's behalf has to prove, to the merchant
and to anyone auditing afterwards, that the person authorised exactly that. This
package is that proof, end to end:

* :mod:`~baselith.core.ap2.mandates` — the protocol: an ``IntentMandate`` the user
  signs (what may be bought, the price ceiling, the conditions), a ``CartMandate``
  signed against it, Ed25519 signatures over a canonical encoding, and
  ``verify_chain``, which walks the chain so a cart can never exceed what the
  intent allowed;
* :mod:`~baselith.core.ap2.mandate_conditions` — the signed conditions an intent
  carries, evaluated against a cart;
* :mod:`~baselith.core.ap2.replay_guard` — one-use enforcement of an intent, in
  process or across replicas, failing closed when the shared ledger is down;
* :mod:`~baselith.core.ap2.payments` — the execution seam: a ``PaymentExecutor``
  protocol the payment-provider adapters implement, ``execute_payment``, receipts
  and the audit trail of every outcome;
* :mod:`~baselith.core.ap2.delegated` — human-not-present purchasing under a
  pre-signed intent.

It used to live inside ``baselith.core.world_model``, next to an unrelated
predictive simulation. The two have nothing in common and a signature chain
should not share a compatibility promise with a research sketch, so they are
separate packages. Every name ``world_model`` offered still imports from there.
"""

from baselith.core.ap2.delegated import (
    DelegatedPurchaseAgent,
    DelegationRegistryFullError,
)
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
from baselith.core.ap2.payments import (
    InMemoryReceiptStore,
    PaymentExecutionError,
    PaymentExecutor,
    PaymentReceipt,
    PaymentStatus,
    ReceiptStore,
    execute_payment,
)
from baselith.core.ap2.replay_guard import (
    RedisReplayGuard,
    ReplayLedgerUnavailableError,
    build_default_replay_guard,
)

__all__ = [
    "CartItem",
    "CartMandate",
    "DelegatedPurchaseAgent",
    "DelegationRegistryFullError",
    "InMemoryReceiptStore",
    "InMemoryReplayGuard",
    "IntentMandate",
    "MandateChainError",
    "MandateError",
    "MandateReplayError",
    "MandateSignatureError",
    "PaymentExecutionError",
    "PaymentExecutor",
    "PaymentReceipt",
    "PaymentStatus",
    "ReceiptStore",
    "RedisReplayGuard",
    "ReplayGuard",
    "ReplayLedgerUnavailableError",
    "SignedMandate",
    "build_default_replay_guard",
    "conditions_enforced",
    "evaluate_intent_conditions",
    "execute_payment",
    "new_cart_id",
    "new_intent_id",
    "sign_cart",
    "sign_intent",
    "verify_chain",
    "verify_signature",
]
