"""Rules a mandate must satisfy before the chain logic looks at it.

Three small, pure checks shared by signing, verification and the delegated
registry:

* **finite numbers** — ``nan`` compares false against every clock and every
  cap (an ``expires_at`` of ``nan`` never expires), and ``inf`` breaks the
  money arithmetic; a mandate holding either is refused;
* **bounded lifetime** — a consumed intent stays on the replay ledger for
  :data:`MAX_INTENT_LIFETIME_SECONDS` (plus a margin); an intent that could stay
  valid longer would become replayable when its ledger entry expires;
* **ledger key** — an intent is single-use *per signer*: the key names the
  signing key as well as the intent id, so someone who learns an id cannot
  consume the slot of the real user's intent with a chain signed by their own
  key.
"""

from __future__ import annotations

import hashlib
import math
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

if TYPE_CHECKING:
    from baselith.core.ap2.mandates import CartMandate, IntentMandate

#: Longest an intent may stay valid, counted from the moment it is verified. It
#: is what the replay ledger remembers a consumed intent for (the ledger adds a
#: margin on top, see ``baselith.core.ap2.replay_guard``): seven days covers any
#: sane purchase window while keeping the ledger's keyspace bounded.
MAX_INTENT_LIFETIME_SECONDS = 7 * 24 * 3600

#: Tolerance on the window still ahead of the verifier's clock, for a verifier
#: running a few minutes behind the issuer. Well under the ledger TTL margin.
CLOCK_SKEW_SECONDS = 300


def is_finite_number(value: Any) -> bool:
    """True for a real, finite ``int`` or ``float`` (``bool``, ``nan``, ``inf`` are not)."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return False
    return math.isfinite(value)


def non_finite_fields(fields: Mapping[str, Any]) -> list[str]:
    """The names, in order, of the entries of ``fields`` that are not finite numbers."""
    return [name for name, value in fields.items() if not is_finite_number(value)]


def intent_numbers(intent: IntentMandate) -> dict[str, Any]:
    """Every numeric field of an intent, by name."""
    return {
        "max_price_usd": intent.max_price_usd,
        "expires_at": intent.expires_at,
        "issued_at": intent.issued_at,
    }


def cart_numbers(cart: CartMandate) -> dict[str, Any]:
    """Every floating-point field of a cart, by name."""
    numbers: dict[str, Any] = {"issued_at": cart.issued_at}
    for index, item in enumerate(cart.items):
        numbers[f"items[{index}].unit_price_usd"] = item.unit_price_usd
    return numbers


def lifetime_problem(
    issued_at: float, expires_at: float, now: float | None = None
) -> str | None:
    """Why an intent's validity window outlives the replay ledger, or ``None``.

    Args:
        issued_at: When the intent says it was issued.
        expires_at: When the intent stops being valid.
        now: When given (verification), the window still ahead of this
            instant is bounded too: an intent dated far in the future would
            otherwise outlive the entry written for it today.
    """
    limit = MAX_INTENT_LIFETIME_SECONDS
    lifetime = expires_at - issued_at
    if lifetime > limit:
        return (
            f"intent lifetime of {lifetime:.0f}s exceeds the {limit}s the replay "
            "ledger remembers a consumed intent for"
        )
    if now is not None and expires_at - now > limit + CLOCK_SKEW_SECONDS:
        return (
            f"intent stays valid for {expires_at - now:.0f}s from now, beyond the "
            f"{limit}s the replay ledger remembers a consumed intent for"
        )
    return None


def replay_key(intent_id: str, signer: Ed25519PublicKey) -> str:
    """Ledger key of an intent: the signer's key fingerprint, then the intent id.

    The fingerprint is the SHA-256 of the raw public key, a fixed 64 hex
    characters, so the first ``:`` always ends it and no intent id can forge
    another signer's prefix.
    """
    raw = signer.public_bytes(Encoding.Raw, PublicFormat.Raw)
    return f"{hashlib.sha256(raw).hexdigest()}:{intent_id}"


__all__ = [
    "MAX_INTENT_LIFETIME_SECONDS",
    "cart_numbers",
    "intent_numbers",
    "is_finite_number",
    "lifetime_problem",
    "non_finite_fields",
    "replay_key",
]
