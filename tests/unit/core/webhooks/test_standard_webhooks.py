"""Standard Webhooks signing: key derivation, known answer, verification.

The reference implementation in this file is written from the public spec
(``msg_id.timestamp.payload``, HMAC-SHA256 keyed with the base64-decoded
secret after ``whsec_``, ``v1,`` + base64) and shares no code with
``baselith.core.webhooks.signing``. A signature that only the module itself
can verify would prove nothing, so every positive case below is checked against
it, and every negative case flips one input.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets

import pytest

from baselith.core.webhooks.signing import (
    HEADER_ID,
    HEADER_SIGNATURE,
    HEADER_TIMESTAMP,
    build_standard_headers,
    generate_signing_secret,
    signing_key,
    standard_webhooks_secret,
    verify_signature,
    verify_standard_webhook,
)

# The published known-answer vector of the Standard Webhooks Python library's
# own test suite.
KAT_SECRET = "whsec_MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw"  # gitleaks:allow (fake fixture)
KAT_ID = "msg_p5jXN8AQM9LWM0D4loKWxJek"
KAT_TIMESTAMP = 1614265330
KAT_BODY = b'{"test": 2432232314}'
KAT_SIGNATURE = "v1,g0hM9SsE+OTPJTGt/tmIKtSyZlE3uFJELVlNIOLJ1OE="

NOW = 1_700_000_000


def spec_sign(secret: str, msg_id: str, timestamp: int | str, body: bytes) -> str:
    """The spec's v1 signature, the way an official library computes it."""
    key = base64.b64decode(secret.removeprefix("whsec_") + "==")
    signed = f"{msg_id}.{timestamp}.".encode() + body
    return (
        "v1,"
        + base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode()
    )


def native_secret() -> str:
    return "whsec_" + base64.b64encode(secrets.token_bytes(32)).decode()


def legacy_secret() -> str:
    """What the management API issued before native secrets: urlsafe, unpadded."""
    return f"whsec_{secrets.token_urlsafe(32)}"


def _headers(secret: str, body: bytes = KAT_BODY, ts: int = NOW) -> dict[str, str]:
    return build_standard_headers(secret, KAT_ID, body, timestamp=ts)


class TestKnownAnswer:
    def test_the_published_vector_is_reproduced(self) -> None:
        headers = build_standard_headers(
            KAT_SECRET, KAT_ID, KAT_BODY, timestamp=KAT_TIMESTAMP
        )
        assert headers == {
            HEADER_ID: KAT_ID,
            HEADER_TIMESTAMP: str(KAT_TIMESTAMP),
            HEADER_SIGNATURE: KAT_SIGNATURE,
        }

    def test_the_reference_implementation_agrees_with_the_vector(self) -> None:
        assert spec_sign(KAT_SECRET, KAT_ID, KAT_TIMESTAMP, KAT_BODY) == KAT_SIGNATURE

    def test_the_vector_verifies(self) -> None:
        assert verify_standard_webhook(
            KAT_SECRET,
            {
                "webhook-id": KAT_ID,
                "webhook-timestamp": str(KAT_TIMESTAMP),
                "webhook-signature": KAT_SIGNATURE,
            },
            KAT_BODY,
            tolerance_seconds=0,
        )


class TestAgainstTheReference:
    @pytest.mark.parametrize(
        "body",
        [b"", b"{}", KAT_BODY, bytes(range(256)), "héllo ☃ \U0001f600".encode()],
    )
    def test_a_native_secret_signs_like_the_spec(self, body: bytes) -> None:
        secret = native_secret()
        headers = _headers(secret, body)
        assert headers[HEADER_SIGNATURE] == spec_sign(secret, KAT_ID, NOW, body)
        assert headers[HEADER_TIMESTAMP] == str(NOW)
        assert headers[HEADER_ID] == KAT_ID

    @pytest.mark.parametrize("_", range(8))
    def test_a_legacy_secret_signs_like_the_spec_once_wrapped(self, _: int) -> None:
        secret = legacy_secret()
        wrapped = standard_webhooks_secret(secret)
        headers = _headers(secret)
        assert headers[HEADER_SIGNATURE] == spec_sign(wrapped, KAT_ID, NOW, KAT_BODY)

    def test_a_legacy_secret_uses_the_same_key_as_the_legacy_header(self) -> None:
        secret = legacy_secret()
        assert signing_key(secret) == secret.encode("utf-8")

    def test_the_legacy_secret_cannot_be_used_unwrapped_by_a_spec_library(self) -> None:
        # The reason the wrap exists: a spec library decodes the urlsafe token
        # to a different key (or fails), so it would never verify.
        bad = 0
        for _ in range(20):
            secret = legacy_secret()
            try:
                spec = spec_sign(secret, KAT_ID, NOW, KAT_BODY)
            except ValueError:
                bad += 1
                continue
            bad += spec != _headers(secret)[HEADER_SIGNATURE]
        assert bad == 20

    @pytest.mark.parametrize("secret", ["whsec_test", "plain-secret", "whsec_", ""])
    def test_free_form_secrets_still_sign(self, secret: str) -> None:
        wrapped = standard_webhooks_secret(secret)
        assert _headers(secret)[HEADER_SIGNATURE] == spec_sign(
            wrapped, KAT_ID, NOW, KAT_BODY
        )


