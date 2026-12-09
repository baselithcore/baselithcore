"""A consumed intent must stay consumed for as long as the intent is valid.

* The ledger remembers an intent for a fixed time; an intent that stays valid
  longer would become replayable when its entry expires, so an intent's
  lifetime is capped at what the ledger remembers (at signing and at
  verification, the latter also for an ``issued_at`` dated in the future).
* A non-finite number (``nan``, ``inf``) in a mandate is rejected: ``nan``
  made ``expires_at`` compare false against every clock, so the intent never
  expired, and the money math would have raised an arithmetic error.
* A Redis ledger that was configured but could not be built is an error, not a
  silent per-process fallback.
* The ledger key names the signer as well as the intent id, so a third party
  who learns an id cannot burn the slot of the real user's intent.
"""

from __future__ import annotations

import json
import math
import time
from dataclasses import asdict
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from baselith.core.ap2.mandate_checks import MAX_INTENT_LIFETIME_SECONDS
from baselith.core.ap2.mandates import (
    CartItem,
    CartMandate,
    InMemoryReplayGuard,
    IntentMandate,
    MandateChainError,
    MandateReplayError,
    SignedMandate,
    new_cart_id,
    new_intent_id,
    sign_cart,
    sign_intent,
    verify_chain,
)
from baselith.core.ap2.replay_guard import (
    LEDGER_TTL_MARGIN_SECONDS,
    RedisReplayGuard,
    ReplayLedgerUnavailableError,
    build_default_replay_guard,
)

DAY = 24 * 3600.0


def _intent(
    *,
    lifetime: float = 3600.0,
    issued_at: float | None = None,
    intent_id: str | None = None,
    **overrides: Any,
) -> IntentMandate:
    issued = time.time() if issued_at is None else issued_at
    fields: dict[str, Any] = {
        "intent_id": intent_id or new_intent_id(),
        "user_id": "user-1",
        "item_description": "laptop",
        "max_price_usd": 100.0,
        "issued_at": issued,
        "expires_at": issued + lifetime,
    }
    fields.update(overrides)
    return IntentMandate(**fields)


def _cart(intent_id: str, **overrides: Any) -> CartMandate:
    fields: dict[str, Any] = {
        "cart_id": new_cart_id(),
        "intent_id": intent_id,
        "merchant_id": "merchant-1",
        "items": [CartItem(sku="A", quantity=1, unit_price_usd=80.0)],
    }
    fields.update(overrides)
    return CartMandate(**fields)


def _legacy_sign(mandate: IntentMandate | CartMandate, key: Ed25519PrivateKey):
    """Sign the way a foreign or pre-fix signer does: ``NaN`` stays in the bytes."""
    if isinstance(mandate, IntentMandate):
        raw = json.dumps(asdict(mandate), sort_keys=True, separators=(",", ":"))
    else:
        payload = {
            "cart_id": mandate.cart_id,
            "intent_id": mandate.intent_id,
            "merchant_id": mandate.merchant_id,
            "items": [asdict(i) for i in mandate.items],
            "issued_at": mandate.issued_at,
        }
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return SignedMandate(mandate=mandate, signature_hex=key.sign(raw.encode()).hex())


def _verify(signed_intent, signed_cart, user_key, merchant_key, **kw: Any) -> None:
    verify_chain(
        signed_intent,
        signed_cart,
        user_public_key=user_key.public_key(),
        merchant_public_key=merchant_key.public_key(),
        **kw,
    )


# --- (a) an intent cannot outlive its ledger entry ---------------------------


class _ClockedRedis:
    """``SET NX EX`` with expiry against a controllable clock."""

    def __init__(self) -> None:
        self.now = time.time()
        self.store: dict[str, float] = {}

    def set(self, key, value, nx=False, ex=None):
        if self.store.get(key, 0.0) > self.now:
            return None
        self.store[key] = self.now + ex
        return True


def test_default_ledger_outlives_the_longest_intent() -> None:
    client = _ClockedRedis()
    RedisReplayGuard(client).register_once("k")
    ttl = client.store["baselith:ap2:intent:k"] - client.now
    assert ttl >= MAX_INTENT_LIFETIME_SECONDS + LEDGER_TTL_MARGIN_SECONDS


