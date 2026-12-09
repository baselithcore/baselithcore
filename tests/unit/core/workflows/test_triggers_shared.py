"""Trigger replay memory shared across workers.

A signed trigger that had been seen was remembered in one process only, so a
captured request replayed once per worker. With Redis as the cache backend the
claim is an atomic ``SET NX EX`` and the first use is fleet-wide.
"""

import threading
import time

import pytest
from pydantic import SecretStr

from baselith.core.security.replay_ledger import RedisClaimLedger
from baselith.core.webhooks.signing import build_signature_header
from baselith.core.workflows import triggers
from baselith.core.workflows.triggers import (
    TriggerAuthError,
    TriggerVerifier,
    derive_workflow_secret,
)

pytestmark = [pytest.mark.unit]

MASTER = "master-secret"
BODY = b'{"ticket": 7}'
TOLERANCE = 300


def _sign(workflow_id="w1", *, ts=None) -> str:
    return build_signature_header(
        derive_workflow_secret(MASTER, workflow_id), BODY, timestamp=ts
    )


def _worker(redis) -> TriggerVerifier:
    return TriggerVerifier(
        SecretStr(MASTER), TOLERANCE, RedisClaimLedger(redis, "workflow-trigger")
    )


def test_a_captured_request_is_refused_on_every_other_worker(fake_sync_redis):
    a, b = _worker(fake_sync_redis), _worker(fake_sync_redis)
    header = _sign()
    a.verify("w1", BODY, header)
    with pytest.raises(TriggerAuthError) as exc:
        b.verify("w1", BODY, header)
    assert exc.value.replay is True


def test_concurrent_deliveries_of_one_request_have_exactly_one_winner(
    fake_sync_redis,
):
    workers = [_worker(fake_sync_redis) for _ in range(4)]
    header = _sign()
    outcomes: list[bool] = []

    def deliver(worker):
        try:
            worker.verify("w1", BODY, header)
            outcomes.append(True)
        except TriggerAuthError as exc:
            assert exc.replay is True
            outcomes.append(False)

    threads = [threading.Thread(target=deliver, args=(w,)) for w in workers * 2]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert outcomes.count(True) == 1


@pytest.mark.parametrize(
    "respell",
    [
        lambda h: h + ",x=1",
        lambda h: h.replace(",", ", "),
        lambda h: ",".join(reversed(h.split(","))),
        lambda h: h.replace("t=", "t=0", 1),
    ],
)
def test_a_respelled_replay_is_refused_across_workers_too(fake_sync_redis, respell):
    a, b = _worker(fake_sync_redis), _worker(fake_sync_redis)
    header = _sign()
    a.verify("w1", BODY, header)
    with pytest.raises(TriggerAuthError):
        b.verify("w1", BODY, respell(header))


def test_the_same_signature_is_a_different_request_per_workflow(fake_sync_redis):
    a, b = _worker(fake_sync_redis), _worker(fake_sync_redis)
    a.verify("w1", BODY, _sign("w1"))
    b.verify("w2", BODY, _sign("w2"))


def test_the_claim_outlives_every_moment_the_signature_still_verifies(
    fake_sync_redis,
):
    """Stamped ``tolerance`` ahead, a signature verifies for ``2 * tolerance``."""
    _worker(fake_sync_redis).verify("w1", BODY, _sign())
    (key,) = fake_sync_redis.keys()
    assert fake_sync_redis.ttl(key) == 2 * TOLERANCE + 1


def test_the_signature_never_appears_in_the_key_space(fake_sync_redis):
    header = _sign()
    _worker(fake_sync_redis).verify("w1", BODY, header)
    signature = header.split("v1=")[1]
    assert not any(signature in key for key in fake_sync_redis.keys())


def test_a_future_dated_signature_cannot_be_replayed_late(monkeypatch):
    """The process-local memory forgot it after ``tolerance`` + 1 seconds."""
    verifier = TriggerVerifier(SecretStr(MASTER), TOLERANCE, None)
    real = time.time()
    monkeypatch.setattr(time, "time", lambda: real)
    header = _sign(ts=int(real) + TOLERANCE - 5)  # accepted: within skew
    verifier.verify("w1", BODY, header)

    # tolerance + 10 seconds on, the signature still verifies (ts is 5 s short
    # of 2 * tolerance away) and must still be refused as a replay.
    monkeypatch.setattr(time, "time", lambda: real + TOLERANCE + 10)
    with pytest.raises(TriggerAuthError) as exc:
        verifier.verify("w1", BODY, header)
    assert exc.value.replay is True


