"""TOTP guards that survive a flood and a second worker.

Two weaknesses of the process-local guard, pinned here:

* it lived in one process, so a code observed on worker A was accepted again on
  worker B;
* its LRU cap forgot the *oldest* identity to make room, so a flood of other
  identities reset a victim's lockout or re-opened the code they had just used.
"""

import threading

import pytest

from baselith.core.auth import mfa_guard
from baselith.core.auth.mfa import (
    TOTPProvider,
    generate_secret,
    generate_totp,
)
from baselith.core.auth.mfa_guard import (
    InMemoryTOTPGuard,
    RedisTOTPGuard,
    build_default_totp_guard,
    retention_seconds_for,
)


class Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


# --------------------------------------------------------------------------- #
# Redis-backed guard
# --------------------------------------------------------------------------- #


@pytest.fixture
def workers(fake_sync_redis):
    """Two guards over one Redis: two workers of the same deployment."""
    return (
        RedisTOTPGuard(fake_sync_redis, retention_seconds=120),
        RedisTOTPGuard(fake_sync_redis, retention_seconds=120),
    )


def test_a_code_used_on_one_worker_is_refused_on_the_other(workers):
    a, b = workers
    assert a.consume("alice", 100) is True
    assert b.consume("alice", 100) is False


def test_an_older_code_than_one_already_consumed_is_refused(workers):
    a, b = workers
    assert a.consume("alice", 100) is True
    assert b.consume("alice", 99) is False  # in-window but older
    assert b.consume("alice", 101) is True


def test_identities_are_independent(workers):
    a, b = workers
    assert a.consume("alice", 100) is True
    assert b.consume("bob", 100) is True


def test_concurrent_consumption_of_one_step_has_exactly_one_winner(workers):
    a, b = workers
    results: list[bool] = []

    def attempt(guard):
        results.append(guard.consume("alice", 100))

    threads = [threading.Thread(target=attempt, args=(g,)) for g in (a, b) * 4]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count(True) == 1


def test_a_step_stays_consumed_for_the_whole_window_then_is_forgotten(
    workers, fake_sync_redis
):
    a, _ = workers
    a.consume("alice", 100)
    fake_sync_redis.now += 119
    assert a.consume("alice", 100) is False
    fake_sync_redis.now += 2
    # Outside the acceptance window the code no longer verifies anyway.
    assert a.consume("alice", 100) is True


def test_failures_are_counted_across_workers(workers):
    a, b = workers
    for guard in (a, b, a, b, a):
        guard.record_failure("alice")
    assert a.allow_attempt("alice") is False
    assert b.allow_attempt("alice") is False
    assert a.allow_attempt("bob") is True


def test_the_failure_window_expires(workers, fake_sync_redis):
    a, _ = workers
    for _ in range(5):
        a.record_failure("alice")
    assert a.allow_attempt("alice") is False
    fake_sync_redis.now += 301
    assert a.allow_attempt("alice") is True


def test_the_failure_counter_always_has_a_ttl(workers, fake_sync_redis):
    """An INCR that outlived its window would be a permanent lockout."""
    a, _ = workers
    a.record_failure("alice")
    (key,) = fake_sync_redis.keys()
    assert fake_sync_redis.ttl(key) > 0


def test_a_counter_recreated_by_incr_gets_its_ttl_back(workers, fake_sync_redis):
    """The key expired between the NX create and the INCR."""
    a, _ = workers
    real_set = fake_sync_redis.set

    def set_then_expire(key, value, nx=False, ex=None):
        result = real_set(key, value, nx=nx, ex=ex)
        fake_sync_redis._data.pop(key, None)  # expires right after
        return result

    fake_sync_redis.set = set_then_expire
    a.record_failure("alice")
    (key,) = fake_sync_redis.keys()
    assert fake_sync_redis.ttl(key) > 0


def test_a_success_clears_the_failure_window(workers):
    a, b = workers
    for _ in range(4):
        a.record_failure("alice")
    assert b.consume("alice", 100) is True
    for _ in range(4):
        a.record_failure("alice")
    assert a.allow_attempt("alice") is True


def test_identities_never_appear_in_the_key_space(workers, fake_sync_redis):
    a, _ = workers
    a.record_failure("alice@example.com")
    a.consume("alice@example.com", 100)
    assert fake_sync_redis.keys()
    assert not any("alice" in key for key in fake_sync_redis.keys())


