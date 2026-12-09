"""What a reviewer reads of a call's arguments on an approval request.

A durable approval binds the SHA-256 of the **whole** arguments and shows a
preview of them, so whatever the preview hides is something the reviewer
approves unseen. The preview is therefore built to be read, and to say so when
it is not the whole truth:

* **Masked per leaf, by name, never over serialised JSON.** Each string is
  masked on its own (the pass of :mod:`baselith.core.orchestration.hook_redaction`),
  and a value is blanked by the name it sits under: ``password``, ``api_key``,
  ``authorization``, ``key``, ``pin``, ``session_id``… hide their string
  whatever it holds, a mapping or a list under one of them is blanked whole, and
  their siblings stay readable. Running that pass over the serialised text
  instead read ``{"code": ...}`` as an OAuth ``code`` pair and blanked the very
  source a reviewer is asked to let run.
* **Only the bare name ``code`` is judged by what it holds.** A field named
  exactly ``code`` is source text as often as it is a verification code: its
  string is blanked when it looks like a credential (a short one-word code, a
  long unbroken token) and shown otherwise. Credentials assigned *inside* that
  text are still masked. The preview therefore shows no more than the one it
  replaced, except for that source text and for bare numbers (``{"pin": 4}``,
  ``token_count``).
* **Every cut is announced.** A string longer than its share keeps its head and
  its tail and says how much sits between them
  (``head…[128 of 340 chars omitted]…tail``); a container that is cut says how
  many fields or items are not shown. The share is the largest one for which
  the whole preview still fits :data:`MAX_PREVIEW_CHARS`, so a few long benign
  fields can no longer push a recipient or a URL out of view.

The digest is not computed here: it is taken over the real arguments by the
caller, and building a preview neither changes nor replaces it.
"""

from __future__ import annotations

import itertools
import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final

from baselith.core.observability.logging import get_logger
from baselith.core.orchestration.approval_preview_names import (
    DIGITS,
    PLAIN,
    ArgName,
    classify_key,
    code_looks_like_credential,
)

logger = get_logger(__name__)

__all__ = [
    "MAX_PREVIEW_CHARS",
    "args_preview",
    "compose_preview",
    "cut_with_marker",
]

#: Characters of the redacted argument preview kept on a pending request.
MAX_PREVIEW_CHARS: Final = 1000

_MASK: Final = "[REDACTED]"
#: Strings shorter than the share plus this are shown whole: a marker costs
#: about this much, so cutting less than that hides more than it saves.
_SLACK: Final = 24
#: Longest string examined whole; a longer one is masked as head and tail.
_LEAF_PROCESS: Final = 8192
#: Characters of strings examined in one preview; beyond it a string is only
#: counted, never read.
_TOTAL_PROCESS: Final = 65_536
#: Values visited in one preview.
_MAX_NODES: Final = 2000
#: Deepest nesting shown.
_MAX_DEPTH: Final = 6
#: Entries read from one mapping or sequence.
_MAX_READ: Final = 200
#: Entries of one container shown before the share of each string shrinks.
_MAX_ENTRIES: Final = 50
#: Container sizes tried, in turn, when even strings cut to nothing leave the
#: text too long.
_ENTRY_LADDER: Final = (24, 12, 6, 3, 1)
#: Longest preview this builder produces (a long string's masked head and tail
#: are this many characters wide).
_MAX_LIMIT: Final = _LEAF_PROCESS // 2
#: Longest key shown.
_MAX_KEY_CHARS: Final = 64

# --- the tree ----------------------------------------------------------------


class _Budget:
    """What one preview may still examine."""

    __slots__ = ("chars", "nodes")

    def __init__(self) -> None:
        self.nodes = 0
        self.chars = 0


@dataclass(frozen=True, slots=True)
class _Text:
    """A masked string: whole, or the masked head and tail of a long one."""

    head: str
    tail: str = ""
    total: int = 0  # characters the original had (long or unread texts)
    long: bool = False
    read: bool = True

    def shown(self, cap: int) -> str:
        """The text with at most ``cap`` characters of content, cuts announced."""
        if not self.read:
            return f"[{self.total} chars omitted]"
        n = self.total if self.long else len(self.head)
        if not self.long and n <= cap + _SLACK:
            return self.head
        if cap <= 0:
            return f"[{n} chars omitted]"
        head_n = (cap + 1) // 2
        tail_n = cap - head_n
        source = self.tail if self.long else self.head
        tail = source[max(len(source) - tail_n, 0) :] if tail_n else ""
        return (
            f"{self.head[:head_n]}…[{n - head_n - tail_n} of {n} chars omitted]…{tail}"
        )


