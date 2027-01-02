"""Masking URLs down to what is plainly not a secret, for identities and logs.

A URL can carry a credential in four places: userinfo (``user:pw@``), the
query (``?token=``), the fragment, and the path itself, which is how hosted
services address a *capability URL* (``https://host/api/s/<SECRET>/mcp``).
Recognising secret *shapes* always misses one (a 16-character token, 12 hex
digits, a letters-only key), so the path rule here is an allowlist: a segment
is kept only when it is

* a plain word - a letter, then at most 14 letters, ``_`` or ``-``
  (``mcp``, ``sse``, ``api``, ``my-server``), or
* a short version or number - ``v1``, ``2``, ``1.0``, ``v2.10``;

every other segment becomes ``<h:`` + the first :data:`DIGEST_HEX_CHARS` hex
digits of its SHA-256 + ``>``: stable, distinct per secret, unreadable.
Empty segments (the leading ``/``, a doubled ``//``) stay empty.

:func:`mask_url` applies that to a whole URL for a log line (userinfo removed,
query values that are not plain or whose key names a credential redacted,
fragment dropped) and :func:`mask_urls_in_text` to every URL in a message.
:mod:`baselith.core.mcp.server_identity` re-exports the path helpers for the
MCP server identity.
"""

from __future__ import annotations

import hashlib
import re
from typing import Final
from urllib.parse import urlsplit, urlunsplit

from baselith.core.observability.redaction import (
    _REDACTED,
    _key_is_sensitive,
    redact_url_credentials,
)

__all__ = [
    "DIGEST_HEX_CHARS",
    "mask_secret_path",
    "mask_url",
    "mask_urls_in_text",
    "segment_looks_secret",
]

#: Hex digits of the SHA-256 kept in a masked segment (``<h:`` + 16 + ``>``).
DIGEST_HEX_CHARS: Final = 16

_PLAIN_WORD: Final = re.compile(r"[A-Za-z][A-Za-z_-]{0,14}")
_VERSION: Final = re.compile(r"v?[0-9]{1,3}(?:\.[0-9]{1,2})?")
#: A URL inside free text. It stops at whitespace, quotes and angle brackets
#: (an apostrophe is legal in a URL, so one followed by more of it is not the
#: closing quote: stopping there would leave the rest unmasked), so an already
#: masked ``<h:...>`` segment ends the match: masking twice
#: changes nothing.
_URL_IN_TEXT: Final = re.compile(
    r"\b[A-Za-z][A-Za-z0-9+.\-]{0,31}://(?:[^\s<>\"'`]|'(?=[\w%/~-]))+"
)


def segment_looks_secret(segment: str) -> bool:
    """Whether one URL path segment is *not* plainly safe to show.

    The name is historical: the predicate does not recognise secret shapes,
    it recognises the two safe ones (see the module docstring) and answers
    True for everything else.

    Args:
        segment: The segment exactly as it appears in the path; a
            percent-encoded segment is never plain, so it is never decoded.

    Returns:
        False for an empty segment, a plain word or a short version/number;
        True otherwise.
    """
    if not segment:
        return False
    return (
        _PLAIN_WORD.fullmatch(segment) is None and _VERSION.fullmatch(segment) is None
    )


def _digest(segment: str) -> str:
    digest = hashlib.sha256(segment.encode("utf-8", "surrogatepass")).hexdigest()
    return f"<h:{digest[:DIGEST_HEX_CHARS]}>"


def mask_secret_path(path: str) -> str:
    """``path`` with every segment that is not plainly safe replaced by a digest.

    Args:
        path: A URL path (``/a/b/c``); the separators are kept as they are.

    Returns:
        The path, each masked segment written ``<h:`` + 16 hex digits + ``>``.
    """
    return "/".join(
        _digest(segment) if segment_looks_secret(segment) else segment
        for segment in path.split("/")
    )


def _mask_query(query: str) -> str:
    pairs = []
    for pair in query.split("&"):
        key, sep, value = pair.partition("=")
        if segment_looks_secret(key):
            pairs.append(_REDACTED)
            continue
        if sep and (_key_is_sensitive(key) or segment_looks_secret(value)):
            value = _REDACTED
        pairs.append(f"{key}{sep}{value}")
    return "&".join(pairs)


def mask_url(url: str) -> str:
    """``url`` made safe for a log line.

    Userinfo is removed, the path masked by :func:`mask_secret_path`, every
    query value redacted unless it is plain and its key names no credential
    (a key that is not plain is redacted whole), and the fragment dropped.
    The scheme, host and port are kept.

    Args:
        url: Any URL.

    Returns:
        The masked URL; ``[REDACTED]`` when it cannot be parsed at all.
    """
    try:
        parts = urlsplit(redact_url_credentials(url))
    except ValueError:
        return _REDACTED
    query = _mask_query(parts.query) if parts.query else ""
    return urlunsplit(
        (parts.scheme, parts.netloc, mask_secret_path(parts.path), query, "")
    )


def mask_urls_in_text(text: str) -> str:
    """``text`` with every URL in it passed through :func:`mask_url`.

    Cheap on the common case: a text without ``://`` is returned as is
    without running the expression. Idempotent.
    """
    if "://" not in text:
        return text
    return _URL_IN_TEXT.sub(lambda match: mask_url(match.group(0)), text)