class TestKeyDerivation:
    def test_native_means_prefix_padded_base64_of_24_to_64_bytes(self) -> None:
        for size in (24, 32, 64):
            raw = secrets.token_bytes(size)
            secret = "whsec_" + base64.b64encode(raw).decode()
            assert signing_key(secret) == raw
            assert standard_webhooks_secret(secret) == secret

    @pytest.mark.parametrize(
        "secret",
        [
            "whsec_" + base64.b64encode(b"x" * 23).decode(),  # too short
            "whsec_" + base64.b64encode(b"x" * 65).decode(),  # too long
            "whsec_" + base64.b64encode(b"x" * 32).decode().rstrip("="),  # unpadded
            "whsec_" + base64.urlsafe_b64encode(b"\xfb\xff" * 16).decode(),  # urlsafe
            base64.b64encode(b"x" * 32).decode(),  # no prefix
            "whsec_" + base64.b64encode(b"x" * 32).decode() + "\n",  # stray newline
            "whsec_ä" + base64.b64encode(b"x" * 32).decode(),  # non-ASCII
        ],
    )
    def test_everything_else_keys_with_its_utf8_bytes(self, secret: str) -> None:
        assert signing_key(secret) == secret.encode("utf-8")

    def test_the_wrapped_form_decodes_to_the_derived_key(self) -> None:
        for secret in (legacy_secret(), native_secret(), "whsec_test", ""):
            wrapped = standard_webhooks_secret(secret)
            key = base64.b64decode(wrapped.removeprefix("whsec_") + "==")
            assert key == signing_key(secret)

    def test_a_wrapped_long_secret_is_itself_native(self) -> None:
        # 49 bytes of UTF-8 wrap to a 49-byte key: native, so wrapping twice
        # changes nothing and our own verifier accepts either form.
        secret = legacy_secret()
        wrapped = standard_webhooks_secret(secret)
        assert standard_webhooks_secret(wrapped) == wrapped
        assert signing_key(wrapped) == signing_key(secret)


class TestGeneratedSecret:
    def test_it_is_native_and_32_bytes(self) -> None:
        secret = generate_signing_secret()
        assert secret.startswith("whsec_")
        assert len(base64.b64decode(secret.removeprefix("whsec_"), validate=True)) == 32
        assert standard_webhooks_secret(secret) == secret

    def test_two_secrets_differ(self) -> None:
        assert generate_signing_secret() != generate_signing_secret()

    def test_it_signs_like_the_spec_and_still_feeds_the_legacy_header(self) -> None:
        secret = generate_signing_secret()
        assert _headers(secret)[HEADER_SIGNATURE] == spec_sign(
            secret, KAT_ID, NOW, KAT_BODY
        )
        # The legacy scheme keys with the whole string, and still verifies.
        from baselith.core.webhooks.signing import build_signature_header

        legacy = build_signature_header(secret, KAT_BODY, timestamp=NOW)
        assert verify_signature(secret, KAT_BODY, legacy, tolerance_seconds=0)