def test_a_redis_outage_degrades_to_the_per_process_guard(workers, fake_sync_redis):
    a, _ = workers
    fake_sync_redis.fail = True
    assert a.allow_attempt("alice") is True
    assert a.consume("alice", 100) is True
    # Still single-use inside this process: the floor the deployment had before.
    assert a.consume("alice", 100) is False
    for _ in range(5):
        a.record_failure("bob")
    assert a.allow_attempt("bob") is False


def test_the_outage_warning_is_rate_limited(workers, fake_sync_redis, monkeypatch):
    from baselith.core.security import replay_ledger

    messages: list[str] = []

    class _Log:
        def warning(self, message, *args, **kwargs):
            messages.append(message % args)

    monkeypatch.setattr(replay_ledger, "logger", _Log())
    a, _ = workers
    fake_sync_redis.fail = True
    for i in range(10):
        a.consume(f"u{i}", 1)
    assert len(messages) == 1
    assert "ConnectionError" in messages[0]


def test_the_guard_recovers_when_redis_comes_back(workers, fake_sync_redis):
    a, b = workers
    fake_sync_redis.fail = True
    a.consume("alice", 100)
    fake_sync_redis.fail = False
    assert b.consume("alice", 100) is True  # Redis never saw the first use


def test_it_plugs_into_the_provider(fake_sync_redis):
    secret = generate_secret()
    code = generate_totp(secret)
    first = TOTPProvider(guard=RedisTOTPGuard(fake_sync_redis, retention_seconds=120))
    second = TOTPProvider(guard=RedisTOTPGuard(fake_sync_redis, retention_seconds=120))
    assert first.verify_code(secret, code, identity="alice") is True
    assert second.verify_code(secret, code, identity="alice") is False


@pytest.mark.parametrize(
    "name", ["max_failures", "lockout_seconds", "retention_seconds"]
)
def test_invalid_parameters_are_rejected(fake_sync_redis, name):
    with pytest.raises(ValueError):
        RedisTOTPGuard(fake_sync_redis, **{name: 0})


# --------------------------------------------------------------------------- #
# Selection
# --------------------------------------------------------------------------- #


def test_without_redis_the_default_is_the_in_memory_guard(monkeypatch):
    monkeypatch.setattr(mfa_guard, "shared_redis_client", lambda: None)
    assert isinstance(build_default_totp_guard(), InMemoryTOTPGuard)


def test_with_redis_the_default_is_the_shared_guard(monkeypatch, fake_sync_redis):
    monkeypatch.setattr(mfa_guard, "shared_redis_client", lambda: fake_sync_redis)
    guard = build_default_totp_guard()
    assert isinstance(guard, RedisTOTPGuard)
    assert isinstance(guard._fallback, InMemoryTOTPGuard)


def test_the_provider_picks_the_default_for_its_own_window(
    monkeypatch, fake_sync_redis
):
    monkeypatch.setattr(mfa_guard, "shared_redis_client", lambda: fake_sync_redis)
    provider = TOTPProvider(period=60, valid_window=2)
    assert isinstance(provider.guard, RedisTOTPGuard)
    assert provider.guard._retention == retention_seconds_for(60, 2) == 330


def test_retention_covers_the_whole_acceptance_window():
    # step - window ... step + window, plus the lead of the last accepted step.
    assert retention_seconds_for(30, 1) == 3 * 30 + 30


# --------------------------------------------------------------------------- #
# In-memory eviction under a flood
# --------------------------------------------------------------------------- #


def test_a_flood_cannot_make_the_guard_forget_a_used_code():
    guard = InMemoryTOTPGuard(max_identities=3, clock=Clock())
    assert guard.consume("victim", 100) is True
    for i in range(50):
        guard.consume(f"flood-{i}", 1)
    # The old LRU had evicted "victim" long ago and accepted this.
    assert guard.consume("victim", 100) is False
    assert guard.consume("victim", 99) is False
    assert guard.consume("victim", 101) is True


def test_a_full_table_refuses_new_identities_rather_than_forget():
    guard = InMemoryTOTPGuard(max_identities=2, clock=Clock())
    assert guard.consume("a", 1) is True
    assert guard.consume("b", 1) is True
    assert guard.consume("c", 1) is False
    assert len(guard._last_counter) == 2


def test_tracked_identities_keep_working_when_the_table_is_full():
    guard = InMemoryTOTPGuard(max_identities=2, clock=Clock())
    guard.consume("a", 1)
    guard.consume("b", 1)
    assert guard.consume("a", 2) is True
    assert guard.consume("b", 2) is True


