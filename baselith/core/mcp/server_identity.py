"""Masking an MCP server URL's path down to what is plainly not a secret.

Hosted MCP servers are often addressed by a *capability URL*: the path itself
is the credential (``https://mcp.example.com/api/mcp/s/<SECRET>/mcp``).
:func:`~baselith.core.mcp.tool_review.http_server_identity` drops userinfo,
query and fragment, and masks the path with :func:`mask_secret_path`.

The rule is an allowlist, not a list of secret shapes: shape rules always miss
a token (a 16-character one, 12 hex digits, letters only). A path segment is
kept only when it is plainly not a secret:

* a plain word - a letter, then at most 14 letters, ``_`` or ``-``
  (``mcp``, ``sse``, ``api``, ``servers``, ``my-server``);
* a short version or number - ``v1``, ``2``, ``1.0``, ``v2.10``.

Every other segment - anything holding a digit beside letters, a word longer
than 15 characters, hex, base64, percent-encoding, dots - is written ``<h:`` +
the first 16 hex digits of the segment's SHA-256 + ``>``. The digest is stable
(the same URL always names the same server), tells apart two servers that
differ only by that segment, and reveals nothing a reader could use. Empty
segments (the leading ``/``, a doubled ``//``) stay empty.

The implementation lives in :mod:`baselith.core.observability.url_masking`,
where the log pipeline uses the same rule to mask URLs in log lines; the names
are re-exported here unchanged.
"""

from __future__ import annotations

from baselith.core.observability.url_masking import (
    DIGEST_HEX_CHARS,
    mask_secret_path,
    segment_looks_secret,
)

__all__ = ["DIGEST_HEX_CHARS", "mask_secret_path", "segment_looks_secret"]
