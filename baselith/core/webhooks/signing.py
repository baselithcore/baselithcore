"""
HMAC-SHA256 signing for webhook payloads.

Two header schemes share this module, so the signing primitives load once.

**Legacy** (Stripe-style) ``X-Baselith-Signature``: the header binds a timestamp
to the exact request body so receivers can (a) verify authenticity with the
shared secret and (b) reject replays outside a freshness window. Format::

    X-Baselith-Signature: t=<unix_ts>,v1=<hex_hmac_sha256>

where the signed message is ``f"{t}.{body}"``. Receivers recompute the HMAC and
compare in constant time.

**Standard Webhooks (v1.0.0)**, opt-in through ``WEBHOOK_STANDARD_HEADERS``: next
to the legacy header a delivery can carry the three headers every Standard
Webhooks library verifies, so a receiver needs no hand-written check::

    webhook-id:        evt_9f2c...                       (stable across retries)
    webhook-timestamp: 1614265330                        (unix seconds, per attempt)
    webhook-signature: v1,K5oZfzN95Z9UVu1EsfQmfVNQhnkZ2pj9o9NDN/H/pI4=

The signed content is ``"{webhook-id}.{webhook-timestamp}.{body}"``; the
signature is ``base64(HMAC-SHA256(key, content))`` behind the ``v1,`` version
prefix, and the header is a space-delimited list so a producer can sign with
more than one key.

Key derivation, with no stored state and no migration. A stored secret of the
form ``whsec_`` + standard padded base64 that decodes to 24 to 64 bytes is
*native*: its key is the decoded bytes, exactly what an official library
derives from the same string. Any other stored string (every secret issued
before the standard headers existed, every free-form secret a caller registers)
keys the signature with its UTF-8 bytes, the same key as the legacy header. For
those, a receiver using an official library passes
:func:`standard_webhooks_secret`.

The secret reaches these functions as a plain string because the dispatcher
reads it from its ``SecretStr`` at the point of use; nothing here stores or
logs it.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import time
from collections.abc import Mapping, Sequence

#: Header carrying the event id; the same value on every attempt of an event.
HEADER_ID = "webhook-id"
#: Header carrying the attempt's integer unix timestamp.
HEADER_TIMESTAMP = "webhook-timestamp"
#: Header carrying the space-delimited ``version,base64`` signature list.
HEADER_SIGNATURE = "webhook-signature"

#: Prefix that marks a secret as a base64 signing key.
KEY_PREFIX = "whsec_"

_VERSION = "v1"
# The spec asks for random keys of 24 to 64 bytes.
_MIN_KEY_BYTES = 24
_MAX_KEY_BYTES = 64
# Bytes of entropy in a newly issued secret.
_NEW_SECRET_BYTES = 32
# A unix timestamp has 10 digits today; this bounds what int() is asked to parse.
_MAX_TIMESTAMP_DIGITS = 20


def generate_signing_secret() -> str:
    """Return a fresh native signing secret: ``whsec_`` + base64 of 32 random bytes.

    The legacy header uses the whole string as its key, so the same secret
    verifies both headers; an official library accepts it as is.
    """
    raw = secrets.token_bytes(_NEW_SECRET_BYTES)
    return KEY_PREFIX + base64.b64encode(raw).decode("ascii")


def _native_key(secret: str) -> bytes | None:
    """The decoded key when ``secret`` is native, ``None`` otherwise."""
    if not secret.startswith(KEY_PREFIX):
        return None
    try:
        # validate=True: standard alphabet only, correct padding, nothing
        # after it. A urlsafe token ('-', '_', no padding) never passes.
        key = base64.b64decode(secret[len(KEY_PREFIX) :], validate=True)
    except ValueError:  # binascii.Error, and a non-ASCII str
        return None
    if _MIN_KEY_BYTES <= len(key) <= _MAX_KEY_BYTES:
        return key
    return None


def signing_key(secret: str) -> bytes:
    """The HMAC key for ``webhook-signature`` derived from a stored secret.

    Native secrets key with their decoded bytes; any other string keys with its
    UTF-8 bytes (the key of ``X-Baselith-Signature``).
    """
    return _native_key(secret) or secret.encode("utf-8")


def standard_webhooks_secret(secret: str) -> str:
    """The string a receiver hands to an official Standard Webhooks library.

    A native secret is returned unchanged. Any other stored secret becomes
    ``whsec_`` + base64 of its UTF-8 bytes, which an official library decodes
    to the very key :func:`signing_key` derives, so an existing endpoint adopts
    the standard headers without rotating its secret.
    """
    if _native_key(secret) is not None:
        return secret
    return KEY_PREFIX + base64.b64encode(secret.encode("utf-8")).decode("ascii")


def _sign(key: bytes, msg_id: str, timestamp: int, body: bytes) -> str:
    signed = f"{msg_id}.{timestamp}.".encode() + body
    digest = hmac.new(key, signed, hashlib.sha256).digest()
    return f"{_VERSION},{base64.b64encode(digest).decode('ascii')}"


def build_standard_headers(
    secret: str,
    msg_id: str,
    body: bytes,
    *,
    timestamp: int | None = None,
) -> dict[str, str]:
    """Build the three Standard Webhooks headers for ``body``.

    Args:
        secret: The endpoint's stored signing secret.
        msg_id: The event id; keep it identical across retries of one event.
        body: The exact bytes sent as the request body.
        timestamp: Unix seconds of this attempt (defaults to now).
    """
    ts = timestamp if timestamp is not None else int(time.time())
    return {
        HEADER_ID: msg_id,
        HEADER_TIMESTAMP: str(ts),
        HEADER_SIGNATURE: _signature_list([signing_key(secret)], msg_id, ts, body),
    }


def _signature_list(
    keys: Sequence[bytes], msg_id: str, timestamp: int, body: bytes
) -> str:
    """One ``v1,...`` entry per key, space-delimited (the rotation shape)."""
    return " ".join(_sign(key, msg_id, timestamp, body) for key in keys)


def verify_standard_webhook(
    secret: str,
    headers: Mapping[str, str],
    body: bytes,
    *,
    tolerance_seconds: int | None = None,
    now: int | None = None,
) -> bool:
    """Verify a delivery's ``webhook-*`` headers against the body and secret.

    Header names are matched case-insensitively. When the signature header
    lists several signatures, one valid ``v1`` entry is enough. Receivers that
    also de-duplicate on ``webhook-id`` get at-most-once processing; this
    function only proves authenticity and freshness.

    Args:
        secret: The endpoint's secret as issued (a library user passes
            :func:`standard_webhooks_secret` of it to an official library).
        headers: The received request headers.
        body: The raw request body bytes, exactly as received.
        tolerance_seconds: Max allowed distance of the timestamp from now. ``0``
            disables the check; ``None`` uses
            ``WEBHOOK_SIGNATURE_TOLERANCE_SECONDS`` (300 unless configured).
        now: Override the current unix time (testing).

    Returns:
        ``True`` only if a signature matches and the timestamp is fresh.
        Anything malformed or missing is ``False``, never an exception.
    """
    lowered = {k.lower(): v for k, v in headers.items()}
    msg_id = lowered.get(HEADER_ID)
    raw_ts = lowered.get(HEADER_TIMESTAMP)
    sig_header = lowered.get(HEADER_SIGNATURE)
    if not msg_id or not raw_ts or not sig_header:
        return False
    if not (raw_ts.isascii() and raw_ts.isdigit()):
        return False
    if len(raw_ts) > _MAX_TIMESTAMP_DIGITS:
        return False
    timestamp = int(raw_ts)
    if tolerance_seconds is None:
        from baselith.core.config.webhooks import get_webhook_config

        tolerance_seconds = get_webhook_config().signature_tolerance_seconds
    if tolerance_seconds > 0:
        current = now if now is not None else int(time.time())
        if abs(current - timestamp) > tolerance_seconds:
            return False
    expected = _sign(signing_key(secret), msg_id, timestamp, body).encode("ascii")
    matched = False
    for entry in sig_header.split():
        # Bytes, because ``compare_digest`` raises TypeError on a non-ASCII
        # str: a crafted header must be a clean reject, not a 500.
        if hmac.compare_digest(expected, entry.encode("utf-8")):
            matched = True
    return matched


SIGNATURE_HEADER = "X-Baselith-Signature"

#: Header names (lowercase) the dispatcher owns on every delivery. An endpoint's
#: static ``headers`` may not use them: the signature is the receiver's only
#: proof of origin, the content type/framing describe the signed body, and
#: ``Host`` is the SSRF pin. Rejected at registration and, as a second line,
#: overridden at send time so a stored record can never win either. The three
#: ``webhook-*`` names of the Standard Webhooks headers are reserved whether or
#: not ``WEBHOOK_STANDARD_HEADERS`` is on, so flipping the setting never changes
#: which stored endpoints are legal.
RESERVED_DELIVERY_HEADERS: frozenset[str] = frozenset(
    {
        SIGNATURE_HEADER.lower(),
        HEADER_ID,
        HEADER_TIMESTAMP,
        HEADER_SIGNATURE,
        "host",
        "content-type",
        "content-length",
        "transfer-encoding",
        "connection",
        "user-agent",
    }
)


def reserved_header_names(headers: Mapping[str, str]) -> list[str]:
    """Return the keys of ``headers`` that collide with a reserved name.

    Case-insensitive, sorted for stable error messages; empty when clean.
    """
    return sorted(k for k in headers if k.lower() in RESERVED_DELIVERY_HEADERS)


_SCHEME_VERSION = "v1"


def _compute(secret: str, timestamp: int, body: bytes) -> str:
    signed = f"{timestamp}.".encode() + body
    return hmac.new(secret.encode("utf-8"), signed, hashlib.sha256).hexdigest()


def build_signature_header(
    secret: str, body: bytes, *, timestamp: int | None = None
) -> str:
    """Build the ``t=...,v1=...`` signature header value for ``body``."""
    ts = timestamp if timestamp is not None else int(time.time())
    sig = _compute(secret, ts, body)
    return f"t={ts},{_SCHEME_VERSION}={sig}"


def _parse_header(header: str) -> tuple[int | None, str | None]:
    """Parse a signature header into ``(timestamp, v1_signature)``."""
    ts: int | None = None
    sig: str | None = None
    for part in header.split(","):
        key, _, value = part.strip().partition("=")
        if key == "t":
            try:
                ts = int(value)
            except ValueError:
                ts = None
        elif key == _SCHEME_VERSION:
            sig = value
    return ts, sig


def parse_signature_header(header: str) -> tuple[int | None, str | None]:
    """Parse a signature header into ``(timestamp, v1_signature)``.

    Public so a caller that remembers used signatures can key on the parsed
    value: the header grammar is lenient, so the raw string is not an identity.
    """
    return _parse_header(header)


def verify_signature(
    secret: str,
    body: bytes,
    header: str,
    *,
    tolerance_seconds: int | None = None,
    now: int | None = None,
) -> bool:
    """Verify a webhook signature header against the body and secret.

    Args:
        secret: The endpoint's shared signing secret.
        body: The raw request body bytes (exactly as received).
        header: The received signature header value.
        tolerance_seconds: Max allowed age of the timestamp. ``0`` disables the
            freshness check; ``None`` (the default) uses
            ``WEBHOOK_SIGNATURE_TOLERANCE_SECONDS`` (300 unless configured).
        now: Override the current unix time (testing).

    Returns:
        ``True`` only if the signature matches and the timestamp is fresh.
    """
    ts, sig = _parse_header(header)
    if ts is None or not sig:
        return False
    if tolerance_seconds is None:
        from baselith.core.config.webhooks import get_webhook_config

        tolerance_seconds = get_webhook_config().signature_tolerance_seconds
    if tolerance_seconds > 0:
        current = now if now is not None else int(time.time())
        if abs(current - ts) > tolerance_seconds:
            return False
    expected = _compute(secret, ts, body)
    # Constant-time comparison to avoid timing oracles. Bytes, because
    # ``compare_digest`` raises TypeError on a non-ASCII str — a crafted
    # header would otherwise turn a clean reject into a 500.
    return hmac.compare_digest(expected.encode("utf-8"), sig.encode("utf-8"))
