"""Checks on the ``DATA_ENCRYPTION_KEYS`` ring, run when the configuration is built.

Two different failures hide in that setting. A mistyped
``DATA_ENCRYPTION_ACTIVE_KEY_ID`` is a hard error, because encrypting with a key
that does not exist cannot work. A *weak* key is not: a short passphrase derives
a perfectly valid AES key, and refusing it would lock an operator out of data
already encrypted under it. So weakness is reported — loudly, and naming the key
id — but never changes how the key derives or decrypts.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping

from pydantic import SecretStr

from baselith.core.config.environment import is_production_env

logger = logging.getLogger(__name__)


def check_encryption_keys(
    keys: Mapping[str, SecretStr], active_key_id: str | None
) -> tuple[str, ...]:
    """Validate the active key id and report weak passphrase keys.

    Args:
        keys: The parsed ``DATA_ENCRYPTION_KEYS`` ring (``key id -> secret``).
        active_key_id: ``DATA_ENCRYPTION_ACTIVE_KEY_ID``, if set.

    Returns:
        The ids of the keys reported as weak, in ring order. Only ids: the
        secret material never reaches a log line or a return value.

    Raises:
        ValueError: If ``active_key_id`` is set but is not in ``keys``.
    """
    if active_key_id and active_key_id not in keys:
        raise ValueError(
            f"DATA_ENCRYPTION_ACTIVE_KEY_ID '{active_key_id}' is not present in "
            "DATA_ENCRYPTION_KEYS."
        )
    if not keys:
        return ()
    # Deferred: importing the security package pulls in its HTTP/SSRF stack,
    # and the default configuration (no keys) must not pay for it.
    from baselith.core.security.key_material import is_weak_passphrase

    weak = tuple(
        key_id
        for key_id, secret in keys.items()
        if is_weak_passphrase(secret.get_secret_value())
    )
    log = logger.error if is_production_env() else logger.warning
    for key_id in weak:
        log(
            "SECURITY: DATA_ENCRYPTION_KEYS entry %r is a passphrase shorter "
            "than 32 characters, which is cheap to guess. It still decrypts "
            "everything encrypted under it. Add a random 32-byte key "
            "(openssl rand -base64 32) under a new id, point "
            "DATA_ENCRYPTION_ACTIVE_KEY_ID at it, re-encrypt stored values with "
            "FieldEncryptor.rewrap, then remove this entry.",
            key_id,
        )
    return weak


__all__ = ["check_encryption_keys"]