def test_consumed_intent_stays_consumed_until_it_expires() -> None:
    """The longest intent is replay-protected right up to its own expiry."""
    redis = _ClockedRedis()
    guard = RedisReplayGuard(redis)
    user_key, merchant_key = Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()
    intent = _intent(lifetime=MAX_INTENT_LIFETIME_SECONDS, issued_at=redis.now)
    signed_intent = sign_intent(intent, user_key)
    signed_cart = sign_cart(_cart(intent.intent_id, issued_at=redis.now), merchant_key)
    _verify(
        signed_intent,
        signed_cart,
        user_key,
        merchant_key,
        replay_guard=guard,
        now=redis.now,
    )
    last_valid_moment = intent.expires_at - 1
    redis.now = last_valid_moment
    with pytest.raises(MandateReplayError):
        _verify(
            signed_intent,
            signed_cart,
            user_key,
            merchant_key,
            replay_guard=guard,
            now=last_valid_moment,
        )


def test_sign_rejects_a_lifetime_beyond_the_ledger() -> None:
    key = Ed25519PrivateKey.generate()
    sign_intent(_intent(lifetime=MAX_INTENT_LIFETIME_SECONDS), key)  # the cap itself
    with pytest.raises(ValueError, match="lifetime"):
        sign_intent(_intent(lifetime=MAX_INTENT_LIFETIME_SECONDS + 1), key)
    with pytest.raises(ValueError, match="lifetime"):
        sign_intent(_intent(lifetime=30 * DAY), key)


def test_verify_rejects_a_lifetime_beyond_the_ledger_without_consuming_it() -> None:
    """A 30-day intent signed by a peer that skipped ``sign_intent``: its ledger
    entry (7 days) would expire while the intent is still valid."""
    user_key, merchant_key = Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()
    intent = _intent(lifetime=30 * DAY)
    signed_intent = _legacy_sign(intent, user_key)
    signed_cart = sign_cart(_cart(intent.intent_id), merchant_key)
    guard = MagicMock()
    with pytest.raises(MandateChainError, match="lifetime"):
        _verify(signed_intent, signed_cart, user_key, merchant_key, replay_guard=guard)
    guard.register_once.assert_not_called()


def test_verify_rejects_an_intent_dated_far_in_the_future() -> None:
    """A short lifetime starting 20 days from now still outlives the ledger entry
    written today."""
    user_key, merchant_key = Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()
    start = time.time() + 20 * DAY
    intent = _intent(lifetime=3600.0, issued_at=start)
    signed_intent = sign_intent(intent, user_key)
    signed_cart = sign_cart(_cart(intent.intent_id, issued_at=start), merchant_key)
    with pytest.raises(MandateChainError, match="lifetime|remaining|valid"):
        _verify(
            signed_intent,
            signed_cart,
            user_key,
            merchant_key,
            replay_guard=InMemoryReplayGuard(),
        )


def test_shorter_ledger_ttl_is_warned_about(monkeypatch: pytest.MonkeyPatch) -> None:
    import baselith.core.ap2.replay_guard as module

    log = MagicMock()
    monkeypatch.setattr(module, "logger", log)
    RedisReplayGuard(_ClockedRedis(), ttl_seconds=3600)
    assert log.warning.called
    log.reset_mock()
    RedisReplayGuard(_ClockedRedis())
    assert not log.warning.called


# --- (b) non-finite numbers ----------------------------------------------------


@pytest.mark.parametrize("bad", [math.nan, math.inf, -math.inf])
@pytest.mark.parametrize("field", ["max_price_usd", "expires_at", "issued_at"])
def test_sign_intent_rejects_non_finite_numbers(field: str, bad: float) -> None:
    with pytest.raises(ValueError, match="finite"):
        sign_intent(_intent(**{field: bad}), Ed25519PrivateKey.generate())


@pytest.mark.parametrize("bad", [math.nan, math.inf])
def test_sign_cart_rejects_non_finite_numbers(bad: float) -> None:
    key = Ed25519PrivateKey.generate()
    with pytest.raises(ValueError, match="finite"):
        sign_cart(_cart("i", issued_at=bad), key)
    with pytest.raises(ValueError, match="finite"):
        sign_cart(
            _cart("i", items=[CartItem(sku="A", quantity=1, unit_price_usd=bad)]), key
        )