def test_a_redis_outage_degrades_to_the_per_process_memory(fake_sync_redis):
    verifier = _worker(fake_sync_redis)
    fake_sync_redis.fail = True
    header = _sign()
    verifier.verify("w1", BODY, header)  # served, not a 500
    with pytest.raises(TriggerAuthError) as exc:
        verifier.verify("w1", BODY, header)
    assert exc.value.replay is True


def test_a_request_seen_while_redis_was_up_is_still_refused_locally_after(
    fake_sync_redis,
):
    verifier = _worker(fake_sync_redis)
    header = _sign()
    verifier.verify("w1", BODY, header)
    fake_sync_redis.fail = True
    with pytest.raises(TriggerAuthError):
        verifier.verify("w1", BODY, header)


def test_without_a_shared_store_the_memory_is_process_local(monkeypatch):
    monkeypatch.setattr(triggers, "shared_redis_client", lambda: None)
    verifier = TriggerVerifier(SecretStr(MASTER), TOLERANCE)
    header = _sign()
    verifier.verify("w1", BODY, header)
    with pytest.raises(TriggerAuthError):
        verifier.verify("w1", BODY, header)
    assert verifier._shared_ledger() is None


def test_with_redis_as_the_cache_backend_the_default_is_shared(
    monkeypatch, fake_sync_redis
):
    monkeypatch.setattr(triggers, "shared_redis_client", lambda: fake_sync_redis)
    first, second = (TriggerVerifier(SecretStr(MASTER), TOLERANCE) for _ in range(2))
    header = _sign()
    first.verify("w1", BODY, header)
    with pytest.raises(TriggerAuthError):
        second.verify("w1", BODY, header)


def test_an_explicit_none_keeps_the_memory_local_even_with_redis(
    monkeypatch, fake_sync_redis
):
    monkeypatch.setattr(triggers, "shared_redis_client", lambda: fake_sync_redis)
    first, second = (
        TriggerVerifier(SecretStr(MASTER), TOLERANCE, None) for _ in range(2)
    )
    header = _sign()
    first.verify("w1", BODY, header)
    second.verify("w1", BODY, header)
    assert fake_sync_redis.keys() == []


async def test_the_async_verify_claims_the_same_way(fake_sync_redis):
    a, b = _worker(fake_sync_redis), _worker(fake_sync_redis)
    header = _sign()
    await a.verify_async("w1", BODY, header)
    with pytest.raises(TriggerAuthError) as exc:
        await b.verify_async("w1", BODY, header)
    assert exc.value.replay is True


async def test_the_async_claim_leaves_the_event_loop_thread(fake_sync_redis):
    seen: list[str] = []
    claim = fake_sync_redis.set

    def spy(*args, **kwargs):
        seen.append(threading.current_thread().name)
        return claim(*args, **kwargs)

    fake_sync_redis.set = spy
    await _worker(fake_sync_redis).verify_async("w1", BODY, _sign())
    assert seen and threading.current_thread().name not in seen


async def test_concurrent_async_deliveries_of_one_request_have_one_winner(
    fake_sync_redis,
):
    import asyncio

    verifier = _worker(fake_sync_redis)
    header = _sign()

    async def deliver() -> bool:
        try:
            await verifier.verify_async("w1", BODY, header)
        except TriggerAuthError as exc:
            assert exc.replay is True
            return False
        return True

    outcomes = await asyncio.gather(*(deliver() for _ in range(8)))
    assert outcomes.count(True) == 1


async def test_concurrent_async_deliveries_without_redis_have_one_winner():
    import asyncio

    verifier = TriggerVerifier(SecretStr(MASTER), TOLERANCE, None)
    header = _sign()

    async def deliver() -> bool:
        try:
            await verifier.verify_async("w1", BODY, header)
        except TriggerAuthError:
            return False
        return True

    outcomes = await asyncio.gather(*(deliver() for _ in range(8)))
    assert outcomes.count(True) == 1


async def test_a_redis_outage_degrades_the_async_claim_too(fake_sync_redis):
    verifier = _worker(fake_sync_redis)
    fake_sync_redis.fail = True
    header = _sign()
    await verifier.verify_async("w1", BODY, header)  # served, not a 500
    with pytest.raises(TriggerAuthError) as exc:
        await verifier.verify_async("w1", BODY, header)
    assert exc.value.replay is True


async def test_the_async_verify_refuses_what_the_sync_one_refuses(fake_sync_redis):
    verifier = _worker(fake_sync_redis)
    with pytest.raises(TriggerAuthError):
        await verifier.verify_async("w1", BODY, None)
    with pytest.raises(TriggerAuthError):
        await verifier.verify_async("w1", BODY, _sign("another"))
