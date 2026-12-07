"""Compatibility path: ``baselith.core.world_model.payments`` is now :mod:`baselith.core.ap2.payments`.

The AP2 payment authorisation chain moved out of ``world_model`` into its own
package. Every public name keeps importing from here, and is the same object as
the one in the new location, so ``isinstance`` checks and module-level state are
shared between the two paths.
"""

from baselith.core.ap2.payments import (
    InMemoryReceiptStore,
    PaymentExecutionError,
    PaymentExecutor,
    PaymentReceipt,
    PaymentStatus,
    ReceiptStore,
    execute_payment,
)

__all__ = [
    "InMemoryReceiptStore",
    "PaymentExecutionError",
    "PaymentExecutor",
    "PaymentReceipt",
    "PaymentStatus",
    "ReceiptStore",
    "execute_payment",
]
