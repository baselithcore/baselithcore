"""Key-material classification and the derivation it must never disturb."""

import base64

from baselith.core.security.key_material import (
    KEY_BYTES,
    decode_raw_key,
    derive_key,
    is_weak_passphrase,
)

RAW = base64.urlsafe_b64encode(bytes(range(32))).decode()


def test_raw_key_is_used_directly_in_either_alphabet():
    assert derive_key(RAW) == bytes(range(32))
    standard = base64.b64encode(bytes([251, 255] * 16)).decode()
    assert derive_key(standard) == bytes([251, 255] * 16)
    assert decode_raw_key(f"  {RAW}\n") == bytes(range(32))


def test_passphrase_derivation_is_frozen():
    # HKDF-SHA256, no salt, fixed info label. Pinned from the pre-hardening
    # implementation: changing any of it orphans every ciphertext written under
    # a passphrase key.
    assert derive_key("hunter2").hex() == (
        "84d2bb2faa90c11a260c6b8d6cca6a2121117d2928b8af0290d4445ae020bb57"
    )
    assert derive_key("a-sufficiently-long-passphrase-for-testing").hex() == (
        "09513142471fb0d17ce57ed3f420660e4dede594ba3242201df915b438e0534c"
    )
    assert derive_key("hunter2") == derive_key("  hunter2\n")
    assert len(derive_key("hunter2")) == KEY_BYTES


def test_weak_passphrase_classification():
    assert is_weak_passphrase("hunter2")
    assert is_weak_passphrase("x" * 31)
    assert not is_weak_passphrase("x" * 32)
    assert not is_weak_passphrase(RAW)
    assert not is_weak_passphrase("a-sufficiently-long-passphrase-for-testing")