def test_nan_expiry_does_not_make_an_intent_immortal() -> None:
    """``now >= nan`` is False: before the fix a validly-signed ``expires_at`` of
    ``NaN`` never expired. The chain is refused, naming the reason."""
    user_key, merchant_key = Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()
    intent = _intent(expires_at=math.nan)
    signed_intent = _legacy_sign(intent, user_key)
    signed_cart = sign_cart(_cart(intent.intent_id), merchant_key)
    with pytest.raises(MandateChainError, match="finite"):
        _verify(
            signed_intent,
            signed_cart,
            user_key,
            merchant_key,
            replay_guard=InMemoryReplayGuard(),
        )


@pytest.mark.parametrize("bad", [math.nan, math.inf])
def test_non_finite_price_is_a_chain_error_not_an_arithmetic_one(bad: float) -> None:
    user_key, merchant_key = Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()
    intent = _intent(max_price_usd=bad)
    signed_intent = _legacy_sign(intent, user_key)
    signed_cart = sign_cart(_cart(intent.intent_id), merchant_key)
    with pytest.raises(MandateChainError, match="finite"):
        _verify(
            signed_intent,
            signed_cart,
            user_key,
            merchant_key,
            replay_guard=InMemoryReplayGuard(),
        )


def test_non_finite_cart_values_are_a_chain_error() -> None:
    user_key, merchant_key = Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()
    intent = _intent()
    signed_intent = sign_intent(intent, user_key)
    cart = _cart(
        intent.intent_id,
        items=[CartItem(sku="A", quantity=1, unit_price_usd=math.nan)],
    )
    with pytest.raises(MandateChainError, match="finite"):
        _verify(
            signed_intent,
            _legacy_sign(cart, merchant_key),
            user_key,
            merchant_key,
            replay_guard=InMemoryReplayGuard(),
        )


def test_non_finite_number_inside_conditions_cannot_be_signed() -> None:
    with pytest.raises(ValueError):
        sign_intent(
            _intent(conditions={"max_shipping_usd": math.nan}),
            Ed25519PrivateKey.generate(),
        )


# --- (c) a configured Redis ledger that cannot be built is an error -------------


def _redis_configured(monkeypatch: pytest.MonkeyPatch, url: str = "redis://x:6379/0"):
    monkeypatch.setattr(
        "baselith.core.config.get_storage_config",
        lambda: SimpleNamespace(cache_backend="redis", cache_redis_url=url),
    )
    monkeypatch.setattr(
        "baselith.core.config.environment.is_production_env", lambda: False
    )


