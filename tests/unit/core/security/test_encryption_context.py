"""Context binding, re-wrapping and backward compatibility of ``FieldEncryptor``."""

import pytest
from pydantic import SecretStr

from baselith.core.security.encryption import (
    DecryptionError,
    EncryptionError,
    FieldEncryptor,
    field_context,
)

PASSPHRASE = "a-sufficiently-long-passphrase-for-testing"
RAW_KEY = "AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8="

#: Tokens written by the encryptor as it was before context binding existed
#: (generated from ``git show HEAD:baselith/core/security/encryption.py``). They
#: are the contract: ciphertext already in a database must keep decrypting.
LEGACY_LONG_PASSPHRASE = (
    "enc:v1:v1:22Y21yDcRXxbpeGaTtOoj-xJVOXX2piDNWFI-ywIngwe-gAhHkdpoZSk2hxsGdtP8JI="
)
LEGACY_SHORT_PASSPHRASE = (
    "enc:v1:weak:dJHSEGsaJypX8WjBu9vw7XJjTKlUORA7-KuJ6O0qZ3HsEtSEZDOxFoSzKJ5sJqST-b0="
)
LEGACY_RAW_KEY = (
    "enc:v1:k1:YTUfZjWKF_4Ua8Vic2ZchYNZs2_Z4vYxk_Egt4T2IgXYzI57f_3kPTeu3I-_aS7Z"
)
LEGACY_BOUND_BYTES = (
    "enc:v1:v1:9Ty8Y4rbNGxM3vDZJDQqSHWBpKnrTYLKyV1erbu_r9MEXW1qI53l6-Sfv5AEPA=="
)


def _enc(**keys: str) -> FieldEncryptor:
    return FieldEncryptor.from_keys(
        {kid: SecretStr(v) for kid, v in (keys or {"v1": PASSPHRASE}).items()}
    )


class TestLegacyTokensStillDecrypt:
    def test_long_passphrase(self):
        assert _enc(v1=PASSPHRASE).decrypt(LEGACY_LONG_PASSPHRASE) == (
            "legacy-plaintext-value"
        )

    def test_short_passphrase_still_derives_the_same_key(self):
        assert _enc(weak="hunter2").decrypt(LEGACY_SHORT_PASSPHRASE) == (
            "legacy-short-key-value"
        )

    def test_raw_base64_key(self):
        assert _enc(k1=RAW_KEY).decrypt(LEGACY_RAW_KEY) == "legacy-raw-key-value"

    def test_raw_aad_bytes_token(self):
        enc = _enc(v1=PASSPHRASE)
        assert (
            enc.decrypt_bytes(LEGACY_BOUND_BYTES, aad=b"webhook:ep_1")
            == b"legacy-bound-value"
        )
        with pytest.raises(DecryptionError):
            enc.decrypt_bytes(LEGACY_BOUND_BYTES, aad=b"webhook:ep_2")

    def test_legacy_token_decrypts_when_the_caller_now_passes_a_context(self):
        # The caller started binding; rows written before it must still read.
        enc = _enc(v1=PASSPHRASE)
        assert enc.decrypt(LEGACY_LONG_PASSPHRASE, context="users:ssn:7") == (
            "legacy-plaintext-value"
        )

    def test_legacy_token_is_refused_once_a_context_is_required(self):
        enc = _enc(v1=PASSPHRASE)
        with pytest.raises(DecryptionError, match="not bound"):
            enc.decrypt(
                LEGACY_LONG_PASSPHRASE, context="users:ssn:7", require_context=True
            )

    def test_unbound_encrypt_still_writes_the_v1_format(self):
        assert _enc().encrypt("x").startswith("enc:v1:v1:")


