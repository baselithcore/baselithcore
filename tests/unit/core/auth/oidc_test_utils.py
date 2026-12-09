"""Shared helpers for the OIDC hardening tests."""

import time
from unittest.mock import MagicMock

import jwt as pyjwt

from baselith.core.auth._oidc_revocation import _MemoryStore
from baselith.core.config.security import SecurityConfig

ISSUER = "https://idp.example.com"
AUDIENCE = "baselith-api"
PREFIX = "test"


def make_config(**overrides) -> SecurityConfig:
    values = {
        "SECRET_KEY": "x" * 40,
        "OIDC_ENABLED": True,
        "OIDC_ISSUER": ISSUER,
        "OIDC_AUDIENCE": AUDIENCE,
        "OIDC_JWKS_URL": f"{ISSUER}/jwks",
    }
    values.update(overrides)
    return SecurityConfig(**values)


def make_token(rsa_key, *, headers=None, drop=(), **overrides) -> str:
    now = int(time.time())
    payload = {
        "sub": "okta|123",
        "iss": ISSUER,
        "aud": AUDIENCE,
        "iat": now,
        "exp": now + 3600,
        "jti": f"jti-{time.monotonic_ns()}",
    }
    payload.update(overrides)
    for name in drop:
        payload.pop(name, None)
    return pyjwt.encode(payload, rsa_key, algorithm="RS256", headers=headers)


class Recorder:
    """Captures structured log calls at every level."""

    def __init__(self) -> None:
        self.records: list[tuple[str, str, dict]] = []

    def _log(self, level):
        def write(message, *args, **kwargs):
            self.records.append((level, message % args if args else message, kwargs))

        return write

    def __getattr__(self, name):
        return self._log(name)

    def text(self) -> str:
        return " ".join(f"{m} {k}" for _, m, k in self.records)


def jwks_response(rsa_key, kid="k1"):
    jwk = pyjwt.algorithms.RSAAlgorithm.to_jwk(rsa_key.public_key(), as_dict=True)
    jwk.update({"kid": kid, "use": "sig", "alg": "RS256"})
    response = MagicMock()
    response.json.return_value = {"keys": [jwk]}
    response.raise_for_status.return_value = None
    return response


def forged(kid):
    return pyjwt.encode({"sub": "x"}, "k" * 32, algorithm="HS256", headers={"kid": kid})


class EpochStore:
    """Adds ``incr`` to the in-memory store, for ``bump_user_epoch``."""

    def __init__(self, store: _MemoryStore) -> None:
        self._store = store

    async def incr(self, key):
        current = int(await self._store.get(key) or 0) + 1
        await self._store.set(key, str(current))
        return current

    async def set(self, key, value, **kwargs):
        return await self._store.set(key, value, **kwargs)

    async def get(self, key):
        return await self._store.get(key)

    async def mget(self, keys):
        return await self._store.mget(keys)


class BrokenStore:
    async def get(self, key):
        raise ConnectionError("redis down")

    async def mget(self, keys):
        raise ConnectionError("redis down")

    async def set(self, key, value, ex=None):
        raise ConnectionError("redis down")


def settle(verifier) -> None:
    """Wait for the background JWKS refresh a call just started, if any."""
    thread = getattr(verifier, "_refresh_thread", None)
    if thread is not None:
        thread.join(5)
        assert not thread.is_alive()
