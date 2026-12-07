"""An IBAN written in groups of four (the printed format) is masked as an IBAN.

The pattern used to match only the compact form, so ``DE89 3704 0044 0532 0130
00`` lost its middle to the card-number pattern and came out as ``DE89
[CREDIT_CARD_REDACTED] 00``: sixteen of its eighteen digits hidden, the country,
the check digits and the tail left readable.
"""

from __future__ import annotations

import time

import pytest

from baselith.core.guardrails.config import COMPILED_PII_PATTERNS, PII_PATTERNS
from baselith.core.guardrails.output_guard import OutputGuard
from baselith.core.orchestration.hook_decisions import RedactArgs
from baselith.core.orchestration.hook_redact_apply import redaction_result

IBAN = COMPILED_PII_PATTERNS["iban"]

VALID = [
    "DE89370400440532013000",
    "DE89 3704 0044 0532 0130 00",
    "GB29 NWBK 6016 1331 9268 19",
    "GB29NWBK60161331926819",
    "FR14 2004 1010 0505 0001 3M02 606",
    "IT60 X054 2811 1010 0000 0123 456",
    "IT60X0542811101000000123456",
    "ES91 2100 0418 4502 0005 1332",
    "NL91 ABNA 0417 1643 00",
    "NO93 8601 1117 947",
    "CH93 0076 2011 6238 5295 7",
]

NOT_AN_IBAN = [
    "ISO27001",
    "HTTP2",
    "AB12 CD34",
    "AB12 CD34 EF56",
    "XX99 ab",
    "the year 2024 and 1999",
    "invoice INV 2024 0001",
]


@pytest.mark.parametrize("text", VALID)
def test_the_whole_iban_is_one_match(text: str) -> None:
    match = IBAN.search(f"pay {text} today")
    assert match is not None
    assert match.group(0) == text


@pytest.mark.parametrize("text", NOT_AN_IBAN)
def test_ordinary_text_is_not_an_iban(text: str) -> None:
    assert IBAN.search(f"see {text} here") is None


def test_the_spaced_iban_is_masked_whole_by_the_output_guard() -> None:
    result = OutputGuard().filter("wire to DE89 3704 0044 0532 0130 00 please")
    assert result.filtered_output == "wire to [IBAN_REDACTED] please"
    assert result.redactions and "iban" in result.redactions
    assert "credit_card" not in result.redactions


def test_iban_is_tried_before_the_card_pattern() -> None:
    names = list(PII_PATTERNS)
    assert names.index("iban") < names.index("credit_card")


@pytest.mark.parametrize("kinds", [("iban", "credit_card"), ("credit_card", "iban")])
def test_a_hook_redaction_masks_the_spaced_iban_whole_in_either_order(
    kinds: tuple[str, str],
) -> None:
    args = {"note": "pay DE89 3704 0044 0532 0130 00 now"}
    result = redaction_result(args, [RedactArgs(kinds)])
    assert result.args == {"note": "pay [IBAN_REDACTED] now"}


def test_a_card_number_is_still_a_card_number() -> None:
    result = OutputGuard().filter("card 4111 1111 1111 1111 expires soon")
    assert "[CREDIT_CARD_REDACTED]" in result.filtered_output
    assert "iban" not in (result.redactions or {})


def test_the_pattern_stays_linear_on_hostile_text() -> None:
    for text in (
        "AB12" + " AB12" * 20000,
        "AB12 " * 20000,
        "A" * 100000,
        ("AB12 " + "A" * 3 + " ") * 10000,
    ):
        started = time.perf_counter()
        IBAN.findall(text)
        assert time.perf_counter() - started < 0.5
