"""Key-name judging is one alternation behind a small cache; blanks stay blank.

The marker scan used to be a Python generator per field name per log entry. The
replacement must say exactly what it said (checked here against the old
implementation over a fuzz corpus), and a field with nothing in it (``None`` or
``""``) is no longer rewritten to ``[REDACTED]``: that turned
``"session_id": null`` into invalid JSON and hid that there was no session.
"""

from __future__ import annotations

import json
import random
import string

import pytest

from baselith.core.observability import redaction
from baselith.core.observability.redaction import (
    _CREDENTIAL_KEYWORDS,
    _SENSITIVE_EXACT_KEYS,
    _SENSITIVE_KEY_MARKERS,
    _key_is_sensitive,
    redact_secrets,
    redact_sensitive,
    redact_value,
)


def _reference(key: str) -> bool:
    """The implementation this replaced, verbatim."""
    lowered = key.lower()
    if lowered in _SENSITIVE_EXACT_KEYS:
        return True
    return any(marker in lowered for marker in _SENSITIVE_KEY_MARKERS)


def _corpus(n: int) -> list[str]:
    rng = random.Random(20261209)
    fragments = [*_CREDENTIAL_KEYWORDS, *_SENSITIVE_EXACT_KEYS, "id", "user", "x"]
    glue = ["", "_", "-", ".", " ", "ſ", "İ", "K"]  # K = Kelvin sign
    out = []
    for _ in range(n):
        parts = [rng.choice(fragments) for _ in range(rng.randint(1, 3))]
        key = rng.choice(glue).join(parts)
        if rng.random() < 0.3:
            key = key.upper()
        if rng.random() < 0.2:
            key += "".join(rng.choices(string.printable, k=rng.randint(1, 6)))
        out.append(key)
    out += ["", "http_method", "request_id", "tenant_id", "timestamp", "event"]
    return out


def test_the_alternation_agrees_with_the_marker_scan_it_replaced() -> None:
    corpus = _corpus(20_000)
    disagreements = [k for k in corpus if _key_is_sensitive(k) != _reference(k)]
    assert disagreements == []


def test_the_corpus_exercises_both_verdicts() -> None:
    verdicts = {_reference(k) for k in _corpus(2_000)}
    assert verdicts == {True, False}


def test_a_giant_key_is_judged_but_not_remembered() -> None:
    redaction._judge_short_key.cache_clear()
    key = "a" * 5_000 + "password"
    assert _key_is_sensitive(key) is True
    assert redaction._judge_short_key.cache_info().currsize == 0


def test_the_cache_is_bounded() -> None:
    redaction._judge_short_key.cache_clear()
    for i in range(5_000):
        _key_is_sensitive(f"field_{i}")
    assert redaction._judge_short_key.cache_info().currsize <= 1024


@pytest.mark.parametrize("blank", [None, ""])
def test_a_blank_secret_field_is_left_alone(blank) -> None:
    entry = {"event": "x", "session_id": blank, "password": blank}
    assert redact_sensitive(None, "info", entry) == {
        "event": "x",
        "session_id": blank,
        "password": blank,
    }
    assert redact_value({"token": blank}) == {"token": blank}


def test_a_filled_secret_field_is_still_masked() -> None:
    entry = redact_sensitive(None, "info", {"event": "x", "session_id": "abc"})
    assert entry["session_id"] == "[REDACTED]"
    assert redact_value({"token": 0})["token"] == "[REDACTED]"  # 0 is a value
    assert redact_value({"token": " "})["token"] == "[REDACTED]"


def test_an_audit_json_line_stays_valid_json() -> None:
    line = json.dumps(
        {"event_id": "e1", "user_id": None, "session_id": None, "action": "x"}
    )

    masked = redact_secrets(line)

    assert json.loads(masked)["session_id"] is None
    assert masked == line


@pytest.mark.parametrize(
    "text",
    [
        '{"password": "hunter2"}',
        "password=hunter2",
        '{"session_id": "abc123"}',
        "token: abc.def",
        '{"api_key": "sk-12345"}',
    ],
)
def test_real_values_are_still_masked(text: str) -> None:
    assert "[REDACTED]" in redact_secrets(text)


@pytest.mark.parametrize(
    "text", ['{"password": ""}', "password=null", "token=None", '{"secret": null}']
)
def test_absent_values_are_not_rewritten(text: str) -> None:
    assert redact_secrets(text) == text


def test_a_quoted_null_is_a_string_and_is_masked() -> None:
    assert "[REDACTED]" in redact_secrets('{"password": "null"}')
