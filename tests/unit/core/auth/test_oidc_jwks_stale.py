"""A refresh of an old JWKS must not stall the requests that hold a usable one.

Stale-while-revalidate: once the cached set is older than
``OIDC_JWKS_MAX_AGE_SECONDS`` exactly one background fetch replaces it while
every caller keeps getting the set it already has. Before, the first caller took
the fetch lock and everyone else queued behind it for the identity provider's
whole latency (up to the fetch timeout, again after every failure backoff), each
queued call holding a worker thread that the rest of the application also uses.

Waiting stays where it must: the very first fetch, an unknown ``kid`` (a key
rotation: the caller needs the new set to decide at all) and a set older than the
hard ceiling, beyond which an unreachable provider means refusing, not guessing.
"""

import asyncio
import threading
import time
from unittest.mock import patch

import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from oidc_test_utils import (
    PREFIX,
    Recorder,
    forged,
    jwks_response,
    make_config,
    make_token,
    settle,
)

from baselith.core.auth import _oidc_jwks
from baselith.core.auth import oidc as oidc_module
from baselith.core.auth._oidc_revocation import OIDCRevocationLedger, _MemoryStore
from baselith.core.auth.oidc import OIDCVerifier
from baselith.core.auth.types import InvalidTokenError
from baselith.core.config.token_lifecycle import TokenLifecycleConfig

MAX_AGE = 3600
HOUR = 3600.0
CEILING = 24 * HOUR
REFRESH_THREAD = "oidc-jwks-refresh"


@pytest.fixture(scope="module")
def rsa_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture(scope="module")
def other_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def ledger():
    return OIDCRevocationLedger(store=_MemoryStore(), cache_prefix=PREFIX)


class FakeIdP:
    """A JWKS endpoint with a latency, an outage switch and a call census."""

    def __init__(self, key, kid="k1", delay=0.0):
        self.serving = (kid, key)
        self.delay = delay
        self.fail: Exception | None = None
        self.calls = 0
        self.in_flight = 0
        self.max_in_flight = 0
        self.threads: list[str] = []
        self._lock = threading.Lock()

    def __call__(self, url, *, timeout):
        with self._lock:
            self.calls += 1
            self.in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self.in_flight)
            self.threads.append(threading.current_thread().name)
        try:
            time.sleep(self.delay)
            if self.fail is not None:
                raise self.fail
            kid, key = self.serving
            return jwks_response(key, kid=kid)
        finally:
            with self._lock:
                self.in_flight -= 1


def _verifier(ledger, max_age=MAX_AGE) -> OIDCVerifier:
    return OIDCVerifier(
        config=make_config(),
        # These tests are about the signing-key set's age, so a verified token is
        # not remembered between calls (the verify cache has its own tests).
        lifecycle=TokenLifecycleConfig(
            OIDC_JWKS_MAX_AGE_SECONDS=max_age, AUTH_REVOCATION_CACHE_SECONDS=0
        ),
        ledger=ledger,
    )


def _age_to(verifier, seconds):
    """Make the cached set look ``seconds`` old."""
    verifier._last_fetch_at = time.monotonic() - seconds


