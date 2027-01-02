"""The credential that opens ``/metrics`` and nothing else."""

from __future__ import annotations

import base64
import binascii
import secrets
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from baselith.core.config.security import SecurityConfig

__all__ = ["is_scrape_authorization", "is_scrape_credential"]


def is_scrape_credential(config: SecurityConfig, username: str, password: str) -> bool:
    """Whether this is the configured ``METRICS_USERNAME``/``METRICS_PASSWORD`` pair.

    ``False`` when no password is configured, and compared in constant time: both
    halves on every call, so the answer does not say which one was wrong. In bytes,
    because ``compare_digest`` refuses text outside ASCII.
    """
    if config.metrics_password is None:
        return False
    expected = config.metrics_password.get_secret_value()
    if not expected:
        # "" is unset, never a credential: a bare ``METRICS_PASSWORD=`` line must
        # not open the endpoint to an empty password.
        return False
    user_ok = secrets.compare_digest(
        username.encode("utf-8"), config.metrics_username.encode("utf-8")
    )
    password_ok = secrets.compare_digest(
        password.encode("utf-8"), expected.encode("utf-8")
    )
    return user_ok and password_ok


def is_scrape_authorization(config: SecurityConfig, header: str | None) -> bool:
    """:func:`is_scrape_credential` for the value of an ``Authorization`` header."""
    scheme, _, encoded = (header or "").partition(" ")
    if scheme.lower() != "basic":
        return False
    try:
        decoded = base64.b64decode(encoded.strip(), validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError, ValueError):
        return False
    username, colon, password = decoded.partition(":")
    return bool(colon) and is_scrape_credential(config, username, password)