class TestVerification:
    @pytest.mark.parametrize("make", [native_secret, legacy_secret])
    def test_a_built_header_set_verifies(self, make) -> None:
        secret = make()
        assert verify_standard_webhook(secret, _headers(secret), KAT_BODY, now=NOW)

    def test_a_tampered_body_fails(self) -> None:
        secret = native_secret()
        assert not verify_standard_webhook(
            secret, _headers(secret), KAT_BODY + b" ", now=NOW
        )

    def test_a_tampered_timestamp_fails(self) -> None:
        secret = native_secret()
        headers = _headers(secret)
        headers[HEADER_TIMESTAMP] = str(NOW + 1)
        assert not verify_standard_webhook(secret, headers, KAT_BODY, now=NOW)

    def test_a_tampered_id_fails(self) -> None:
        secret = native_secret()
        headers = _headers(secret)
        headers[HEADER_ID] = "evt_other"
        assert not verify_standard_webhook(secret, headers, KAT_BODY, now=NOW)

    def test_another_secret_fails(self) -> None:
        headers = _headers(native_secret())
        assert not verify_standard_webhook(native_secret(), headers, KAT_BODY, now=NOW)

    def test_a_flipped_signature_character_fails(self) -> None:
        secret = native_secret()
        headers = _headers(secret)
        sig = headers[HEADER_SIGNATURE]
        headers[HEADER_SIGNATURE] = sig[:-2] + ("A" if sig[-2] != "A" else "B") + "="
        assert not verify_standard_webhook(secret, headers, KAT_BODY, now=NOW)

    @pytest.mark.parametrize("missing", [HEADER_ID, HEADER_TIMESTAMP, HEADER_SIGNATURE])
    def test_a_missing_header_fails(self, missing: str) -> None:
        secret = native_secret()
        headers = _headers(secret)
        del headers[missing]
        assert not verify_standard_webhook(secret, headers, KAT_BODY, now=NOW)

    def test_header_names_are_case_insensitive(self) -> None:
        secret = native_secret()
        headers = {k.title(): v for k, v in _headers(secret).items()}
        assert "Webhook-Id" in headers
        assert verify_standard_webhook(secret, headers, KAT_BODY, now=NOW)

    def test_one_valid_entry_among_several_is_enough(self) -> None:
        secret = native_secret()
        headers = _headers(secret)
        headers[HEADER_SIGNATURE] = (
            "v1,AAAA " + headers[HEADER_SIGNATURE] + " v2a,whatever"
        )
        assert verify_standard_webhook(secret, headers, KAT_BODY, now=NOW)

    def test_only_unknown_versions_fail(self) -> None:
        secret = native_secret()
        headers = _headers(secret)
        sig = headers[HEADER_SIGNATURE].removeprefix("v1,")
        headers[HEADER_SIGNATURE] = f"v2,{sig} v1a,{sig}"
        assert not verify_standard_webhook(secret, headers, KAT_BODY, now=NOW)

    def test_a_stale_and_a_future_timestamp_fail_inside_the_window_only(self) -> None:
        secret = native_secret()
        headers = _headers(secret, ts=NOW)
        assert verify_standard_webhook(
            secret, headers, KAT_BODY, tolerance_seconds=300, now=NOW + 300
        )
        assert not verify_standard_webhook(
            secret, headers, KAT_BODY, tolerance_seconds=300, now=NOW + 301
        )
        assert not verify_standard_webhook(
            secret, headers, KAT_BODY, tolerance_seconds=300, now=NOW - 301
        )
        assert verify_standard_webhook(
            secret, headers, KAT_BODY, tolerance_seconds=0, now=NOW + 10**6
        )

    def test_the_default_window_is_the_configured_tolerance(self) -> None:
        secret = native_secret()
        headers = _headers(secret, ts=NOW)
        assert verify_standard_webhook(secret, headers, KAT_BODY, now=NOW + 299)
        assert not verify_standard_webhook(secret, headers, KAT_BODY, now=NOW + 301)

    @pytest.mark.parametrize(
        "ts", ["", "abc", "1.5", "-1", " 12", "1_000", "١٢", "9" * 400]
    )
    def test_a_malformed_timestamp_is_a_reject_not_an_error(self, ts: str) -> None:
        secret = native_secret()
        headers = _headers(secret)
        headers[HEADER_TIMESTAMP] = ts
        assert not verify_standard_webhook(secret, headers, KAT_BODY, now=NOW)

    @pytest.mark.parametrize("sig", ["", " ", "v1,ä☃", "\x00", "v1,", ","])
    def test_a_garbage_signature_is_a_reject_not_an_error(self, sig: str) -> None:
        secret = native_secret()
        headers = _headers(secret)
        headers[HEADER_SIGNATURE] = sig
        assert not verify_standard_webhook(secret, headers, KAT_BODY, now=NOW)

    def test_an_empty_id_fails(self) -> None:
        secret = native_secret()
        headers = build_standard_headers(secret, "", KAT_BODY, timestamp=NOW)
        assert not verify_standard_webhook(secret, headers, KAT_BODY, now=NOW)
