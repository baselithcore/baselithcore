"""Sensitive-data redaction for log entries.

Extracted from ``baselith.core.observability.logging`` (module size cap); all names
are re-exported there for backward compatibility. The structlog processor
:func:`redact_sensitive` runs on every log entry (structlog pipeline AND the
foreign-log pre-chain), masking secrets by key and by value.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, MutableMapping
from functools import lru_cache
from typing import Any

from baselith.core.config import get_app_config

_REDACTED = "[REDACTED]"

# The one credential vocabulary. Every pass reads it: structured keys (log
# kwargs, nested dicts, the Sentry scrubber), key=value pairs inside log
# messages, and third-party free text (``redact_secrets``). A name added here
# is masked by all three; a name missing here leaks from all three.
_CREDENTIAL_KEYWORDS: tuple[str, ...] = (
    "password",
    "passwd",
    "pwd",
    "secret",
    "secret_key",
    "secret-key",
    "secretkey",
    "token",
    "api_key",
    "api-key",
    "apikey",
    "private_key",
    "private-key",
    "privatekey",
    "access_key",
    "access-key",
    "accesskey",
    "authorization",
    "bearer",
    "credential",
    "credentials",
    "session",
    "jwt",
    "assertion",
    "verifier",
)

# A structured field (or log kwarg) is a secret when its name *contains* a
# keyword anywhere; the value is replaced wholesale. Deliberately broad
# (``max_tokens`` is masked too): a key is a declared field, so over-masking
# costs one readable value, while a missed key leaks the whole secret.
_SENSITIVE_KEY_MARKERS: tuple[str, ...] = _CREDENTIAL_KEYWORDS
_SENSITIVE_EXACT_KEYS = frozenset(
    {
        "cookie",
        "set-cookie",
        "x-api-key",
        "x-auth-token",
        "x-admin-token",
        "proxy-authorization",
    }
)

# Anchored to the start of its character run, not to ``\b``: a word boundary
# recurs inside ``a.a.a.…``, and every one of them restarted a scan to the end
# of the run (quadratic; ``"a." * 50000`` cost seconds per log entry).
_EMAIL_REGEX = re.compile(
    r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"
)

# The userinfo of a URL inside running text (``redis://user:pw@host``), up to the
# last ``@`` of its authority. Runs before the e-mail pass, which would take
# ``pw@host.tld`` for an address and keep the first letters of the password.
_USERINFO_REGEX = re.compile(r"://[^\s/?#\"'<>]+@")

# --- key=value pairs inside free text ----------------------------------------
#
# A key in running text is a credential when one of its words *ends* in a
# keyword: ``access_token``, ``clientSecret``, ``x-api-key``, ``db_pwd``,
# ``token_type`` and ``passwordHash`` all qualify, ``tokenizer``,
# ``secretary`` and ``max_tokens`` do not. The keyword is found by a lookahead confined to that word, so a key
# of any length is seen, and a match only starts at a word boundary, so the
# scan stays linear. Earlier forms either wrapped the keyword in unbounded
# ``[\w-]*`` affixes (quadratic backtracking over keyword-like text) or
# bounded them (a long key prefix skipped redaction).
_KEYWORD_ALTERNATION = "|".join(
    re.escape(k) for k in sorted(_CREDENTIAL_KEYWORDS, key=len, reverse=True)
)
# The keyword ends its word at a ``_``/``-``/non-word character, or at a
# camelCase hump (``passwordHash``), matched case-sensitively so that
# ``tokenizer`` stays readable under IGNORECASE.
_KEYWORD_END = r"(?:(?![^\W_])|(?=(?-i:[A-Z])))"
_CREDENTIAL_KEY = rf"(?=[\w-]*?(?:{_KEYWORD_ALTERNATION}){_KEYWORD_END})[\w-]+"
# An auth-scheme word belongs to the value: taken alone it would be
# "redacted" while the credential after it stayed readable.
_SCHEME = r"(?:(?:bearer|basic|token)\s+)"
# Quoted values (JSON, Python reprs): the quotes stay, the content goes. Each
# alternative consumes one character or one escape, so they never overlap; a
# missing closing quote masks to the end of the line (fail closed).
_QUOTED = (
    r'b?"(?:[^"\\\n]|\\.)*(?P<dq>")?'
    r"|b?'(?:[^'\\\n]|\\.)*(?P<sq>')?"
)
_BARE = r"[^\s&,;\"'}\]]+"
# ``password hunter2`` is masked, ``password policy`` is prose: a value that
# follows only whitespace must carry a scheme word or look like a credential
# (a digit or a symbol).
_SHAPED = r"(?=[^\s&,;\"'}\]]*?[\d@#$%^&*_+=/~])"


# ``<key>`` then ``:``/``=`` and any value, or whitespace and a
# credential-shaped value. ``{key}`` is filled per pass below.
_PAIR_TEMPLATE = (
    r"(?<![\w-])(?P<k>{key})(?P<q>[\"']?)"
    rf"(?:(?P<sep>\s*[:=]\s*)(?P<v>{_SCHEME}?(?:{_QUOTED}|{_BARE}))"
    rf"|(?P<ws>[ \t]+)(?P<wv>{_SCHEME}{_BARE}|{_SHAPED}{_BARE}))"
)


def _mask_pair(m: re.Match[str], mask: str) -> str:
    """Rebuild a matched pair with its value masked, quotes preserved."""
    if m.group("sep") is None:
        return f"{m.group('k')}{m.group('q')}{m.group('ws')}{mask}"
    value = m.group("v")
    prefix = "b" if value[:2] in ('b"', "b'") else ""
    opening = value[len(prefix)] if value[len(prefix) :][:1] in ('"', "'") else ""
    closing = m.group("dq") or m.group("sq") or ""
    head = f"{m.group('k')}{m.group('q')}{m.group('sep')}"
    return f"{head}{prefix}{opening}{mask}{closing}"


# Log messages: the credential vocabulary.
_CREDENTIALS_REGEX = re.compile(
    _PAIR_TEMPLATE.replace("{key}", _CREDENTIAL_KEY), re.IGNORECASE
)

# The keywords no other keyword contains: a text holding none of these holds
# no keyword at all (``secret_key`` implies ``secret``).
_CREDENTIAL_NEEDLES: tuple[str, ...] = tuple(
    k
    for k in _CREDENTIAL_KEYWORDS
    if not any(other != k and other in k for other in _CREDENTIAL_KEYWORDS)
)


# One alternation instead of a Python-level scan of every marker per key; the
# same predicate (a marker occurs anywhere in the lowercased key).
_KEY_MARKER_RE = re.compile(
    "|".join(
        re.escape(m) for m in sorted(_SENSITIVE_KEY_MARKERS, key=len, reverse=True)
    )
)
#: Keys longer than this are judged every time rather than remembered, so one
#: giant attacker-chosen dict key cannot pin memory in the cache below.
_KEY_CACHE_MAX_CHARS = 128


def _judge_key(key: str) -> bool:
    lowered = key.lower()
    if lowered in _SENSITIVE_EXACT_KEYS:
        return True
    return _KEY_MARKER_RE.search(lowered) is not None


@lru_cache(maxsize=1024)
def _judge_short_key(key: str) -> bool:
    return _judge_key(key)


def _key_is_sensitive(key: str) -> bool:
    """Whether a structured field named ``key`` holds a secret (by its name).

    A log pipeline sees the same few dozen field names on every entry, so the
    verdict is remembered (pure function of the name, nothing about a value).
    """
    if len(key) > _KEY_CACHE_MAX_CHARS:
        return _judge_key(key)
    return _judge_short_key(key)


def _is_blank(value: Any) -> bool:
    """``None`` or an empty string: nothing in it to protect or to mask."""
    return value is None or (isinstance(value, str) and not value)


def _mask_email(match: re.Match[str]) -> str:
    email = match.group(0)
    try:
        user, domain = email.split("@")
    except ValueError:
        return "[EMAIL_REDACTED]"
    masked = (user[:3] + "***") if len(user) > 3 else (user[0] + "***")
    return f"{masked}@{domain}"


def _mask_userinfo(text: str, mask: str) -> str:
    return _USERINFO_REGEX.sub(lambda _m: f"://{mask}@", text)


def _mask_text_unfiltered(value: str) -> str:
    """Every masking pass, unconditionally: the reference for :func:`_mask_text`."""
    value = _mask_userinfo(value, _REDACTED)
    value = _EMAIL_REGEX.sub(_mask_email, value)
    return _mask_credentials(value, _CREDENTIALS_REGEX, _REDACTED)


def _mask_text(value: str) -> str:
    """Mask emails and credentials in ``value``, skipping passes that cannot match.

    This runs on the calling thread for every string of every log line, and
    nearly all of them hold neither an email nor a credential; the pair regex
    alone cost ~20 µs on a 110-character line and ~300 µs on a traceback. Each
    skipped pass is skipped on a *necessary* condition of its regex, so the
    result is identical to :func:`_mask_text_unfiltered`:

    * an email and a URL's userinfo need a literal ``@``;
    * a credential pair needs one of the keywords in its key, and a bearer
      token needs the word ``bearer`` (itself a keyword). The check is a
      lowercase substring test, which equals the regexes' case-insensitive
      match only for ASCII text — ``re.IGNORECASE`` also folds ``ſ``, ``ı``
      and the Kelvin sign onto ASCII letters — so any non-ASCII string takes
      every pass;
    * a JWT or Google token needs one of its three case-sensitive prefixes.
    """
    if not value.isascii():
        return _mask_text_unfiltered(value)
    if "@" in value:
        value = _mask_userinfo(value, _REDACTED)
        value = _EMAIL_REGEX.sub(_mask_email, value)
    if _contains_any(value.lower(), _CREDENTIAL_NEEDLES):
        return _mask_credentials(value, _CREDENTIALS_REGEX, _REDACTED)
    if _contains_any(value, _TOKEN_PREFIXES):
        return _JWT.sub(_REDACTED, value)
    return value


def _contains_any(text: str, needles: Iterable[str]) -> bool:
    """Whether any of ``needles`` occurs in ``text``.

    A plain loop on purpose: this runs for every string of every log record,
    and ``any()`` over a generator spends more on resuming the generator than
    on the substring tests themselves.
    """
    for needle in needles:
        if needle in text:
            return True
    return False


def _redact_value(value: Any) -> Any:
    if isinstance(value, str):
        return _mask_text(value)
    if isinstance(value, dict):
        return {
            k: (
                _REDACTED
                if isinstance(k, str) and _key_is_sensitive(k) and not _is_blank(v)
                else _redact_value(v)
            )
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return type(value)(_redact_value(v) for v in value)
    return value


def redact_value(value: Any) -> Any:
    """Mask secrets in a structured value, by key and by value.

    The pass the log pipeline runs on every structured field, for callers that
    hand a value to a log-like sink they do not own:
    a ``dict`` entry whose key names a credential (``token``, ``password``,
    ``authorization``…) is replaced wholesale, and every remaining string has
    its e-mail local parts and inline credentials masked. Lists and tuples are
    walked; any other value is returned as is.

    Args:
        value: The value to redact. Never mutated.

    Returns:
        A redacted copy of ``dict``/``list``/``tuple``/``str`` input, or
        ``value`` itself for any other type.
    """
    return _redact_value(value)


def redact_url_credentials(url: str) -> str:
    """Return ``url`` with any embedded ``user:password@`` userinfo removed.

    Connection strings (``redis://:pass@host``, ``postgres://u:p@host``) must
    never be logged verbatim — the password would land in logs/Sentry. Logs the
    scheme/host/port/path only. Anything that is not a ``str`` comes back as
    ``[REDACTED]``: there is no telling what it would print.
    """
    from urllib.parse import urlsplit, urlunsplit

    if not isinstance(url, str):  # nothing safe to echo
        return _REDACTED
    try:
        parts = urlsplit(url)
        # ``.port`` raises ValueError on a non-numeric or out-of-range port:
        # read it first, ``redis://u:s3/x@host`` shows up as user-less here.
        port = parts.port
        if parts.username is None and parts.password is None:
            # ``redis://:12/x@host``: an authority that names no host is a
            # password cut short by its own ``/``.
            cut_short = parts.netloc and not parts.hostname
            return _strip_userinfo(url) if cut_short else url
        host = parts.hostname or ""
        if port:
            host = f"{host}:{port}"
    except ValueError:  # malformed URL (bad IPv6 netloc, bad port)
        # Fail closed: a URL urlsplit cannot parse may still carry userinfo,
        # and returning it unchanged would log the password.
        return _strip_userinfo(url)
    return urlunsplit((parts.scheme, host, parts.path, parts.query, parts.fragment))


_URL_LEAD = re.compile(r"(?:[A-Za-z][A-Za-z0-9+.-]*:)?//")
_HOST_PORT = re.compile(r"[^:@\[\]]+(?::\d*)?\Z")


def _strip_userinfo(url: str) -> str:
    """Drop the userinfo of a URL that does not parse, without parsing it.

    Normally that is everything up to the last ``@`` of the authority. An
    unescaped ``/`` in a password ends the authority too early, and no ``@`` is
    left in it: unless what remains reads as ``host`` or ``host:port``, the cut
    then moves to the last ``@`` of the whole string.
    """
    lead = _URL_LEAD.match(url)
    if lead is None:
        # ``urlsplit`` skips spaces and control characters this does not: it saw
        # an authority somewhere, so nothing before the last ``@`` is safe.
        return url.rpartition("@")[2]
    rest = url[lead.end() :]
    authority = rest.partition("/")[0]
    if "@" in authority:
        cut = authority.rindex("@") + 1
    elif _HOST_PORT.match(authority):
        return url
    else:
        cut = rest.rfind("@") + 1
    return lead.group() + rest[cut:]


def redact_sensitive(
    _logger: Any, _method: str, event_dict: MutableMapping[str, Any]
) -> MutableMapping[str, Any]:
    """structlog processor: strip secrets from every log entry.

    Two complementary passes, so both structured kwargs and raw message strings
    are covered (the previous stdlib-filter approach saw neither structlog
    kwargs nor JSON-rendered fields):

    1. **By key** — any field whose name marks it a secret (``token``,
       ``authorization``, ``password``…) has its value replaced with
       ``[REDACTED]``, recursively into nested dicts/lists.
    2. **By value** — remaining string values (including the message ``event``)
       have emails masked and inline ``key=secret``, JSON/repr
       ``"key": "secret"``, ``Bearer <t>`` and JWT-looking values redacted.

    Gated on ``log_masking_enabled`` (default on). Installed in both the
    structlog pipeline and the foreign-log pre-chain by ``configure_logging``,
    so it applies on the FastAPI/uvicorn path — not only the MCP server.
    """
    try:
        if not getattr(get_app_config(), "log_masking_enabled", True):
            return event_dict
    # Unreadable config: keep masking on (the safe default).
    except Exception:  # silent-ok: structlog processor; logging here recurses
        pass

    for key in list(event_dict.keys()):
        if (
            isinstance(key, str)
            and key != "event"
            and _key_is_sensitive(key)
            and not _is_blank(event_dict[key])
        ):
            event_dict[key] = _REDACTED
        else:
            event_dict[key] = _redact_value(event_dict[key])
    return event_dict


# --- free text from third parties (provider error bodies, exception messages) ----
#
# The key-name pass cannot see inside a string. These patterns are for text
# that may echo a credential back: a provider's error body, a transport error
# carrying a URL with a query. Same pairs as the log pass plus the OAuth
# ``code`` (a numeric ``code`` — an HTTP/error status — is kept). A
# non-credential pair is never matched, so it cannot swallow a credential
# behind it (``status=token=…``).
_SECRET_PAIR = re.compile(
    _PAIR_TEMPLATE.replace("{key}", rf"(?:{_CREDENTIAL_KEY}|code(?![\w-]))"),
    re.IGNORECASE,
)
_BEARER = re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=-]{8,}")
_JWT = re.compile(
    r"\beyJ[\w-]{5,}\.[\w-]{5,}\.[\w-]*|\bya29\.[\w-]{10,}|(?<![\w/])1//[\w-]{20,}"
)
# The literal each ``_JWT`` alternative starts with (see ``_mask_text``).
_TOKEN_PREFIXES: tuple[str, ...] = ("eyJ", "ya29.", "1//")
_MAX_FREE_TEXT = 4096


def _mask_credentials(text: str, pairs: re.Pattern[str], mask: str) -> str:
    """Mask credential pairs, standalone bearer tokens and JWT-like strings."""

    def pair(m: re.Match[str]) -> str:
        value = m.group("v") if m.group("sep") is not None else m.group("wv")
        if m.group("k").lower() == "code" and value.strip("\"'").isdigit():
            return m.group(0)
        # Nothing to hide in an absent value: masking ``"session_id": null``
        # turned a valid JSON document into an invalid one.
        if value.strip("\"'") == "" or value.lower() in ("null", "none"):
            return m.group(0)
        return _mask_pair(m, mask)

    text = pairs.sub(pair, text)
    text = _BEARER.sub(lambda m: f"{m.group(1)} {mask}", text)
    return _JWT.sub(lambda _m: mask, text)


def redact_secrets(
    text: str, secrets: Iterable[str] = (), *, mask: str = _REDACTED
) -> str:
    """Mask credentials in third-party free text (key=value, JSON, bearer, JWT).

    Covers every key the credential vocabulary names (``*_token``,
    ``*secret``, ``password``/``pwd``, ``api_key``, ``private_key``,
    ``Authorization``…) and OAuth ``code`` values, in ``key=value``,
    ``key: value``, JSON and Python-repr (``"key": "value"``, ``'key': 'v'``)
    forms, ``key <credential-shaped value>``, plus standalone
    ``Bearer <token>``, JWT-looking strings and the ``user:password@`` of a URL.
    A numeric ``code`` (an
    HTTP/error status) is kept. ``secrets`` are masked wherever they appear,
    whatever surrounds them.
    """
    for secret in secrets:
        if secret:
            text = text.replace(secret, mask)
    return _mask_credentials(_mask_userinfo(text, mask), _SECRET_PAIR, mask)


def redact_text(text: str, *, mask: str = _REDACTED) -> str:
    """Mask e-mail addresses and credentials in free text bound for storage.

    The pass for user-supplied text a feature persists (a stored query or
    answer): e-mail local parts are masked as the log pipeline masks them,
    then :func:`redact_secrets` masks every credential shape it knows.

    Args:
        text: The text to redact.
        mask: Replacement for masked credentials.

    Returns:
        The redacted text.
    """
    text = _EMAIL_REGEX.sub(_mask_email, _mask_userinfo(text, mask))
    return _mask_credentials(text, _SECRET_PAIR, mask)


def safe_snippet(
    text: str, secrets: Iterable[str] = (), *, limit: int = 200, mask: str = _REDACTED
) -> str:
    """A bounded, single-line, redacted excerpt of untrusted ``text``.

    Redaction runs before the cut so a credential straddling the limit cannot
    leave a readable prefix; control characters (log forging) become spaces.
    """
    cleaned = redact_secrets(text[:_MAX_FREE_TEXT], secrets, mask=mask)
    cleaned = " ".join(cleaned.split())
    return cleaned[:limit]


__all__ = [
    "redact_secrets",
    "redact_sensitive",
    "redact_text",
    "redact_url_credentials",
    "redact_value",
    "safe_snippet",
]