class TestContextBinding:
    def test_roundtrip_with_the_same_context(self):
        enc = _enc()
        token = enc.encrypt("secret", context="tenant-a:users:ssn:7")
        assert enc.decrypt(token, context="tenant-a:users:ssn:7") == "secret"

    def test_bound_token_carries_the_flag(self):
        enc = _enc()
        bound = enc.encrypt("x", context="c")
        assert bound.startswith("enc:v2:v1:")
        assert FieldEncryptor.is_context_bound(bound)
        assert not FieldEncryptor.is_context_bound(enc.encrypt("x"))
        assert FieldEncryptor.is_encrypted(bound)

    def test_token_copied_to_another_row_is_refused(self):
        enc = _enc()
        token = enc.encrypt("row-1-secret", context=field_context("t", "users", 1))
        with pytest.raises(DecryptionError, match="Authentication failed"):
            enc.decrypt(token, context=field_context("t", "users", 2))

    def test_bound_token_without_a_context_is_refused(self):
        enc = _enc()
        token = enc.encrypt("secret", context="c")
        with pytest.raises(DecryptionError, match="bound to a context"):
            enc.decrypt(token)

    def test_bound_token_refuses_raw_aad(self):
        enc = _enc()
        token = enc.encrypt("secret", context="c")
        with pytest.raises(DecryptionError, match="bound to a context"):
            enc.decrypt(token, aad=b"c")

    def test_context_and_aad_are_exclusive(self):
        enc = _enc()
        with pytest.raises(EncryptionError, match="either aad or context"):
            enc.encrypt_bytes(b"x", aad=b"a", context="c")
        with pytest.raises(EncryptionError, match="either aad or context"):
            enc.decrypt(enc.encrypt("x"), aad=b"a", context="c")

    def test_empty_context_is_rejected_not_silently_unbound(self):
        with pytest.raises(EncryptionError, match="must not be empty"):
            _enc().encrypt("x", context="")

    def test_context_cannot_collide_with_a_raw_aad_token(self):
        # A v1 token written with ``aad=b"c"`` relabelled as v2 must not open
        # with ``context="c"``: the context AAD is domain-separated.
        enc = _enc()
        v1 = enc.encrypt_bytes(b"x", aad=b"c")
        relabelled = v1.replace("enc:v1:", "enc:v2:", 1)
        with pytest.raises(DecryptionError):
            enc.decrypt(relabelled, context="c")

    def test_bytes_and_text_contexts_agree(self):
        enc = _enc()
        token = enc.encrypt("x", context="abc")
        assert enc.decrypt(token, context=b"abc") == "x"

    def test_field_context_is_unambiguous(self):
        assert field_context("a:b", "c") != field_context("a", "b:c")
        assert field_context("a", 1) == field_context("a", "1")
        with pytest.raises(EncryptionError):
            field_context()

    def test_needs_rotation_understands_bound_tokens(self):
        old = _enc(v1=PASSPHRASE).encrypt("x", context="c")
        rotated = FieldEncryptor.from_keys(
            {"v1": PASSPHRASE, "v2": "b" * 40}, active_key_id="v2"
        )
        assert rotated.needs_rotation(old)


class TestRewrap:
    def _rotated(self, old_secret: str = "hunter2") -> tuple[FieldEncryptor, str]:
        old = FieldEncryptor.from_keys({"weak": old_secret})
        both = FieldEncryptor.from_keys(
            {"weak": old_secret, "strong": RAW_KEY}, active_key_id="strong"
        )
        return both, old.encrypt("payload")

    def test_moves_a_token_to_the_active_key(self):
        enc, old_token = self._rotated()
        assert enc.needs_rotation(old_token)
        new_token = enc.rewrap(old_token)
        assert not enc.needs_rotation(new_token)
        assert new_token.startswith("enc:v1:strong:")
        assert enc.decrypt(new_token) == "payload"

    def test_old_key_can_be_dropped_afterwards(self):
        enc, old_token = self._rotated()
        new_token = enc.rewrap(old_token)
        strong_only = FieldEncryptor.from_keys({"strong": RAW_KEY})
        assert strong_only.decrypt(new_token) == "payload"
        with pytest.raises(DecryptionError, match="Unknown encryption key id"):
            strong_only.decrypt(old_token)

    def test_legacy_fixture_rewraps_off_the_weak_key(self):
        enc = FieldEncryptor.from_keys(
            {"weak": "hunter2", "strong": RAW_KEY}, active_key_id="strong"
        )
        moved = enc.rewrap(LEGACY_SHORT_PASSPHRASE)
        assert moved.startswith("enc:v1:strong:")
        assert enc.decrypt(moved) == "legacy-short-key-value"

    def test_a_context_is_carried_over(self):
        old = FieldEncryptor.from_keys({"weak": "hunter2"})
        token = old.encrypt("payload", context="row-9")
        enc = FieldEncryptor.from_keys(
            {"weak": "hunter2", "strong": RAW_KEY}, active_key_id="strong"
        )
        moved = enc.rewrap(token, context="row-9")
        assert moved.startswith("enc:v2:strong:")
        assert enc.decrypt(moved, context="row-9") == "payload"

    def test_a_legacy_row_is_bound_on_the_way(self):
        enc = FieldEncryptor.from_keys({"v1": PASSPHRASE})
        bound = enc.rewrap(LEGACY_LONG_PASSPHRASE, context="users:ssn:7")
        assert FieldEncryptor.is_context_bound(bound)
        assert enc.decrypt(bound, context="users:ssn:7", require_context=True) == (
            "legacy-plaintext-value"
        )

    def test_to_context_moves_a_row(self):
        enc = _enc()
        token = enc.encrypt("x", context="old")
        moved = enc.rewrap(token, context="old", to_context="new")
        assert enc.decrypt(moved, context="new") == "x"
        with pytest.raises(DecryptionError):
            enc.decrypt(moved, context="old")

    def test_plaintext_is_encrypted(self):
        enc = _enc()
        assert enc.decrypt(enc.rewrap("legacy plaintext")) == "legacy plaintext"

    def test_a_token_that_does_not_authenticate_is_not_rewrapped(self):
        enc, old_token = self._rotated()
        tampered = old_token[:-2] + ("AA" if old_token[-2:] != "AA" else "BB")
        with pytest.raises(DecryptionError):
            enc.rewrap(tampered)