def test_expired_entries_make_room():
    clock = Clock()
    guard = InMemoryTOTPGuard(max_identities=2, retention_seconds=120, clock=clock)
    guard.consume("a", 1)
    guard.consume("b", 1)
    assert guard.consume("c", 1) is False
    clock.now += 121
    assert guard.consume("c", 1) is True
    assert "a" not in guard._last_counter


def test_an_entry_past_its_retention_no_longer_blocks_the_counter():
    clock = Clock()
    guard = InMemoryTOTPGuard(retention_seconds=120, clock=clock)
    assert guard.consume("a", 5) is True
    clock.now += 119
    assert guard.consume("a", 5) is False
    clock.now += 2  # outside the acceptance window: the code cannot verify anyway
    assert guard.consume("a", 5) is True


def test_a_flood_of_failures_cannot_reset_a_victims_lockout():
    guard = InMemoryTOTPGuard(max_failures=3, max_identities=3, clock=Clock())
    for _ in range(2):
        guard.record_failure("victim")
    for i in range(50):
        guard.record_failure(f"flood-{i}")
    guard.record_failure("victim")
    assert guard.allow_attempt("victim") is False


def test_identities_that_do_not_fit_share_one_overflow_allowance():
    """A flood of throwaway identities cannot buy unthrottled guessing."""
    guard = InMemoryTOTPGuard(max_failures=3, max_identities=2, clock=Clock())
    guard.record_failure("a")
    guard.record_failure("b")
    assert guard.allow_attempt("newcomer") is True
    for guess in range(3):
        guard.record_failure(f"newcomer-{guess}")
    assert guard.allow_attempt("another-newcomer") is False
    # Tracked identities are unaffected by the overflow.
    assert guard.allow_attempt("a") is True


def test_the_overflow_allowance_resets_with_the_window():
    clock = Clock()
    guard = InMemoryTOTPGuard(
        max_failures=2, max_identities=1, lockout_seconds=60, clock=clock
    )
    guard.record_failure("a")
    for guess in range(2):
        guard.record_failure(f"n-{guess}")
    assert guard.allow_attempt("x") is False
    clock.now += 61
    assert guard.allow_attempt("x") is True


def test_failure_entries_expire_and_free_their_slot():
    clock = Clock()
    guard = InMemoryTOTPGuard(
        max_failures=2, max_identities=1, lockout_seconds=60, clock=clock
    )
    guard.record_failure("a")
    clock.now += 61
    guard.record_failure("b")
    assert "b" in guard._failures
    assert "a" not in guard._failures


def test_saturation_is_logged_once_per_interval(monkeypatch):
    messages: list[str] = []

    class _Log:
        def warning(self, message, **kwargs):
            messages.append(message)

    monkeypatch.setattr(mfa_guard, "logger", _Log())
    guard = InMemoryTOTPGuard(max_identities=1, clock=Clock())
    guard.consume("a", 1)
    for i in range(20):
        guard.consume(f"flood-{i}", 1)
    assert messages == ["totp_guard_saturated"]


def test_retention_must_be_positive():
    with pytest.raises(ValueError):
        InMemoryTOTPGuard(retention_seconds=0)


# -- the async twin keeps the guard's blocking Redis calls off the loop ------- #


class TestAsyncVerify:
    SECRET = "JBSWY3DPEHPK3PXP"

    @staticmethod
    def _provider(client):
        return TOTPProvider(guard=RedisTOTPGuard(client))

    async def test_a_fresh_code_verifies_once(self, fake_sync_redis):
        provider = self._provider(fake_sync_redis)
        code = generate_totp(self.SECRET)
        assert await provider.averify_code(self.SECRET, code, identity="u") is True
        assert await provider.averify_code(self.SECRET, code, identity="u") is False

    async def test_a_wrong_code_counts_toward_the_lockout(self, fake_sync_redis):
        provider = self._provider(fake_sync_redis)
        for _ in range(5):
            assert (
                await provider.averify_code(self.SECRET, "000000", identity="u")
                is False
            )
        # Locked out: even the right code is refused now.
        assert (
            await provider.averify_code(
                self.SECRET, generate_totp(self.SECRET), identity="u"
            )
            is False
        )

    async def test_the_guard_calls_leave_the_loop_free(
        self, slow_sync_redis, loop_stall
    ):
        provider = self._provider(slow_sync_redis)
        ok, stall = await loop_stall(
            provider.averify_code(self.SECRET, generate_totp(self.SECRET), identity="u")
        )
        assert ok is True
        assert stall < 0.05
