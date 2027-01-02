"""Does the Redis that holds revocation and replay state evict keys under pressure?

Token revocations (the ``jti`` and family blacklists, the per-user epoch), the
API-key revocation tombstones and the replay ledgers (A2A nonces, consumed AP2
intents) are plain keys in the cache Redis. A server that runs with
``maxmemory`` set and any policy other than ``noeviction`` may drop one of them
under memory pressure, and a dropped revocation silently validates the
credential again until it expires — with nothing in the logs.

Reading the policy needs ``CONFIG GET``, which managed Redis offerings often
deny. The probe is therefore best-effort: an unreadable policy is "unknown",
never a failure and never a warning.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from typing import Any

import redis.asyncio as redis

from baselith.core.observability.logging import get_logger

logger = get_logger(__name__)

#: Policies that never drop a key to make room.
_NON_EVICTING = "noeviction"


def _text(value: object) -> str:
    """Decode a ``CONFIG GET`` field whichever way the client returned it."""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def _field(reply: Mapping[Any, Any], name: str) -> str | None:
    """Look ``name`` up in a reply whose keys may be ``str`` or ``bytes``."""
    for key, value in reply.items():
        if _text(key) == name:
            return _text(value)
    return None


async def close_probe(client: redis.Redis) -> None:
    """Close the client of a startup probe, whatever the closing does.

    Redis was asked and has answered, or has not: that is the whole finding. A
    connection that takes too long to close says nothing more, and must neither
    replace the answer nor stop the process from starting.
    """
    try:
        await client.aclose()
    except Exception as exc:
        logger.debug("Redis probe connection not closed: %s", type(exc).__name__)


async def evicting_policy(
    url: str,
    *,
    connect_timeout: float = 2.0,
    socket_timeout: float = 2.0,
    overall_timeout: float = 5.0,
) -> str | None:
    """Return the server's eviction policy when it can drop keys, else ``None``.

    Args:
        url: Redis URL (credentials included, never logged here).
        connect_timeout: TCP connect deadline in seconds.
        socket_timeout: Per-command deadline in seconds.
        overall_timeout: Cap on the whole probe, client retries included.

    Returns:
        The ``maxmemory-policy`` value (for example ``allkeys-lru``) when
        ``maxmemory`` is set and the policy evicts. ``None`` when the server does
        not evict, or when the configuration cannot be read (``CONFIG`` denied,
        server unreachable): an unknown posture is not reported as a bad one.
    """
    client = redis.from_url(
        url,
        socket_connect_timeout=connect_timeout,
        socket_timeout=socket_timeout,
    )
    try:
        async with asyncio.timeout(overall_timeout):
            reply = await client.config_get("maxmemory*")
    except Exception as exc:
        # Denied CONFIG, a timeout, a dropped connection: the posture is
        # unknown, which is not a finding. Leave a trace of why at debug level.
        logger.debug("Redis eviction policy unreadable: %s", type(exc).__name__)
        return None
    finally:
        await close_probe(client)

    if not isinstance(reply, Mapping):
        return None
    limit = _field(reply, "maxmemory")
    policy = _field(reply, "maxmemory-policy")
    if limit is None or policy is None:
        return None
    try:
        capped = int(limit) > 0
    except ValueError:
        return None
    if not capped or policy == _NON_EVICTING:
        return None
    return policy


def eviction_warning(policy: str) -> str:
    """The operator-facing message for an evicting Redis (policy name only)."""
    return (
        f"SECURITY: the cache Redis runs with maxmemory-policy={policy}. Token "
        "revocations, API-key revocation tombstones and replay nonces live in "
        "this Redis, and a key evicted under memory pressure silently makes a "
        "revoked credential valid again. Use maxmemory-policy=noeviction (or no "
        "maxmemory) for the Redis behind CACHE_REDIS_URL, or give security state "
        "a Redis of its own."
    )


__all__ = ["close_probe", "eviction_warning", "evicting_policy"]
