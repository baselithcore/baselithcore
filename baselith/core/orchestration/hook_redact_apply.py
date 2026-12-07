"""Applying a pre-hook's :class:`RedactArgs` to the real arguments.

A hook names PII kinds and, optionally, where to look; the core masks a copy
of the arguments with its own compiled patterns. An obligation must never pass
silently, so the pass **denies** (:class:`ToolHookDenied`) rather than let the
original through whenever it cannot honour what was asked:

- a requested path that matches nothing in the arguments;
- a selected subtree (the whole tree when ``paths`` is empty) holding a value
  it cannot inspect — a set, ``bytes``, or any object other than ``dict``,
  ``list``, ``tuple``, a mapping, ``str``, a number, ``bool`` or ``None``;
- a selected number whose digits match a requested kind (it cannot be masked
  without changing its type);
- an unknown kind, no kind at all, or a malformed path;
- an obligation with ``require_match=True`` whose kinds matched nothing in
  the leaves it selects (checked after every case above).

**Obfuscated values.** The view a hook reads is normalised (NFKC, invisible
format characters dropped), the real arguments are not: an IBAN written with a
zero-width space or a soft hyphen, or with fullwidth letters, would be found on
the view and missed here. So a selected string leaf whose normalised form
differs from it is also matched in that form, and when a kind matches there
the **whole leaf** becomes ``[KIND_REDACTED]``: the leaf carried the data in
an obfuscated form whose position in the raw text cannot be trusted, so the
mask is coarse but never leaves a fragment behind. A leaf that normalisation
does not change is masked in place, exactly as before.

Dictionary **keys are never redacted**: a key is part of the call's shape, and
rewriting it would change which argument a value is. A hook that suspects PII
in a key should deny the call instead.

Paths accept both syntaxes, mixed freely: ``cc.1``, ``items.*.note``,
``cc[1]``, ``items[*].note``, and a quoted bracket for a key that contains a
dot, ``["nested.key"].mail``. ``*`` matches any one key or index; a path that
names a container covers every string beneath it.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from baselith.core.orchestration.hook_decisions import RedactArgs, ToolHookDenied
from baselith.core.orchestration.hook_redaction import normalise_text

__all__ = [
    "RedactionResult",
    "apply_redactions",
    "parse_redaction_path",
    "redaction_changes",
    "redaction_result",
]


@dataclass(frozen=True)
class RedactionResult:
    """What one redaction pass produced.

    Attributes:
        args: The rewritten copy of the arguments.
        matches: How many substitutions were made (0: equal to the input).
    """

    args: Any
    matches: int


def parse_redaction_path(path: str) -> tuple[str, ...]:
    """Split a dotted/bracketed path into segments.

    Args:
        path: ``a.b``, ``a[0]``, ``a[*].b`` or ``["a.b"].c``.

    Returns:
        The segments, ``*`` for a wildcard.

    Raises:
        ValueError: An empty segment, an unclosed bracket or quote, or
            anything but a separator after a bracket.
    """
    segments: list[str] = []
    current: list[str] = []
    index, size = 0, len(path)
    expect_separator = False
    while index < size:
        char = path[index]
        if char == ".":
            if current:
                segments.append("".join(current))
                current = []
            elif not expect_separator:
                raise ValueError(f"empty segment in path {path!r}")
            expect_separator = False
            index += 1
            if index == size:
                raise ValueError(f"path {path!r} ends with a dot")
            continue
        if char == "[":
            if current:
                segments.append("".join(current))
                current = []
            close, segment = _bracket(path, index)
            segments.append(segment)
            index = close + 1
            expect_separator = True
            continue
        if expect_separator:
            raise ValueError(f"expected '.' or '[' after ']' in path {path!r}")
        current.append(char)
        index += 1
    if current:
        segments.append("".join(current))
    if not segments:
        raise ValueError("empty redaction path")
    return tuple(segments)


def _bracket(path: str, start: int) -> tuple[int, str]:
    """The index of the closing ``]`` and the segment inside the brackets."""
    inner = start + 1
    if inner < len(path) and path[inner] in "\"'":
        quote = path[inner]
        end = path.find(quote, inner + 1)
        if end < 0 or end + 1 >= len(path) or path[end + 1] != "]":
            raise ValueError(f"unclosed quoted segment in path {path!r}")
        return end + 1, path[inner + 1 : end]
    close = path.find("]", inner)
    if close < 0:
        raise ValueError(f"unclosed bracket in path {path!r}")
    segment = path[inner:close].strip()
    if segment != "*" and not segment.isdigit():
        raise ValueError(f"bracket segment must be an index, '*' or quoted: {path!r}")
    return close, segment


def _covers(pattern: Sequence[str], path: Sequence[str]) -> bool:
    if len(pattern) > len(path):
        return False
    return all(p in ("*", s) for p, s in zip(pattern, path, strict=False))


class _Rule:
    def __init__(self, redaction: RedactArgs) -> None:
        from baselith.core.guardrails.config import COMPILED_PII_PATTERNS

        self.rule = redaction.rule
        self.require_match = bool(getattr(redaction, "require_match", False))
        #: Leaves (and substitutions) of this obligation's kinds found so far.
        self.hits = 0
        if not redaction.kinds:
            raise ToolHookDenied(
                "a pre-hook asked for redaction without naming any PII kind",
                rule=redaction.rule,
            )
        self.kinds: list[tuple[str, re.Pattern[str]]] = []
        for kind in redaction.kinds:
            pattern = COMPILED_PII_PATTERNS.get(kind)
            if pattern is None:
                raise ToolHookDenied(
                    f"a pre-hook asked to redact unknown PII kind {kind!r}",
                    rule=redaction.rule,
                )
            self.kinds.append((kind, pattern))
        # Apply the kinds in the order of the PII table, not the caller's: the
        # table lists the specific patterns first (an IBAN before the card
        # pattern that would otherwise eat the middle of a spaced one).
        order = {name: index for index, name in enumerate(COMPILED_PII_PATTERNS)}
        self.kinds.sort(key=lambda item: order[item[0]])
        try:
            self.paths = [parse_redaction_path(p) for p in redaction.paths]
        except ValueError as exc:
            raise ToolHookDenied(str(exc), rule=redaction.rule) from exc
        self.matched = [False] * len(self.paths)

    def selects(self, path: tuple[str, ...]) -> bool:
        return not self.paths or any(_covers(p, path) for p in self.paths)

    def note(self, path: tuple[str, ...]) -> None:
        for index, pattern in enumerate(self.paths):
            if len(pattern) == len(path) and _covers(pattern, path):
                self.matched[index] = True


_SCALARS = (bool, type(None))


def _mask_leaf(
    value: str, kind: str, pattern: re.Pattern[str], obfuscated: bool
) -> tuple[str, int]:
    """Mask ``kind`` in one string leaf: ``(new value, substitutions)``.

    An obfuscated leaf (one normalisation changes) whose normalised form
    still holds the kind is replaced whole; otherwise matches are replaced in
    place.
    """
    mask = f"[{kind.upper()}_REDACTED]"
    if obfuscated and pattern.search(normalise_text(value)):
        return mask, 1
    return pattern.subn(mask, value)


def _holds(text: str, normalised: str, pattern: re.Pattern[str]) -> bool:
    return bool(pattern.search(text) or pattern.search(normalised))


class _Redactor:
    def __init__(self, redactions: Iterable[RedactArgs]) -> None:
        self.rules = [_Rule(r) for r in redactions]
        self.matches = 0

    def _active(self, path: tuple[str, ...]) -> list[_Rule]:
        return [rule for rule in self.rules if rule.selects(path)]

    def _refuse(self, active: list[_Rule], what: str, path: tuple[str, ...]) -> None:
        where = ".".join(path) or "<arguments>"
        raise ToolHookDenied(
            f"cannot apply the requested redaction to {what} at {where}",
            rule=active[0].rule,
        )

    def copy(self, value: Any, path: tuple[str, ...] = ()) -> Any:
        for rule in self.rules:
            rule.note(path)
        active = self._active(path)
        if isinstance(value, str):
            return self._mask_string(value, active) if active else value
        if isinstance(value, Mapping):
            return {k: self.copy(v, (*path, str(k))) for k, v in value.items()}
        if isinstance(value, list):
            return [self.copy(v, (*path, str(i))) for i, v in enumerate(value)]
        if isinstance(value, tuple):
            return tuple(self.copy(v, (*path, str(i))) for i, v in enumerate(value))
        if isinstance(value, _SCALARS) or not active:
            return value
        if isinstance(value, int | float):
            digits = str(value)
            if any(p.search(digits) for rule in active for _, p in rule.kinds):
                self._refuse(active, "a number matching a requested kind", path)
            return value
        self._refuse(active, f"a {type(value).__name__} value", path)
        return value  # pragma: no cover - _refuse always raises

    def _mask_string(self, original: str, active: list[_Rule]) -> str:
        normalised = normalise_text(original)
        obfuscated = normalised != original
        value = original
        for rule in active:
            for kind, pattern in rule.kinds:
                value, count = _mask_leaf(value, kind, pattern, obfuscated)
                self.matches += count
                if count:
                    rule.hits += count
                elif rule.require_match and _holds(original, normalised, pattern):
                    # An earlier obligation of this call masked it already.
                    rule.hits += 1
        return value

    def finish(self) -> None:
        for rule in self.rules:
            for pattern, matched in zip(rule.paths, rule.matched, strict=True):
                if not matched:
                    raise ToolHookDenied(
                        f"redaction path {'.'.join(pattern)!r} matches nothing "
                        "in the arguments",
                        rule=rule.rule,
                    )
        for rule in self.rules:
            if rule.require_match and rule.hits == 0:
                raise ToolHookDenied(
                    "a pre-hook required argument redaction and nothing in the "
                    "arguments matched it",
                    rule=rule.rule,
                )


def redaction_result(args: Any, redactions: Sequence[RedactArgs]) -> RedactionResult:
    """Mask the requested PII kinds in a copy of ``args``.

    Each string leaf a redaction selects (its ``paths``, every leaf when
    empty) has each named kind replaced by ``[KIND_REDACTED]``, using the
    core's own compiled PII patterns; a leaf that holds the kind only in its
    normalised form is replaced whole (see the module docstring). Containers
    are rebuilt (a mapping becomes a ``dict``), so the caller's object is
    never mutated.

    Args:
        args: The real arguments. Never mutated.
        redactions: The obligations the pre-hooks returned.

    Returns:
        The rewritten copy and the number of substitutions.

    Raises:
        ToolHookDenied: The obligation cannot be honoured, or one with
            ``require_match=True`` matched nothing (see the module docstring
            for every case).
    """
    redactor = _Redactor(redactions)
    rewritten = redactor.copy(args)
    redactor.finish()
    return RedactionResult(rewritten, redactor.matches)


def apply_redactions(args: Any, redactions: Sequence[RedactArgs]) -> Any:
    """Like :func:`redaction_result`, returning only the rewritten arguments."""
    return redaction_result(args, redactions).args


def redaction_changes(args: Any, redactions: Sequence[RedactArgs]) -> tuple[Any, bool]:
    """Like :func:`redaction_result`, returning ``(rewritten, changed)``."""
    result = redaction_result(args, redactions)
    return result.args, result.matches > 0
