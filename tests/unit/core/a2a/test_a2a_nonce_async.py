"""``averify_signature`` claims the nonce without freezing the event loop."""

from __future__ import annotations

import pytest
from pydantic import SecretStr

from baselith.core.a2a import security
from baselith.core.a2a.security import (
    NONCE_HEADER,
    SIGNATURE_HEADER,
    TIMESTAMP_HEADER,
    averify_signature,
    build_signature_headers,
    verify_signature,
)

SECRET = SecretStr("mesh-shared-secret-with-enough-entropy")
BODY = b'{"jsonrpc": "2.0", "method": "message/send", "id": "1"}'
STALL_LIMIT_S = 0.05


@pytest.fixture
def redis_ledger(monkeypatch):
    def install(client):
        ledger = security._RedisNonceLedger(client, security._NonceLedger())
        monkeypatch.setattr(security, "_nonce_ledger", ledger)
        return ledger

    return install


def _call(headers, **extra):
    return (
        BODY,
        headers[TIMESTAMP_HEADER],
        headers[SIGNATURE_HEADER],
        SECRET,
    ), {"nonce_header": headers[NONCE_HEADER], **extra}


async def test_a_signed_request_verifies_once(fake_sync_redis, redis_ledger):
    redis_ledger(fake_sync_redis)
    args, kwargs = _call(build_signature_headers(BODY, SECRET))
    assert await averify_signature(*args, **kwargs) is True
    assert await averify_signature(*args, **kwargs) is False  # replay


async def test_the_twins_share_one_ledger(fake_sync_redis, redis_ledger):
    redis_ledger(fake_sync_redis)
    args, kwargs = _call(build_signature_headers(BODY, SECRET))
    assert verify_signature(*args, **kwargs) is True
    assert await averify_signature(*args, **kwargs) is False


async def test_a_bad_mac_never_touches_the_ledger(fake_sync_redis, redis_ledger):
    redis_ledger(fake_sync_redis)
    headers = build_signature_headers(BODY, SECRET)
    args, kwargs = _call(headers)
    forged = (args[0], args[1], "sha256=" + "0" * 64, args[3])
    assert await averify_signature(*forged, **kwargs) is False
    assert fake_sync_redis.commands == []


async def test_the_nonce_claim_leaves_the_loop_free(
    slow_sync_redis, redis_ledger, loop_stall
):
    redis_ledger(slow_sync_redis)
    args, kwargs = _call(build_signature_headers(BODY, SECRET))
    ok, stall = await loop_stall(averify_signature(*args, **kwargs))
    assert ok is True
    assert stall < STALL_LIMIT_S


async def test_a_redis_outage_degrades_to_the_process_ledger(
    fake_sync_redis, redis_ledger
):
    redis_ledger(fake_sync_redis)
    fake_sync_redis.fail = True
    args, kwargs = _call(build_signature_headers(BODY, SECRET))
    assert await averify_signature(*args, **kwargs) is True
    # The per-process ledger still refuses the second use.
    assert await averify_signature(*args, **kwargs) is False


async def test_nonceless_requests_are_still_refused(redis_ledger, fake_sync_redis):
    redis_ledger(fake_sync_redis)
    headers = build_signature_headers(BODY, SECRET)
    assert (
        await averify_signature(
            BODY, headers[TIMESTAMP_HEADER], headers[SIGNATURE_HEADER], SECRET
        )
        is False
    )
