"""Cheap necessary conditions that let a scan skip a pattern it cannot match.

The indirect-injection scanner runs on every tool result, and its agent-directive
stage used to search the text with 68 override patterns one after the other
(0.52 ms per 1000 characters, 4.1 ms for an 8 KB observation) although almost
all of them need a word or a character that ordinary text does not contain.

A **gate** is a condition every match of a pattern must satisfy: the pattern's
longest mandatory literal run (``instrucciones``, ``system prompt``), or, for an
alternation, one literal per alternative; and, for a pattern made only of
character classes (the Cyrillic, Arabic and Chinese families), a small set of
characters one of which every match contains. ``literal in text`` is a substring
search in C, hundreds of times cheaper than the regex, and a pattern whose gate
is absent from the text *cannot match*. A pattern whose gate is present is run
exactly as before, so the findings (which phrase, in which order) are unchanged;
only the work spent on patterns that could not have matched goes.

Soundness rests on three rules, each enforced here rather than assumed:

* Only case-sensitive patterns are gated. Under ``IGNORECASE`` a literal also
  matches characters ``str.lower`` does not map to it (``İ`` for ``i``), so a
  substring test would miss a match; those patterns are always run.
* A literal run is *consecutive* ``LITERAL`` opcodes of one sequence, which are
  adjacent in any matched text; anything else (a class, a repeat, an
  assertion, a back-reference) ends the run.
* Anything the analysis does not understand yields *no gate*, never a wrong
  one: the pattern is run. The analysis reads the parser ``re`` itself uses, so
  a CPython change that renames its internals costs speed, not verdicts.
"""

from __future__ import annotations

import importlib
import re
from collections.abc import Iterable, Iterator, Sequence
from typing import Any

__all__ = [
    "MIN_GATED_CHARS",
    "GatedPatterns",
    "is_worth_gating",
    "required_chars",
    "required_literals",
]

#: Text shorter than this is searched with every pattern, gated or not. Testing
#: ~70 gates is a fixed Python-level cost (about 10 µs) that a regex search over
#: a dozen characters (about 5 µs for all 68) does not repay: a short field of a
#: structured payload scanned 6 µs before the gates and 11 µs with them. From
#: about 30 characters on, the gates win, by 2x at 50 and 4x at 1000.
MIN_GATED_CHARS = 32

#: A literal this short filters nothing: it is in almost every text.
_MIN_USEFUL_LENGTH = 3
#: A character class bigger than this is not enumerated (and so not gated on).
_MAX_CLASS_SIZE = 600
#: A required-character set bigger than this filters too little to be worth it.
_MAX_REQUIRED_CHARS = 120


def _literals_of(sub: Any, constants: Any) -> tuple[str, ...] | None:
    """OR-list of literals, at least one of which occurs in every match of ``sub``.

    ``None`` when there is no such guarantee.
    """
    c = constants
    candidates: list[tuple[str, ...]] = []
    run: list[str] = []

    def flush() -> None:
        if run:
            candidates.append(("".join(run),))
            run.clear()

    for op, av in sub:
        if op is c.LITERAL:
            run.append(chr(av))
            continue
        flush()
        if op is c.SUBPATTERN:
            _group, add_flags, _del_flags, inner = av
            if add_flags & re.IGNORECASE:
                continue
            found = _literals_of(inner, constants)
            if found:
                candidates.append(found)
        elif op is c.BRANCH:
            alternatives: list[str] = []
            for branch in av[1]:
                found = _literals_of(branch, constants)
                if not found:
                    alternatives = []
                    break
                alternatives.extend(found)
            if alternatives:
                candidates.append(tuple(alternatives))
        elif op in (c.MAX_REPEAT, c.MIN_REPEAT):
            minimum, _maximum, inner = av
            if minimum >= 1:
                found = _literals_of(inner, constants)
                if found:
                    candidates.append(found)
    flush()
    if not candidates:
        return None
    # The most selective: the one whose shortest literal is longest, then the
    # one with the fewest literals to look for.
    return max(candidates, key=lambda lits: (min(len(x) for x in lits), -len(lits)))