@dataclass(frozen=True, slots=True)
class _Map:
    entries: list[tuple[str, Any]]
    dropped: int = 0


@dataclass(frozen=True, slots=True)
class _Seq:
    items: list[Any]
    dropped: int = 0


_BLANK: Final = _Text(_MASK)
_NOTE_DEPTH: Final = _Text("[nested value omitted]")
_NOTE_MORE: Final = _Text("[more omitted]")


def _safe_repr(value: Any) -> str:
    try:
        return repr(value)[:_LEAF_PROCESS]
    except Exception:  # silent-ok: a hostile __repr__ must not fail the gate
        return f"<{type(value).__name__}>"


def _leaf(text: str, budget: _Budget) -> _Text:
    """``text`` masked, bounded by what this preview may still read."""
    from baselith.core.orchestration.hook_redaction import mask_view_text

    n = len(text)
    budget.chars += min(n, _LEAF_PROCESS)
    if budget.chars > _TOTAL_PROCESS:
        return _Text("", total=n, read=False)
    if n <= _LEAF_PROCESS:
        return _Text(mask_view_text(text), total=n)
    half = _LEAF_PROCESS // 2
    return _Text(
        mask_view_text(text[:half]),
        mask_view_text(text[-half:]),
        total=n,
        long=True,
    )


def _key_text(key: Any) -> str:
    from baselith.core.orchestration.hook_redaction import mask_view_text

    text = mask_view_text((key if isinstance(key, str) else str(key))[:2048])
    if len(text) > _MAX_KEY_CHARS:
        return f"{text[:40]}…{text[-16:]}"
    return text


def _number_is_readable(value: Any, name: ArgName) -> bool:
    """Whether a bare number or boolean under a credential name is not a secret."""
    if not name.numbers or not isinstance(value, int | float):
        return False
    if isinstance(value, bool | float):
        return True
    return value.bit_length() <= 64 and not (
        name.digits and DIGITS.fullmatch(str(abs(value)))
    )


def _scalar(value: Any, name: ArgName, budget: _Budget) -> Any:
    if name.hard:
        return value if _number_is_readable(value, name) else _BLANK
    if isinstance(value, str):
        text = value
    elif value is None or isinstance(value, bool | float):
        return value
    elif isinstance(value, int):
        if value.bit_length() > 64:
            text = f"<int of {value.bit_length()} bits>"
        elif name.digits and DIGITS.fullmatch(str(abs(value))):
            return _BLANK
        else:
            return value
    else:
        text = _safe_repr(value)
    if name.soft and code_looks_like_credential(text):
        return _BLANK
    return _leaf(text, budget)


def _node(value: Any, depth: int, name: ArgName, budget: _Budget) -> Any:
    budget.nodes += 1
    if budget.nodes > _MAX_NODES:
        return _NOTE_MORE
    if isinstance(value, Mapping | list | tuple | set | frozenset):
        if name.hard:
            return _BLANK
        if depth >= _MAX_DEPTH:
            return _NOTE_DEPTH
        if isinstance(value, Mapping):
            return _map(value, depth, budget)
        items = list(itertools.islice(value, _MAX_READ))
        if isinstance(value, set | frozenset):
            items.sort(key=_safe_repr)
        return _Seq(
            [_node(v, depth + 1, name, budget) for v in items],
            len(value) - len(items),
        )
    return _scalar(value, name, budget)


def _map(value: Mapping[Any, Any], depth: int, budget: _Budget) -> _Map:
    read = list(itertools.islice(value.items(), _MAX_READ))
    shown: dict[str, Any] = {}
    for key, child in read:
        text = _key_text(key)
        label, n = text, 1
        while label in shown:  # keys that collide after masking are not merged
            n += 1
            label = f"{text}#{n}"
        original = key if isinstance(key, str) else str(key)
        shown[label] = _node(child, depth + 1, classify_key(original), budget)
    return _Map(sorted(shown.items()), len(value) - len(read))


