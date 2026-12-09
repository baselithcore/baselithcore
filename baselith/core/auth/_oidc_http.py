"""Transport rules for the OIDC relying party's own HTTP calls.

Split out of :mod:`baselith.core.auth.oidc` (file-size cap). Two rules, both
about what an identity provider's *configuration* is allowed to make this
process do:

* **TLS.** The issuer, the JWKS URL and the ``jwks_uri`` the discovery
  document hands back all name where signing keys are fetched from. Over plain
  ``http`` anyone on the path can substitute their own keys and mint any
  identity, so they must be ``https`` - except for a loopback host, which never
  leaves the machine (a Keycloak on the developer's laptop).
* **Size.** Discovery and JWKS documents are small. A provider (or whoever sits
  in front of it) that streams an unbounded body must not be able to fill this
  process's memory through a request an unauthenticated caller can trigger by
  presenting a token with an unknown ``kid``. The cap is on the *decoded* size
  and is enforced while the body is inflated, because httpx inflates each
  network chunk whole before yielding it: a counter on ``iter_bytes()`` would
  see a few KiB of gzip become gigabytes first. This is the synchronous twin of
  :func:`baselith.core.security.bounded_body.aiter_bounded` (same encodings, same
  refusals); the OIDC fetch runs in a worker thread and is synchronous.
"""

from __future__ import annotations

import ipaddress
import zlib
from urllib.parse import urlsplit

import httpx

from baselith.core.security.bounded_body import (
    BOUNDED_ACCEPT_ENCODING,
    BodyTooLargeError,
    body_encoding,
    check_declared_length,
)

#: Largest discovery or JWKS body accepted. A JWKS with dozens of RSA keys is a
#: few tens of kilobytes; a megabyte is already generous.
MAX_OIDC_RESPONSE_BYTES = 1024 * 1024

_LOOPBACK_NAMES = frozenset({"localhost", "localhost.localdomain"})
_IDENTITY = ("", "identity")
_ZLIB_WBITS = {
    "gzip": zlib.MAX_WBITS | 16,
    "x-gzip": zlib.MAX_WBITS | 16,
    # RFC 9110 deflate is zlib-wrapped; 32 + MAX_WBITS also detects gzip.
    "deflate": zlib.MAX_WBITS | 32,
}


def is_loopback_host(host: str | None) -> bool:
    """Whether ``host`` is the local machine (``localhost``, ``127/8``, ``::1``)."""
    if not host:
        return False
    name = host.strip("[]").lower().rstrip(".")
    if name in _LOOPBACK_NAMES or name.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(name).is_loopback
    except ValueError:
        return False


def insecure_url_reason(url: str, setting: str) -> str | None:
    """Why ``url`` may not be used for ``setting``, or ``None`` when it may.

    Args:
        url: The issuer, JWKS URL or discovered ``jwks_uri``.
        setting: Name to put in the message (``OIDC_ISSUER``, ...). The URL
            itself is never echoed: it may carry userinfo or a token.
    """
    try:
        parts = urlsplit(url)
        host = parts.hostname
    except ValueError:
        return f"{setting} is not a valid URL"
    scheme = parts.scheme.lower()
    if scheme == "https" and host:
        return None
    if scheme == "http" and is_loopback_host(host):
        return None
    if scheme == "http":
        return (
            f"{setting} uses plain http: signing keys fetched over it can be "
            "replaced by anyone on the path. Use https (http is accepted only "
            "for a loopback host)."
        )
    return f"{setting} must be an https URL"


def read_bounded_response(
    response: httpx.Response, limit: int = MAX_OIDC_RESPONSE_BYTES
) -> bytes:
    """The decoded body of a streamed ``response``, never past ``limit`` bytes.

    Raises:
        BodyTooLargeError: The decoded body (or an identity ``Content-Length``)
            exceeds ``limit``.
        UnsupportedEncodingError: ``Content-Encoding`` has no bounded decoder
            (``br``, ``zstd``, stacked encodings); refused before reading.
    """
    encoding = body_encoding(response)
    check_declared_length(response, limit)
    if hasattr(response, "_content"):
        # Already read (and decoded) by the caller: nothing left to bound.
        if len(response.content) > limit:
            raise BodyTooLargeError(limit)
        content: bytes = response.content
        return content
    body = bytearray()
    if encoding in _IDENTITY:
        for chunk in response.iter_raw():
            body += chunk
            if len(body) > limit:
                raise BodyTooLargeError(limit)
        return bytes(body)
    decoder = zlib.decompressobj(_ZLIB_WBITS[encoding])
    for raw in response.iter_raw():
        data = raw
        while data and not decoder.eof:
            # Each step may produce at most the bytes still allowed, plus one
            # to tell "exactly at the cap" from "past it".
            try:
                body += decoder.decompress(data, limit - len(body) + 1)
            except zlib.error as exc:
                raise httpx.DecodingError(f"invalid {encoding} body: {exc}") from exc
            if len(body) > limit:
                raise BodyTooLargeError(limit)
            data = decoder.unconsumed_tail
    body += decoder.flush(limit - len(body) + 1)
    if len(body) > limit:
        raise BodyTooLargeError(limit)
    return bytes(body)


__all__ = [
    "BOUNDED_ACCEPT_ENCODING",
    "MAX_OIDC_RESPONSE_BYTES",
    "insecure_url_reason",
    "is_loopback_host",
    "read_bounded_response",
]
