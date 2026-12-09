"""Turning operator-supplied key material into an AES-256 key.

Split from :mod:`baselith.core.security.encryption` so the configuration layer
can classify a ``DATA_ENCRYPTION_KEYS`` entry (is it a real key, or a short
passphrase?) without building an encryptor, and so both use the *same* decoding
rule: a classifier that disagreed with the derivation would warn about the
wrong keys.

The derivation is part of the on-disk format. Every ciphertext ever written
depends on it byte for byte, so it must never change: a 32-byte key supplied as
base64 is used as is, and anything else is stretched with HKDF-SHA256 (no salt,
the fixed ``info`` label below). Strength checks therefore *report* on the
material and never alter how it derives.
"""

from __future__ import annotations

import base64
import binascii

from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

#: AES-256 key size in bytes.
KEY_BYTES = 32
#: HKDF context label — binds derived keys to this application/purpose.
_HKDF_INFO = b"baselithcore.encryption-at-rest.v1"
#: A passphrase shorter than this many characters is reported as weak. The
#: bound is the key size: a 32-character passphrase can at best carry one
#: byte of entropy per byte of key, and a human-chosen one carries far less.
MIN_PASSPHRASE_CHARS = 32


def pad_b64(value: str) -> str:
    """Restore missing ``=`` padding so base64 decoders accept the input."""
    return value + "=" * (-len(value) % 4)


def decode_raw_key(material: str) -> bytes | None:
    """Return the key if ``material`` is a 32-byte key in base64, else ``None``.

    Args:
        material: Operator-supplied secret string.

    Returns:
        The 32 raw key bytes when ``material`` decodes (URL-safe, then standard
        base64) to exactly that length; ``None`` for a passphrase.
    """
    raw = material.strip()
    for decoder in (base64.urlsafe_b64decode, base64.b64decode):
        try:
            candidate = decoder(pad_b64(raw))
        except (ValueError, binascii.Error):
            continue
        if len(candidate) == KEY_BYTES:
            return candidate
    return None


def derive_key(material: str) -> bytes:
    """Derive a 32-byte AES key from operator-supplied secret material.

    Raw 32-byte keys provided as standard or URL-safe base64 are used directly;
    any other string is treated as a passphrase and stretched via HKDF-SHA256.

    Args:
        material: Base64-encoded 32-byte key, or an arbitrary passphrase.

    Returns:
        A 32-byte key suitable for AES-256-GCM.
    """
    raw_key = decode_raw_key(material)
    if raw_key is not None:
        return raw_key
    hkdf = HKDF(algorithm=SHA256(), length=KEY_BYTES, salt=None, info=_HKDF_INFO)
    derived: bytes = hkdf.derive(material.strip().encode("utf-8"))
    return derived


def is_weak_passphrase(material: str) -> bool:
    """Whether ``material`` is a passphrase shorter than :data:`MIN_PASSPHRASE_CHARS`.

    A real 32-byte key never qualifies (its base64 form is 43+ characters and
    :func:`decode_raw_key` recognises it), so this is exactly the "short
    human-typed secret" case. It is advisory: the key still derives and
    decrypts exactly as before.

    Args:
        material: Operator-supplied secret string.

    Returns:
        ``True`` for a short passphrase, ``False`` for a key or a long one.
    """
    if decode_raw_key(material) is not None:
        return False
    return len(material.strip()) < MIN_PASSPHRASE_CHARS


__all__ = [
    "KEY_BYTES",
    "MIN_PASSPHRASE_CHARS",
    "decode_raw_key",
    "derive_key",
    "is_weak_passphrase",
    "pad_b64",
]
