"""How the name a value sits under treats it in an approval preview.

Split from :mod:`baselith.core.orchestration.approval_preview` (module size cap).
The preview must show no more than the view it replaced did, except for two
things: the source text of a field named exactly ``code`` (the Tree-of-Thoughts
``execute_code`` gate asks a person to let that run) and numbers.

* A **credential name** hides its value whatever it holds: the words of
  :data:`~baselith.core.orchestration.hook_redaction.SENSITIVE_KEY_WORDS`
  (``password``, ``api_key``, ``authorization``…) and the ones that are as often
  an S3 key or a chat session as a credential (``key``, ``pin``, ``otp``,
  ``totp``, ``sig``, ``signature``, ``session``, ``session_id``, ``sid``). A
  string under one is blanked, and so is a mapping or a list: every string below
  it is hidden whatever it is named. A bare number or boolean stays readable
  under the second group and under a name that says it is a count
  (``token_count``), except that a 4 to 10 digit number under ``pin``, ``otp``
  or ``totp`` is still a code.
* The bare name ``code`` is **soft**: its string is blanked when it looks like a
  credential (a verification code, a long unbroken token) and shown otherwise,
  so source text stays readable. Credentials *assigned inside* that text are
  still masked by the text pass.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache
from typing import Final

__all__ = [
    "CODE",
    "DIGITS",
    "HARD",
    "PLAIN",
    "ArgName",
    "classify_key",
    "code_looks_like_credential",
]

#: Longest key classified (a longer one is blanked).
_MAX_KEY_CLASSIFIED: Final = 1024

#: Credential words that are as often a harmless identifier: a value under one
#: of them is blanked all the same, but a bare number beside it is not a secret.
_AMBIGUOUS_WORDS: Final = frozenset(
    {"key", "pin", "otp", "totp", "sig", "signature", "session", "sessionid", "sid"}
)
#: Of those, the ones a short digit string is a secret under.
_DIGIT_WORDS: Final = frozenset({"pin", "otp", "totp"})
#: Words that qualify an ambiguous name without making it a different kind of
#: credential (``session_id``, ``cache_key``). Anything else (``api``, ``ssh``…)
#: makes the name a credential name proper, under which a number is hidden.
_BENIGN: Final = frozenset(
    {
        "id", "ids", "name", "names", "number", "num", "index", "idx", "type",
        "kind", "status", "label", "chat", "conversation", "thread", "browser",
        "user", "agent", "run", "task", "job", "request", "cache", "object",
        "s3", "primary", "foreign", "partition", "sort", "row", "record",
        "lookup", "shard", "redis", "bucket", "file", "path", "storage",
        "idempotency", "dedupe", "group", "order", "join", "hash", "version",
    }
)  # fmt: skip
#: A number under a credential-named key is a count, not a secret, when the key
#: says so (``token_count``, ``token_limit``).
_QUANTITY: Final = frozenset(
    {
        "count", "counts", "limit", "max", "min", "total", "size", "length",
        "budget", "usage", "used", "num", "number", "ttl", "remaining",
        "expires", "expiry",
    }
)  # fmt: skip


@dataclass(frozen=True, slots=True)
class ArgName:
    """How the key a value sits under treats it."""

    hard: bool = False  # blank every string (and every container) under it
    soft: bool = False  # blank a string only when it looks like a credential
    digits: bool = False  # a 4 to 10 digit number is a code under this name
    numbers: bool = False  # a bare number or boolean is not a secret here


PLAIN: Final = ArgName()
HARD: Final = ArgName(hard=True)
CODE: Final = ArgName(soft=True, digits=True)


@lru_cache(maxsize=2048)
def classify_key(key: str) -> ArgName:
    """The treatment of the value under ``key`` (see the module docstring)."""
    from baselith.core.orchestration.hook_redaction import (
        SENSITIVE_KEY_WORDS,
        key_words,
    )

    if len(key) > _MAX_KEY_CLASSIFIED:
        return HARD
    words = key_words(key)
    if words == ["code"]:
        return CODE
    sensitive = [w for w in words if w in SENSITIVE_KEY_WORDS]
    if not sensitive:
        return PLAIN
    if (
        len(sensitive) == 1
        and sensitive[0] in _AMBIGUOUS_WORDS
        and all(w == sensitive[0] or w in _BENIGN for w in words)
    ):
        return ArgName(hard=True, numbers=True, digits=sensitive[0] in _DIGIT_WORDS)
    return ArgName(hard=True, numbers=any(w in _QUANTITY for w in words))


#: Characters an encoded credential is made of.
_TOKEN_ALPHABET: Final = re.compile(r"[A-Za-z0-9_\-+/=.~]+")
_HEX: Final = re.compile(r"[0-9a-fA-F]{24,}")
DIGITS: Final = re.compile(r"[0-9]{4,10}")
#: A verification, one-time or recovery code: one short word of letters, digits
#: and dashes. It is the shape of nothing a ``code`` field is asked to run.
_SHORT_CODE: Final = re.compile(r"[A-Za-z0-9\-]{4,12}")
#: A longer run of only those characters that holds a digit: a grouped recovery
#: code or a base32 seed, never source text.
_GROUPED_CODE: Final = re.compile(r"[A-Za-z0-9\-]{13,}")
#: Characters examined of one value; a longer one is read at both ends.
_SCAN: Final = 4096


def code_looks_like_credential(text: str) -> bool:
    """Whether a string under the bare name ``code`` is a credential, not source.

    True for a one-line value of 4 to 12 letters, digits and dashes (a
    verification or one-time code), for a longer unbroken run of letters, digits
    and dashes that holds a digit, and for a single unbroken run of token
    characters (no whitespace, quote or bracket) at least 16 long that mixes
    upper case, lower case and digits, is an alphanumeric run of 24 or more
    holding a digit, or is a hex run of 24 or more. Text with whitespace beside
    punctuation (``(``, ``=``, ``;``, ``:``, ``{``…), anything on several lines,
    paths and prose are none of these, so source stays readable.

    Args:
        text: The value.

    Returns:
        True when it must be blanked.
    """
    if len(text) <= _SCAN:
        s = text.strip()
        ends: tuple[str, ...] = (s,)
    else:
        half = _SCAN // 2
        ends = (text[:half].lstrip(), text[-half:].rstrip())
        s = "".join(ends)
    if _SHORT_CODE.fullmatch(s):
        return True
    if len(s) < 13 or not all(_TOKEN_ALPHABET.fullmatch(part) for part in ends):
        return False
    digit = any(c.isdigit() for c in s)
    if digit and all(_GROUPED_CODE.fullmatch(part) for part in ends):
        return True
    if len(s) < 16:
        return False
    if _HEX.fullmatch(s):
        return True
    upper = any(c.isupper() for c in s)
    lower = any(c.islower() for c in s)
    if upper and lower and digit:
        return True
    return len(s) >= 24 and s.isalnum() and digit and (upper or lower)
