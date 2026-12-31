"""Provider credentials of the vision service: wrapped at rest, bare at the wire.

A ``str`` key on the service leaks through ``repr(vars(service))``, a debugger
frame or a Sentry local. :func:`as_secret` wraps whatever a source produced
(an explicit argument, a key resolver, the config), and :func:`reveal_key`
unwraps it at the one place a request is built.
"""

from __future__ import annotations

from pydantic import SecretStr

__all__ = ["as_secret", "reveal_key"]


def as_secret(value: str | SecretStr | None) -> SecretStr | None:
    """*value* as a ``SecretStr``; ``None`` for a missing or blank key.

    Args:
        value: A plaintext key, an already wrapped one, or ``None``. Anything
            else (a test double answering every attribute) counts as absent.

    Returns:
        The wrapped key, or ``None`` when there is none to hold.
    """
    if isinstance(value, SecretStr):
        return value if value.get_secret_value().strip() else None
    if isinstance(value, str) and value.strip():
        return SecretStr(value)
    return None


def reveal_key(key: str | SecretStr | None) -> str:
    """The plaintext of *key*, for building a request.

    Accepts a plain ``str`` too, so code that assigns the private attribute
    directly keeps working.

    Args:
        key: The stored key.

    Returns:
        The plaintext key; empty when there is none.
    """
    if isinstance(key, SecretStr):
        return key.get_secret_value()
    return key or ""
