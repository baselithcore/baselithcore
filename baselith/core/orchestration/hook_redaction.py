"""The masking pass for what tool hooks and approval reviewers are shown.

Stricter than the log pipeline (:mod:`baselith.core.observability.redaction`),
whose behaviour for logs is deliberately left alone: a log line is read by an
operator; a hook view is handed to plugin code on every call of every tenant,
and an approval preview outlives the call. On top of everything
:func:`~baselith.core.observability.redaction.redact_text` masks (e-mail local
parts, credential ``key=value`` pairs in every quoting form, OAuth ``code``,
bearer tokens, JWTs), this pass:

1. normalises the text (NFKC, so fullwidth ``ｐａｓｓｗｏｒｄ`` reads as
   ``password``) and strips zero-width and other format characters, so a
   look-alike cannot slip a credential key past the patterns;
2. masks URL userinfo (``scheme://user:pass@host``) before the e-mail pass,
   which would otherwise read ``user:pass@host`` as an address and keep a
   readable prefix of the password;
3. masks ``Cookie``/``Set-Cookie`` header values and URL query parameters whose
   name is credential-like (``key``, ``sig``, ``X-Amz-Signature``, ``code``…);
4. masks ``key=value``/``key: value`` pairs whose key is credential-like by
   *word* (:func:`key_is_sensitive`), which the log pass's suffix rule misses
   (``pw``, ``pin``, ``otp``, ``sessionid``…);
5. masks e-mail addresses with Unicode local parts and IDN domains;
6. masks prefix-shaped credentials: the ones
   :data:`baselith.core.guardrails.config.COMPILED_PII_PATTERNS` already knows
   (AWS access keys, ``sk-`` keys, GitHub tokens, JWTs, PEM private keys) plus
   Slack tokens, kept local here rather than added as a PII kind, because
   adding a kind there changes what the output guard masks in every answer.

Known residue: homoglyphs that NFKC does not fold (Cyrillic ``а`` in
``pаssword``) and encodings (base64 of a credential) are not recognised.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any, Final

__all__ = [
    "SENSITIVE_KEY_WORDS",
    "key_is_sensitive",
    "key_words",
    "mask_view_text",
    "normalise_text",
    "single_line",
]

_MASK: Final = "[REDACTED]"
#: Stands in for a mask until every pass has run: a private-use character the
#: later passes treat as an ordinary value character, so they never re-mask
#: the text ``[REDACTED]`` into ``[REDACTED]]``.
_HOLD: Final = "\ue000"

#: A key is credential-like when one of its words is in this list. Words, not
#: substrings: ``keyword``, ``monkey``, ``max_tokens`` and ``passenger`` stay
#: readable.
SENSITIVE_KEY_WORDS: Final = frozenset(
    {
        "auth",
        "authorization",
        "authentication",
        "bearer",
        "key",
        "apikey",
        "accesskey",
        "secretkey",
        "privatekey",
        "pass",
        "passwd",
        "password",
        "passphrase",
        "passcode",
        "pwd",
        "pw",
        "pin",
        "otp",
        "totp",
        "sig",
        "signature",
        "session",
        "sessionid",
        "sid",
        "secret",
        "secrets",
        "token",
        "authtoken",
        "accesstoken",
        "refreshtoken",
        "idtoken",
        "cookie",
        "cookies",
        "credential",
        "credentials",
        "jwt",
        "assertion",
        "verifier",
        "csrf",
        "xsrf",
        "clientsecret",
        "dsn",
    }
)

#: Zero-width and other invisible format characters (Unicode category Cf).
_INVISIBLE = re.compile("[\u00ad\u180e\u200b-\u200f\u202a-\u202e\u2060-\u2064\ufeff]")
_WORD_SPLIT = re.compile(r"[^0-9A-Za-z]+")
_CAMEL = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|[0-9]+")

_USERINFO = re.compile(r"(?i)\b([a-z][a-z0-9+.\-]{0,20}://)[^\s/?#@]{1,256}@")
_COOKIE = re.compile(r"(?i)\b((?:set-)?cookie)(\s*:\s*)[^\r\n]*")
_QUERY = re.compile(r"([?&;])([A-Za-z0-9_.\-]{1,64})=([^&#\s]*)")
# A key starts only where a run of key characters starts (never after a dot
# inside one, so ``a.a.a…`` is scanned once) and is possessive; an auth scheme
# word belongs to the value, or ``Authorization: Basic <creds>`` would mask the
# scheme and leave the credential.
_PAIR = re.compile(
    r"(?<![\w.\-])(?P<k>[A-Za-z][\w.\-]{0,63}+)(?P<q>[\"']?)(?P<sep>\s*[:=]\s*)"
    r"(?P<v>(?:(?:basic|bearer|digest|negotiate|token)\s+)?"
    r"(?:\"(?:[^\"\\\n]|\\.)*\"?|'(?:[^'\\\n]|\\.)*'?|[^\s&,;\"'}\]]+))",
    re.IGNORECASE,
)
# Same run anchoring as the guardrails e-mail pattern (no restart inside a run),
# with Unicode word characters for the local part and IDN domains. Possessive
# runs: neither the local part nor a label can contain the character that must
# follow it, so giving characters back could never help, only cost.
_EMAIL = re.compile(r"(?<![\w.%+\-])([\w.%+\-]++)@([\w\-]++(?:\.[\w\-]++)+)")
_SLACK = re.compile(r"\bxox[abprs]-[A-Za-z0-9\-]{10,}")
_PREFIXED_KINDS: Final = (
    "aws_access_key",
    "api_key_prefixed",
    "github_token",
    "jwt",
    "private_key_block",
)


def single_line(text: str, limit: int) -> str:
    """``text`` as one bounded line a person can be shown safely.

    Every control, format and line/paragraph separator character (newline,
    CR, NEL, U+2028/2029, ANSI escapes, bidi overrides) becomes a space, runs
    of whitespace collapse, and the result is cut at ``limit``: hook-authored
    text cannot fake a second line of a preview or recolour a terminal.

    Args:
        text: The text.
        limit: Longest result.

    Returns:
        The line.
    """
    cleaned = "".join(
        " " if unicodedata.category(ch) in ("Cc", "Cf", "Zl", "Zp") else ch
        for ch in text[: limit * 4]
    )
    return " ".join(cleaned.split())[:limit]


def normalise_text(text: str) -> str:
    """NFKC-normalise ``text`` and drop invisible format characters."""
    return _INVISIBLE.sub("", unicodedata.normalize("NFKC", text))


def key_words(key: str) -> list[str]:
    """The lowercase words of a key, split on punctuation and camelCase."""
    words: list[str] = []
    for part in _WORD_SPLIT.split(normalise_text(key)):
        words.extend(w.lower() for w in _CAMEL.findall(part))
    return words


def key_is_sensitive(key: Any) -> bool:
    """Whether a mapping key (or a ``key=value`` key) names a credential.

    Args:
        key: The key; anything but a string is never sensitive.

    Returns:
        True when one of its words is in :data:`SENSITIVE_KEY_WORDS`.
    """
    if not isinstance(key, str):
        return False
    return any(word in SENSITIVE_KEY_WORDS for word in key_words(key))


def _mask_email(match: re.Match[str]) -> str:
    user, domain = match.group(1), match.group(2)
    kept = user[:3] if len(user) > 3 else user[:1]
    return f"{kept}***@{domain}"


def _mask_query(match: re.Match[str]) -> str:
    name = match.group(2)
    if name.lower() == "code" or key_is_sensitive(name):
        return f"{match.group(1)}{name}={_HOLD}"
    return match.group(0)


def _mask_pair(match: re.Match[str]) -> str:
    if not key_is_sensitive(match.group("k")):
        return match.group(0)
    value = match.group("v")
    quote = value[0] if value[:1] in ('"', "'") else ""
    closing = quote if quote and len(value) > 1 and value.endswith(quote) else ""
    return f"{match.group('k')}{match.group('q')}{match.group('sep')}{quote}{_HOLD}{closing}"


def _prefixed_patterns() -> list[re.Pattern[str]]:
    from baselith.core.guardrails.config import COMPILED_PII_PATTERNS

    return [COMPILED_PII_PATTERNS[kind] for kind in _PREFIXED_KINDS] + [_SLACK]


def mask_view_text(text: str) -> str:
    """Mask every credential shape this module knows in ``text``.

    Linear in the text (every pattern is anchored to the start of its run);
    callers bound the length first.

    Args:
        text: Free text, a key, or one string leaf of a structure.

    Returns:
        The masked text.
    """
    from baselith.core.observability.redaction import redact_text

    text = normalise_text(text).replace(_HOLD, "")
    text = _USERINFO.sub(lambda m: f"{m.group(1)}{_HOLD}@", text)
    text = _COOKIE.sub(lambda m: f"{m.group(1)}{m.group(2)}{_HOLD}", text)
    text = _QUERY.sub(_mask_query, text)
    text = _PAIR.sub(_mask_pair, text)
    text = _EMAIL.sub(_mask_email, text)
    # The log pipeline's pass masks a held value again, as ``[REDACTED]``; a
    # value it leaves held is restored to the same mask below.
    text = redact_text(text)
    for pattern in _prefixed_patterns():
        text = pattern.sub(_HOLD, text)
    return text.replace(_HOLD, _MASK)
