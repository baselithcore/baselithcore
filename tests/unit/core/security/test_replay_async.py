"""Replay guards keep their blocking Redis round trip off the event loop.

Every guard here claims a value with a *synchronous* ``SET NX EX``. Called from
an async route that freezes the whole loop for the round trip, so each guard
has an awaitable twin that runs the same claim in a worker thread. The twins
must keep the guard's decisions exactly (single use, fail-closed or degrade) and
must not block.
"""

from __future__ import annotations

import pytest

from baselith.core.ap2.replay_guard import RedisReplayGuard
from baselith.core.ap2.replay_guard import (
    ReplayLedgerUnavailableError as ApReplayUnavailable,
)
from baselith.core.security.replay_ledger import (
    RedisClaimLedger,
    ReplayLedgerUnavailableError,
)

# A claim against the slow client blocks ~80 ms; a loop that is not frozen ticks
# every ~5 ms. Anything near the client latency means the loop was blocked.
STALL_LIMIT_S = 0.05


class TestClaimLedger:
    async def test_aclaim_has_first_use_semantics(self, fake_sync_redis):
        ledger = RedisClaimLedger(fake_sync_redis, "ns")
        assert await ledger.aclaim("sig", 60) is True
        assert await ledger.aclaim("sig", 60) is False
        assert ledger.claim("sig", 60) is False  # one keyspace for both twins

    async def test_aclaim_leaves_the_loop_free(self, slow_sync_redis, loop_stall):
        ledger = RedisClaimLedger(slow_sync_redis, "ns")
        claimed, stall = await loop_stall(ledger.aclaim("sig", 60))
        assert claimed is True
        assert stall < STALL_LIMIT_S

    async def test_the_sync_claim_does_block_the_loop(
        self, slow_sync_redis, loop_stall
    ):
        # Control: the harness really detects a blocked loop.
        ledger = RedisClaimLedger(slow_sync_redis, "ns")

        async def sync_in_loop() -> bool:
            return ledger.claim("sig", 60)

        _, stall = await loop_stall(sync_in_loop())
        assert stall >= STALL_LIMIT_S

    async def test_aclaim_surfaces_an_unreachable_store(self, fake_sync_redis):
        fake_sync_redis.fail = True
        with pytest.raises(ReplayLedgerUnavailableError) as exc:
            await RedisClaimLedger(fake_sync_redis, "ns").aclaim("sig", 60)
        assert str(exc.value) == "ConnectionError"


class TestAp2Guard:
    async def test_aregister_once_is_single_use(self, fake_sync_redis):
        guard = RedisReplayGuard(fake_sync_redis)
        assert await guard.aregister_once("intent_1") is True
        assert await guard.aregister_once("intent_1") is False
        assert guard.register_once("intent_1") is False

    async def test_aregister_once_leaves_the_loop_free(
        self, slow_sync_redis, loop_stall
    ):
        guard = RedisReplayGuard(slow_sync_redis)
        ok, stall = await loop_stall(guard.aregister_once("intent_1"))
        assert ok is True
        assert stall < STALL_LIMIT_S

    async def test_aregister_once_still_fails_closed(self, fake_sync_redis):
        fake_sync_redis.fail = True
        with pytest.raises(ApReplayUnavailable):
            await RedisReplayGuard(fake_sync_redis).aregister_once("intent_1")