def _render(node: Any, cap: int, limit: int) -> Any:
    if isinstance(node, _Text):
        return node.shown(cap)
    if isinstance(node, _Map):
        out = {k: _render(v, cap, limit) for k, v in node.entries[:limit]}
        dropped = node.dropped + max(0, len(node.entries) - limit)
        if dropped:
            out["…"] = f"[+{dropped} more fields]"
        return out
    if isinstance(node, _Seq):
        items = [_render(v, cap, limit) for v in node.items[:limit]]
        dropped = node.dropped + max(0, len(node.items) - limit)
        if dropped:
            items.append(f"[+{dropped} more items]")
        return items
    return node


def _dump(node: Any, cap: int, limit: int) -> str:
    return json.dumps(
        _render(node, cap, limit),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )


def _widest(root: Any, limit: int, entries: int) -> str | None:
    """The preview with the largest per-string share that fits, or ``None``."""
    best: str | None = None
    lo, hi = 0, limit
    while lo <= hi:
        mid = (lo + hi) // 2
        text = _dump(root, mid, entries)
        if len(text) <= limit:
            best, lo = text, mid + 1
        else:
            hi = mid - 1
    return best


def _fit(root: Any, limit: int) -> str | None:
    """The fullest preview that fits ``limit``: wide strings, then fewer entries."""
    for entries in (_MAX_ENTRIES, *_ENTRY_LADDER):
        text = _widest(root, limit, entries)
        if text is not None:
            return text
    return None


#: What the lead of a stored preview keeps at least.
_LEAD_FLOOR: Final = 96


def cut_with_marker(text: str, limit: int) -> str:
    """``text`` cut to ``limit`` characters, head and tail kept, the cut announced.

    Args:
        text: The text.
        limit: Longest result (marker included).

    Returns:
        ``text`` itself when it fits, else ``head…[N chars omitted]…tail``.
    """
    n = len(text)
    if n <= limit:
        return text
    reserve = len(f"…[{n} chars omitted]…")
    keep = limit - reserve
    if keep <= 0:
        return text[: max(limit, 0)]
    head_n = (keep + 1) // 2
    tail_n = keep - head_n
    omitted = n - head_n - tail_n
    tail = text[n - tail_n :] if tail_n else ""
    return f"{text[:head_n]}…[{omitted} chars omitted]…{tail}"


def compose_preview(who: str, reason: str, arguments: str | None) -> str:
    """The stored preview: ``[who] reason | arguments`` within the cap.

    The arguments are what the reviewer approves, so the lead (who asks, why)
    gives way first: it is cut to what the arguments leave, down to a floor,
    and only past that is the arguments' own text cut, visibly.

    Args:
        who: The requester phrase, or empty.
        reason: The reason line, or empty.
        arguments: The argument preview, or ``None``.

    Returns:
        A text of at most :data:`MAX_PREVIEW_CHARS` characters.
    """
    lead = " ".join(part for part in (who, reason) if part)
    if not arguments:
        return cut_with_marker(lead, MAX_PREVIEW_CHARS)
    if not lead:
        return cut_with_marker(arguments, MAX_PREVIEW_CHARS)
    sep = " | " if reason else " "
    room = MAX_PREVIEW_CHARS - len(arguments) - len(sep)
    if room < _LEAD_FLOOR:
        room = _LEAD_FLOOR
        arguments = cut_with_marker(arguments, MAX_PREVIEW_CHARS - room - len(sep))
    return f"{cut_with_marker(lead, room)}{sep}{arguments}"


def args_preview(args: Any, *, limit: int = MAX_PREVIEW_CHARS) -> str | None:
    """What the reviewer is shown of a call's arguments: masked, bounded, honest.

    The digest identifies the call; a hash alone asks the reviewer to approve
    something they cannot read. See the module docstring for what is masked and
    how a cut is announced.

    Args:
        args: The call's arguments (the ones it will run with).
        limit: Longest result in characters.

    Returns:
        Compact JSON text of at most ``limit`` characters, or ``None`` when the
        call has no arguments.
    """
    if args is None:
        return None
    limit = min(limit, _MAX_LIMIT)
    try:
        text = _fit(_node(args, 0, PLAIN, _Budget()), limit)
    except Exception:  # silent-ok: an unpreviewable shape must not fail the gate
        logger.debug("approval_preview_failed", exc_info=True)
        return "[preview unavailable]"
    return text if text is not None else cut_with_marker(_safe_repr(args), limit)