def _chars_of_item(op: Any, av: Any, c: Any) -> set[str] | None:
    """The characters one mandatory item can consume; ``None`` if unbounded."""
    if op is c.LITERAL:
        return {chr(av)}
    if op is c.IN:
        members: set[str] = set()
        for kind, value in av:
            if kind is c.LITERAL:
                members.add(chr(value))
            elif kind is c.RANGE:
                low, high = value
                if high - low >= _MAX_CLASS_SIZE:
                    return None
                members.update(chr(code) for code in range(low, high + 1))
            else:  # NEGATE, CATEGORY: not a finite set of characters
                return None
            if len(members) > _MAX_CLASS_SIZE:
                return None
        return members
    if op is c.SUBPATTERN:
        return _chars_of_sequence(av[3], c)
    if op is c.BRANCH:
        union: set[str] = set()
        for branch in av[1]:
            found = _chars_of_sequence(branch, c)
            if found is None:
                return None
            union |= found
        return union
    if op in (c.MAX_REPEAT, c.MIN_REPEAT):
        minimum, _maximum, inner = av
        return _chars_of_sequence(inner, c) if minimum >= 1 else None
    return None


def _chars_of_sequence(sub: Any, c: Any) -> set[str] | None:
    """The smallest set of characters one of which every match of ``sub`` contains."""
    best: set[str] | None = None
    for op, av in sub:
        found = _chars_of_item(op, av, c)
        if found is not None and (best is None or len(found) < len(best)):
            best = found
    return best


def required_chars(pattern: re.Pattern[str]) -> frozenset[str] | None:
    """Characters of which one occurs in every match of ``pattern``.

    The gate for a pattern with no mandatory literal run: a pattern made of
    character classes (``[пn][оo0][кk]``) still consumes, in each match, a
    character from its most selective mandatory item.

    Args:
        pattern: A compiled pattern.

    Returns:
        The characters, or ``None`` when the pattern is case-insensitive, has no
        mandatory item that is a finite set of characters, or the set is too
        large to filter anything.
    """
    if pattern.flags & re.IGNORECASE:
        return None
    try:
        _constants = importlib.import_module("re._constants")
        _parser = importlib.import_module("re._parser")

        found = _chars_of_sequence(
            _parser.parse(pattern.pattern, pattern.flags), _constants
        )
    except Exception:  # silent-ok: an unreadable pattern is simply not gated
        return None
    if not found or len(found) > _MAX_REQUIRED_CHARS:
        return None
    return frozenset(found)


def required_literals(pattern: re.Pattern[str]) -> tuple[str, ...] | None:
    """The gate of ``pattern``: literals of which one occurs in every match.

    Args:
        pattern: A compiled pattern.

    Returns:
        The literals (any one must be a substring of a matching text), or
        ``None`` when the pattern cannot be gated: it is case-insensitive, the
        analysis found nothing mandatory and selective, or the parser's
        internals are not what this module knows.
    """
    if pattern.flags & re.IGNORECASE:
        return None
    try:
        # CPython internals: see the module docstring.
        _constants = importlib.import_module("re._constants")
        _parser = importlib.import_module("re._parser")

        tree = _parser.parse(pattern.pattern, pattern.flags)
        literals = _literals_of(tree, _constants)
    except Exception:  # silent-ok: an unreadable pattern is simply not gated
        return None
    if not literals or min(len(x) for x in literals) < _MIN_USEFUL_LENGTH:
        return None
    return tuple(dict.fromkeys(literals))


def is_worth_gating(text: str) -> bool:
    """Whether ``text`` is long enough for gates to be cheaper than searching."""
    return len(text) >= MIN_GATED_CHARS


class GatedPatterns:
    """An ordered set of patterns, each searched only if it could match.

    Args:
        patterns: The patterns, in the order their findings are reported.
    """

    __slots__ = ("_all", "_entries")

    def __init__(self, patterns: Sequence[re.Pattern[str]]) -> None:
        entries: list[
            tuple[re.Pattern[str], tuple[str, ...] | None, frozenset[str] | None]
        ] = []
        for pattern in patterns:
            literals = required_literals(pattern)
            chars = None if literals is not None else required_chars(pattern)
            entries.append((pattern, literals, chars))
        self._entries = tuple(entries)
        self._all = tuple(patterns)

    def __len__(self) -> int:
        return len(self._entries)

    @property
    def gated(self) -> int:
        """How many patterns carry a gate (diagnostics, tests)."""
        return sum(1 for _, lits, chars in self._entries if lits or chars)

    def candidates(self, text: str) -> Iterable[re.Pattern[str]]:
        """The patterns that could match ``text``, in their original order."""
        if not is_worth_gating(text):
            return self._all
        return self._gated(text)

    def _gated(self, text: str) -> Iterator[re.Pattern[str]]:
        present: set[str] | None = None
        for pattern, literals, chars in self._entries:
            if literals is not None:
                if not any(literal in text for literal in literals):
                    continue
            elif chars is not None:
                if present is None:
                    present = set(text)
                if chars.isdisjoint(present):
                    continue
            yield pattern