def test_redis_construction_failure_is_not_a_silent_downgrade(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import baselith.core.ap2.replay_guard as module

    _redis_configured(monkeypatch)
    log = MagicMock()
    monkeypatch.setattr(module, "logger", log)

    def boom(url: str, **kw: Any) -> Any:
        raise RuntimeError(f"cannot reach {url}")

    monkeypatch.setattr("baselith.core.cache.redis_sync.create_sync_redis_client", boom)
    with pytest.raises(ReplayLedgerUnavailableError) as info:
        build_default_replay_guard()
    assert "redis://x" not in str(info.value)  # a URL may carry a password
    assert log.error.called


def test_a_failed_default_guard_is_retried_not_memoized(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import baselith.core.ap2.mandates as mandates

    _redis_configured(monkeypatch)
    monkeypatch.setattr(mandates, "_DEFAULT_REPLAY_GUARD", None)
    attempts = {"n": 0}

    def flaky(url: str, **kw: Any) -> Any:
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise RuntimeError("down")
        return _ClockedRedis()

    monkeypatch.setattr(
        "baselith.core.cache.redis_sync.create_sync_redis_client", flaky
    )
    user_key, merchant_key = Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()
    intent = _intent()
    signed_intent = sign_intent(intent, user_key)
    signed_cart = sign_cart(_cart(intent.intent_id), merchant_key)
    with pytest.raises(ReplayLedgerUnavailableError):
        _verify(signed_intent, signed_cart, user_key, merchant_key)
    _verify(signed_intent, signed_cart, user_key, merchant_key)  # recovered
    monkeypatch.setattr(mandates, "_DEFAULT_REPLAY_GUARD", None)


def test_no_redis_configured_still_falls_back_to_memory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "baselith.core.config.get_storage_config",
        lambda: SimpleNamespace(cache_backend="local", cache_redis_url=""),
    )
    monkeypatch.setattr(
        "baselith.core.config.environment.is_production_env", lambda: False
    )
    assert isinstance(build_default_replay_guard(), InMemoryReplayGuard)


# --- the ledger key names the signer ----------------------------------------------


class _SpyGuard:
    def __init__(self) -> None:
        self.keys: list[str] = []
        self._seen: set[str] = set()

    def register_once(self, key: str) -> bool:
        self.keys.append(key)
        if key in self._seen:
            return False
        self._seen.add(key)
        return True


def test_ledger_key_binds_the_signer_to_the_intent_id() -> None:
    guard = _SpyGuard()
    user_key, merchant_key = Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()
    intent = _intent()
    _verify(
        sign_intent(intent, user_key),
        sign_cart(_cart(intent.intent_id), merchant_key),
        user_key,
        merchant_key,
        replay_guard=guard,
    )
    (key,) = guard.keys
    assert key != intent.intent_id
    assert key.endswith(f":{intent.intent_id}")
    fingerprint = key.removesuffix(f":{intent.intent_id}")
    assert len(fingerprint) == 64
    assert all(c in "0123456789abcdef" for c in fingerprint)


def test_a_third_party_cannot_burn_the_real_users_intent_slot() -> None:
    """The attacker learned an intent id and verifies a chain of their own under
    it first. The real user's chain, same id, different key, is not refused."""
    guard = InMemoryReplayGuard()
    merchant_key = Ed25519PrivateKey.generate()
    attacker_key, user_key = Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()
    shared_id = new_intent_id()

    attacker_intent = _intent(intent_id=shared_id)
    _verify(
        sign_intent(attacker_intent, attacker_key),
        sign_cart(_cart(shared_id), merchant_key),
        attacker_key,
        merchant_key,
        replay_guard=guard,
    )
    user_intent = _intent(intent_id=shared_id)
    signed_user_intent = sign_intent(user_intent, user_key)
    signed_cart = sign_cart(_cart(shared_id), merchant_key)
    _verify(signed_user_intent, signed_cart, user_key, merchant_key, replay_guard=guard)
    # ... and each is still single-use under its own key.
    with pytest.raises(MandateReplayError):
        _verify(
            signed_user_intent, signed_cart, user_key, merchant_key, replay_guard=guard
        )


# --- the delegated registry refuses what could not be kept single-use -----------


def test_delegated_registration_refuses_an_intent_that_outlives_the_ledger() -> None:
    from baselith.core.ap2.delegated import DelegatedPurchaseAgent

    user_key = Ed25519PrivateKey.generate()
    agent = DelegatedPurchaseAgent(
        MagicMock(),
        user_public_key_resolver=lambda _user: user_key.public_key(),
        replay_guard=InMemoryReplayGuard(),
    )
    long_lived = _legacy_sign(_intent(lifetime=30 * DAY), user_key)
    with pytest.raises(MandateChainError, match="lifetime"):
        agent.register(long_lived)
    assert len(agent) == 0
    agent.register(sign_intent(_intent(lifetime=DAY), user_key))
    assert len(agent) == 1


class TestClockSkewAtTheLifetimeCap:
    """A verifier a few minutes behind the issuer must not refuse an intent at the cap."""

    def test_an_intent_at_the_cap_verifies_with_a_slightly_slow_clock(self) -> None:
        from baselith.core.ap2.mandate_checks import (
            CLOCK_SKEW_SECONDS,
            MAX_INTENT_LIFETIME_SECONDS,
            lifetime_problem,
        )

        issued = 1_000_000.0
        expires = issued + MAX_INTENT_LIFETIME_SECONDS

        assert lifetime_problem(issued, expires, now=issued - 120) is None
        assert (
            lifetime_problem(issued, expires, now=issued - CLOCK_SKEW_SECONDS) is None
        )

    def test_a_future_dated_intent_beyond_the_skew_is_still_refused(self) -> None:
        from baselith.core.ap2.mandate_checks import (
            CLOCK_SKEW_SECONDS,
            MAX_INTENT_LIFETIME_SECONDS,
            lifetime_problem,
        )

        issued = 1_000_000.0
        expires = issued + MAX_INTENT_LIFETIME_SECONDS

        assert (
            lifetime_problem(issued, expires, now=issued - CLOCK_SKEW_SECONDS - 60)
            is not None
        )

    def test_the_skew_is_well_inside_the_ledger_ttl_margin(self) -> None:
        from baselith.core.ap2.mandate_checks import CLOCK_SKEW_SECONDS

        assert CLOCK_SKEW_SECONDS < 3600  # the replay ledger keeps an entry 1 h longer