def _run_threads(count, call):
    """Run ``call`` on ``count`` threads at once; return (results, latencies)."""
    results: list[object] = [None] * count
    latencies = [0.0] * count
    gate = threading.Barrier(count)

    def work(i):
        gate.wait()
        started = time.perf_counter()
        try:
            results[i] = call()
        except BaseException as exc:  # handed back to the test thread
            results[i] = exc
        latencies[i] = time.perf_counter() - started

    threads = [threading.Thread(target=work, args=(i,)) for i in range(count)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return results, latencies


@pytest.fixture
def primed(rsa_key, ledger):
    """A verifier whose first fetch is done, against a not-yet-slow IdP."""
    idp = FakeIdP(rsa_key)
    v = _verifier(ledger)
    with patch.object(oidc_module, "_pinned_get", side_effect=idp):
        first = v._fetch_jwk_set()
        yield v, idp, first
        settle(v)


# --------------------------------------------------------------------------- #
# Old, not unusable: serve it, refresh once, in the background
# --------------------------------------------------------------------------- #


def test_a_slow_idp_does_not_stall_callers_that_hold_a_stale_set(primed):
    v, idp, first = primed
    _age_to(v, MAX_AGE + 1)
    idp.delay = 1.0

    results, latencies = _run_threads(12, v._fetch_jwk_set)

    assert all(r is first for r in results)
    assert max(latencies) < 0.5, sorted(latencies)
    settle(v)
    assert idp.calls == 2  # the priming fetch and exactly one refresh
    assert idp.max_in_flight == 1


def test_the_next_request_gets_the_set_the_background_refresh_fetched(
    primed, other_key
):
    v, idp, first = primed
    _age_to(v, MAX_AGE + 1)
    idp.serving = ("k2", other_key)

    assert v._fetch_jwk_set() is first  # the caller is not made to wait
    settle(v)

    second = v._fetch_jwk_set()
    assert second is not first
    assert [k.key_id for k in second.keys] == ["k2"]
    assert time.monotonic() - v._last_fetch_at < 5  # fresh again
    assert idp.calls == 2


async def test_a_slow_idp_does_not_stall_verification_or_starve_the_executor(
    rsa_key, ledger
):
    idp = FakeIdP(rsa_key)
    v = _verifier(ledger)
    # More concurrent verifications than the default executor has threads: if
    # any of them waited on the fetch they would hold their thread and the rest
    # would queue behind them as well.
    tokens = [make_token(rsa_key, headers={"kid": "k1"}) for _ in range(50)]
    with patch.object(oidc_module, "_pinned_get", side_effect=idp):
        await asyncio.to_thread(v._fetch_jwk_set)
        _age_to(v, MAX_AGE + 1)
        idp.delay = 1.0
        started = time.perf_counter()
        users = await asyncio.gather(*(v.verify(t) for t in tokens))
        elapsed = time.perf_counter() - started
        settle(v)

    assert {u.user_id for u in users} == {"okta|123"}
    assert elapsed < 0.5
    assert idp.calls == 2 and idp.max_in_flight == 1
    # The one refresh ran on its own thread, not on the default executor's.
    assert idp.threads[1:] == [REFRESH_THREAD]


def test_a_failing_idp_is_asked_once_per_backoff_while_stale_keeps_serving(primed):
    v, idp, first = primed
    _age_to(v, MAX_AGE + 1)
    idp.fail = RuntimeError("idp down")

    assert v._fetch_jwk_set() is first
    settle(v)
    assert idp.calls == 2
    for _ in range(20):
        assert v._fetch_jwk_set() is first  # inside the backoff: no new fetch
    settle(v)
    assert idp.calls == 2

    v._last_failure_at = time.monotonic() - 10  # backoff over: one more try
    assert v._fetch_jwk_set() is first
    settle(v)
    assert idp.calls == 3


def test_a_failing_idp_keeps_serving_stale_until_the_ceiling_then_refuses(
    primed, monkeypatch
):
    recorder = Recorder()
    monkeypatch.setattr(_oidc_jwks, "logger", recorder)
    v, idp, first = primed
    idp.fail = RuntimeError("idp down")

    _age_to(v, 23 * HOUR)  # old, inside the ceiling
    assert v._fetch_jwk_set() is first
    settle(v)
    assert "serving_stale" in recorder.text()
    assert any(level == "error" for level, _, _ in recorder.records)

    v._last_failure_at = None
    _age_to(v, CEILING + 1)  # past it, provider still down: fail closed
    recorder.records.clear()
    with pytest.raises(InvalidTokenError):
        v._fetch_jwk_set()
    assert [level for level, _, _ in recorder.records] == ["error"]
    assert "ceiling" in recorder.text()

    calls = idp.calls
    with pytest.raises(InvalidTokenError, match="temporarily unavailable"):
        v._fetch_jwk_set()  # inside the backoff: refused without a new call
    assert idp.calls == calls


async def test_past_the_ceiling_with_the_idp_down_verification_is_refused(
    rsa_key, ledger
):
    idp = FakeIdP(rsa_key)
    v = _verifier(ledger)
    token = make_token(rsa_key, headers={"kid": "k1"})
    with patch.object(oidc_module, "_pinned_get", side_effect=idp):
        await asyncio.to_thread(v._fetch_jwk_set)
        assert (await v.verify(token)).user_id == "okta|123"
        idp.fail = RuntimeError("idp down")
        _age_to(v, CEILING + 1)
        with pytest.raises(InvalidTokenError, match="signing key"):
            await v.verify(token)
        # The provider is back: the very next request recovers.
        idp.fail = None
        v._last_failure_at = None
        assert (await v.verify(token)).user_id == "okta|123"


def test_the_ceiling_is_not_shorter_than_a_long_configured_max_age(rsa_key, ledger):
    """Two days of trust configured: the stale window is not shorter than that."""
    idp = FakeIdP(rsa_key)
    v = _verifier(ledger, max_age=48 * 3600)
    with patch.object(oidc_module, "_pinned_get", side_effect=idp):
        first = v._fetch_jwk_set()
        idp.fail = RuntimeError("idp down")
        _age_to(v, 60 * HOUR)  # past 24 h, inside 2 x max age
        assert v._fetch_jwk_set() is first
        settle(v)
        v._last_failure_at = None
        _age_to(v, 97 * HOUR)
        with pytest.raises(InvalidTokenError):
            v._fetch_jwk_set()


def test_a_refresh_that_cannot_get_a_thread_still_serves_the_stale_set(
    primed, monkeypatch
):
    recorder = Recorder()
    monkeypatch.setattr(_oidc_jwks, "logger", recorder)
    v, idp, first = primed
    _age_to(v, MAX_AGE + 1)
    with patch.object(
        threading.Thread, "start", side_effect=RuntimeError("can't start new thread")
    ):
        assert v._fetch_jwk_set() is first
    assert not v._fetch_lock.locked()  # nothing is left holding the fetch
    assert any(level == "error" for level, _, _ in recorder.records)
    assert idp.calls == 1


# --------------------------------------------------------------------------- #
# Where callers do wait, they share one fetch
# --------------------------------------------------------------------------- #


def test_the_first_fetch_is_shared_by_everyone_who_arrives_during_it(rsa_key, ledger):
    idp = FakeIdP(rsa_key, delay=0.2)
    v = _verifier(ledger)
    with patch.object(oidc_module, "_pinned_get", side_effect=idp):
        results, _ = _run_threads(8, v._fetch_jwk_set)
    assert idp.calls == 1
    assert len({id(r) for r in results}) == 1 and results[0] is v._jwk_set


def test_an_unknown_kid_makes_the_callers_that_need_it_share_one_fetch(
    primed, other_key
):
    v, idp, _ = primed
    _age_to(v, 120)  # fresh, but past the forced-refresh cooldown
    idp.serving = ("k2", other_key)
    idp.delay = 0.3

    results, _ = _run_threads(8, lambda: v._resolve_signing_key(forged("k2")))

    expected = other_key.public_key().public_numbers()
    assert all(r.public_numbers() == expected for r in results), results
    assert idp.calls == 2 and idp.max_in_flight == 1


def test_an_unknown_kid_on_a_stale_set_shares_the_one_refresh_in_flight(
    primed, other_key
):
    v, idp, first = primed
    _age_to(v, MAX_AGE + 1)  # old *and* the kid is not in it
    idp.serving = ("k2", other_key)
    idp.delay = 0.3

    results, _ = _run_threads(8, lambda: v._resolve_signing_key(forged("k2")))

    expected = other_key.public_key().public_numbers()
    assert all(r.public_numbers() == expected for r in results), results
    assert idp.calls == 2 and idp.max_in_flight == 1
    assert set(idp.threads[1:]) <= {REFRESH_THREAD}


def test_an_unknown_kid_inside_the_cooldown_never_waits_on_a_slow_idp(primed):
    v, idp, _ = primed
    idp.delay = 1.0  # the flood of forged kids must not reach the slow IdP
    started = time.perf_counter()
    for i in range(20):
        with pytest.raises(KeyError):
            v._resolve_signing_key(forged(f"bogus-{i}"))
    assert time.perf_counter() - started < 0.5
    assert idp.calls == 1


def test_a_set_past_the_ceiling_is_replaced_by_one_fetch_all_callers_wait_for(
    primed, other_key
):
    v, idp, first = primed
    _age_to(v, CEILING + 1)
    idp.serving = ("k2", other_key)
    idp.delay = 0.2

    results, latencies = _run_threads(6, v._fetch_jwk_set)

    assert all(r is not first and r is v._jwk_set for r in results)
    assert min(latencies) >= 0.15  # nobody was handed the unusable set
    assert idp.calls == 2 and idp.max_in_flight == 1


def test_a_waiter_gives_up_after_the_wait_bound(rsa_key, ledger, monkeypatch):
    monkeypatch.setattr(_oidc_jwks, "_JWKS_WAIT_S", 0.1)
    v = _verifier(ledger)
    with patch.object(oidc_module, "_pinned_get") as get:
        with v._fetch_lock:  # a fetch that never ends
            started = time.perf_counter()
            with pytest.raises(InvalidTokenError, match="temporarily unavailable"):
                v._fetch_jwk_set()
            assert time.perf_counter() - started < 2
    assert get.call_count == 0
