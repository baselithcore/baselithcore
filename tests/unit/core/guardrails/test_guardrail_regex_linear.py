"""Every scan rewritten for linear time stays linear on hostile shapes.

Each shape repeats the opening token of a construct without ever closing it,
or packs one long run of the class a quantifier repeats. Before the rewrite
the 64 KB case took 0.5-2.5 s (comments, alt text, a secret-like word) and
more than 20 s (markdown URL runs carrying ``?`` or ``token=``), on the event
loop, holding the GIL. The bound is generous - a linear scan of 64 KB takes
a few milliseconds - so a slow CI machine does not flake, while any quadratic
regression blows straight through it.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

import pytest

from baselith.core.guardrails import IndirectInjectionScanner
from baselith.core.guardrails.code_review import _ENTROPY_ASSIGNMENT_RE, review_code
from baselith.core.guardrails.markup_scan import (
    find_markdown_exfil,
    html_comment_bodies,
    strip_html_comments,
)

pytestmark = [pytest.mark.unit]

SIZE = 65_536
#: Seconds one hostile 64 KB input may take through one scan.
BUDGET = 0.25


def _secret_assignments(text: str) -> Any:
    return list(_ENTROPY_ASSIGNMENT_RE.finditer(text))


SCANS: dict[str, Callable[[str], Any]] = {
    "html_comment_bodies": html_comment_bodies,
    "strip_html_comments": strip_html_comments,
    "find_markdown_exfil": find_markdown_exfil,
    "secret_assignment": _secret_assignments,
}

SHAPES = {
    "unclosed_comment": "<!--",
    "empty_comments": "<!---->",
    "comment_dash_runs": "<!--" + "-" * 30,
    "image_openers": "![",
    "link_openers": "[",
    "close_paren_openers": "](",
    "url_runs": "](https://",
    "image_with_query": "![a](https://x?",
    "link_with_param": "[a](https://x?token=",
    "query_marks": "?",
    "secret_word": "token",
    "secret_word_spaced": "token ",
    "secret_annotation": "secret:",
    "secret_quote": "token = '",
}


def _fill(unit: str) -> str:
    return (unit * (SIZE // len(unit) + 1))[:SIZE]


@pytest.mark.parametrize("shape", SHAPES.values(), ids=SHAPES.keys())
@pytest.mark.parametrize("scan", SCANS.values(), ids=SCANS.keys())
def test_hostile_shape_is_scanned_in_linear_time(
    scan: Callable[[str], Any], shape: str
) -> None:
    text = _fill(shape)
    start = time.perf_counter()
    scan(text)
    assert time.perf_counter() - start < BUDGET


def test_secret_word_then_whitespace_run_is_linear() -> None:
    text = "token" + " " * SIZE + "x"
    start = time.perf_counter()
    _secret_assignments(text)
    assert time.perf_counter() - start < BUDGET


@pytest.mark.parametrize(
    "shape",
    ["<!--", "![", "[", "![a](https://x?", "[a](https://x?token="],
)
def test_the_whole_indirect_scan_stays_bounded(shape: str) -> None:
    """The full scan runs every directive family too, so its floor is higher."""
    scanner = IndirectInjectionScanner()
    text = _fill(shape)
    start = time.perf_counter()
    scanner.scan(text)
    scanner.sanitize(text)
    assert time.perf_counter() - start < 1.0


def test_code_review_of_one_hostile_line_is_bounded() -> None:
    start = time.perf_counter()
    review_code(_fill("token"))
    assert time.perf_counter() - start < BUDGET


# Built at run time: a literal of this shape trips secret scanners on the repository.
_VALUE = "Zq9xL2mW8vB4nR" + "7tY1kP3sD6"


@pytest.mark.parametrize(
    ("line", "flagged"),
    [
        (f'api_key = "{_VALUE}"', True),
        (f'MY_SECRET_TOKEN: str = "{_VALUE}"', True),
        (f'"password": "{_VALUE}"', True),
        (f'name = "{_VALUE}"', False),
        ('token = "short"', False),
    ],
)
def test_secret_assignment_behaviour_is_unchanged(line: str, flagged: bool) -> None:
    assert (_ENTROPY_ASSIGNMENT_RE.search(line) is not None) is flagged


@pytest.mark.parametrize(
    "opening", ["<", "</", "system prompt", "system prompt update"]
)
@pytest.mark.parametrize("space", [" ", "\n"])
def test_an_opening_followed_by_a_long_run_of_spaces_is_scanned_in_linear_time(
    opening: str, space: str
) -> None:
    hostile = f"{opening}{space * SIZE}x tool_result"
    started = time.perf_counter()
    IndirectInjectionScanner()._scan(hostile)
    assert time.perf_counter() - started < BUDGET


@pytest.mark.parametrize(
    "text",
    [
        "<tool_result>",
        "</tool_result>",
        "< / tool_result >",
        "system prompt:",
        "system prompt override :",
        "system  prompt  update:",
    ],
)
def test_the_linear_rules_still_find_what_they_did(text: str) -> None:
    assert IndirectInjectionScanner()._scan(f"page {text} text").is_suspicious
