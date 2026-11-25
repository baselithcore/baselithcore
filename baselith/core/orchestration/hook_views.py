"""The redacted, bounded views a granted tool hook reads.

A hook never receives the raw arguments or the raw observation: they may hold
credentials and personal data, and the hook is plugin code. What a granted hook
gets is a *view*, built with the strict masking pass of
:mod:`baselith.core.orchestration.hook_redaction` (not the log pipeline's):

- :func:`build_args_view` — the arguments masked (credential-like keys blank
  their value, credential shapes inside strings and keys are masked), bounded
  and deep-frozen, so a hook can neither mutate the call through it nor smuggle
  a mutable object back. Scalars are copied to their exact built-in type.
- :func:`build_result_view` — the observation as bounded, masked text.

A view must say when it is not the whole truth: the ``*_status`` builders also
return ``complete``, False whenever anything was cut, dropped, blanked
wholesale, depth-limited or left out by a budget. Keys that collide after
masking or cutting are never merged; the later one gets a ``#2`` (``#3``…)
suffix. A total size budget (:data:`MAX_VIEW_TOTAL_CHARS`) and a node budget
(:data:`MAX_VIEW_NODES`) bound the work per view, so a hostile argument cannot
hold the event loop: exceeding either marks the view incomplete.

Building a view never raises into the caller: on any failure the view is
``None`` (the hook then sees what an ungranted hook sees) and a debug line is
logged. Redacting the *real* arguments for a :class:`RedactArgs` obligation
lives in :mod:`baselith.core.orchestration.hook_redact_apply` and is
re-exported here.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from types import MappingProxyType
from typing import Any, Final

from baselith.core.observability.logging import get_logger
from baselith.core.orchestration.hook_redact_apply import (
    RedactionResult,
    apply_redactions,
    redaction_changes,
    redaction_result,
)
from baselith.core.orchestration.hook_redaction import key_is_sensitive, mask_view_text

logger = get_logger(__name__)

__all__ = [
    "MAX_RESULT_VIEW_CHARS",
    "MAX_VIEW_DEPTH",
    "MAX_VIEW_ITEMS",
    "MAX_VIEW_KEY_CHARS",
    "MAX_VIEW_NODES",
    "MAX_VIEW_STRING_CHARS",
    "MAX_VIEW_TOTAL_CHARS",
    "RedactionResult",
    "apply_redactions",
    "args_digest",
    "build_args_view",
    "build_args_view_status",
    "build_result_view",
    "build_result_view_status",
    "redaction_changes",
    "redaction_result",
]

#: Longest string value kept in an argument view (characters).
MAX_VIEW_STRING_CHARS: Final = 8192
#: Longest mapping key kept (characters); longer keys are cut before masking.
MAX_VIEW_KEY_CHARS: Final = 1024
#: Deepest nesting kept in an argument view; deeper values become a marker.
MAX_VIEW_DEPTH: Final = 8
#: Most entries kept from any one mapping, sequence or set of a view.
MAX_VIEW_ITEMS: Final = 200
#: Most values (containers and leaves) visited for one view.
MAX_VIEW_NODES: Final = 10_000
#: Total characters of keys and strings one view may process.
MAX_VIEW_TOTAL_CHARS: Final = 131_072
#: Longest result view (characters).
MAX_RESULT_VIEW_CHARS: Final = 32768

_MASK: Final = "[REDACTED]"
_DEPTH_MARKER: Final = "<max depth>"
_BUDGET_MARKER: Final = "<over budget>"
#: Text is pre-cut at this multiple of its final limit before it is masked.
_PRECUT_FACTOR: Final = 4
#: A token straddling a pre-cut is dropped when it is at most this long (an
#: e-mail cut inside its domain no longer looks like one); a longer token is
#: kept cut.
_MAX_STRADDLE: Final = 256
_LAST_SPACE = re.compile(r"\s(?=\S*\Z)")


def args_digest(args: Any) -> str:
    """SHA-256 hex over the canonicalised arguments — never the raw values.

    Args:
        args: The call's arguments.

    Returns:
        The digest the audit trail and the approval binding record.
    """
    canonical = json.dumps(args, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _precut(text: str, limit: int) -> tuple[str, bool]:
    """``text`` cut well past ``limit`` (dropping a straddling token); was it cut?"""
    ceiling = limit * _PRECUT_FACTOR
    if len(text) <= ceiling:
        return text, False
    head = text[:ceiling]
    tail = head[-(_MAX_STRADDLE + 1) :]
    match = _LAST_SPACE.search(tail)
    if match is not None:
        head = head[: len(head) - len(tail) + match.start()]
    return head, True


def _exact_scalar(value: Any) -> Any:
    """A subclassed ``str``/``int``/``float`` copied to the exact built-in."""
    kind = type(value)
    if kind is str or kind is int or kind is float or kind is bool or value is None:
        return value
    if isinstance(value, str):
        return str.__str__(value)
    if isinstance(value, bool):
        return bool(value)
    if isinstance(value, int):
        return int.__int__(value)
    return float.__float__(value)


class _Builder:
    """One view's walk: masks, bounds and freezes, and tracks completeness."""

    def __init__(self) -> None:
        self.remaining = MAX_VIEW_TOTAL_CHARS
        self.nodes = 0
        self.complete = True

    def text(self, value: str, limit: int) -> str:
        if self.remaining <= 0:
            self.complete = False
            return _BUDGET_MARKER
        cap = min(limit, self.remaining)
        raw, cut = _precut(value, cap)
        masked = mask_view_text(raw)
        out = masked[:cap]
        if cut or len(masked) > cap:
            self.complete = False
        self.remaining -= max(len(raw), len(out))
        return out

    def _key(self, key: Any) -> Any:
        if isinstance(key, str):
            return self.text(key, MAX_VIEW_KEY_CHARS)
        if key is None or isinstance(key, int | float):
            return _exact_scalar(key)
        self.complete = False
        return f"<{type(key).__name__[:64]}>"

    @staticmethod
    def _unique(out: dict[Any, Any], key: Any) -> Any:
        if key not in out:
            return key
        suffix = 2
        while f"{key}#{suffix}" in out:
            suffix += 1
        return f"{key}#{suffix}"

    def value(self, value: Any, depth: int) -> Any:
        self.nodes += 1
        if self.nodes > MAX_VIEW_NODES:
            self.complete = False
            return _BUDGET_MARKER
        if value is None or isinstance(value, bool | int | float):
            return _exact_scalar(value)
        if isinstance(value, str):
            return self.text(value, MAX_VIEW_STRING_CHARS)
        if not isinstance(value, Mapping | list | tuple | set | frozenset):
            self.complete = False
            return f"<{type(value).__name__[:64]}>"
        if depth >= MAX_VIEW_DEPTH:
            self.complete = False
            return _DEPTH_MARKER
        if isinstance(value, Mapping):
            return self._mapping(value, depth)
        if isinstance(value, list | tuple):
            if len(value) > MAX_VIEW_ITEMS:
                self.complete = False
            return tuple(self.value(item, depth + 1) for item in value[:MAX_VIEW_ITEMS])
        return self._set(value, depth)

    def _mapping(
        self, value: Mapping[Any, Any], depth: int
    ) -> MappingProxyType[Any, Any]:
        out: dict[Any, Any] = {}
        for index, (key, item) in enumerate(value.items()):
            if index >= MAX_VIEW_ITEMS or self.nodes >= MAX_VIEW_NODES:
                self.complete = False
                break
            # Judged on the key as written (cut first: a 20 MB key must not be
            # word-split whole), then the key is masked like any text.
            sensitive = isinstance(key, str) and key_is_sensitive(
                key[:MAX_VIEW_KEY_CHARS]
            )
            name = self._unique(out, self._key(key))
            if sensitive:
                self.complete = False
                out[name] = _MASK
            else:
                out[name] = self.value(item, depth + 1)
        return MappingProxyType(out)

    def _set(self, value: set[Any] | frozenset[Any], depth: int) -> frozenset[Any]:
        items = []
        for index, item in enumerate(value):
            if index >= MAX_VIEW_ITEMS:
                self.complete = False
                break
            items.append(self.value(item, depth + 1))
        frozen = frozenset(items)
        if len(frozen) < len(items):  # two members masked to the same text
            self.complete = False
        return frozen


def build_args_view_status(args: Any) -> tuple[Mapping[str, Any] | None, bool | None]:
    """The argument view and whether it is the whole truth.

    Args:
        args: The real arguments. A non-mapping is wrapped as
            ``{"value": args}``. Never mutated.

    Returns:
        ``(view, complete)``; ``(None, None)`` when ``args`` is ``None`` or
        the view could not be built.
    """
    if args is None:
        return None, None
    try:
        builder = _Builder()
        root = args if isinstance(args, Mapping) else {"value": args}
        view = builder.value(root, 0)
        if not isinstance(view, Mapping):
            return None, None
        return view, builder.complete
    except Exception:
        logger.debug("tool_hook_args_view_failed", exc_info=True)
        return None, None


def build_args_view(args: Any) -> Mapping[str, Any] | None:
    """The masked, bounded, deep-frozen view of a call's arguments.

    Nested mappings are ``MappingProxyType``, sequences ``tuple``, sets
    ``frozenset``. See :func:`build_args_view_status` for completeness.

    Args:
        args: The real arguments. Never mutated.

    Returns:
        The view, or ``None``.
    """
    return build_args_view_status(args)[0]


def _jsonable(value: Any) -> Any:
    if isinstance(value, MappingProxyType):
        return dict(value)
    if isinstance(value, frozenset):
        return sorted(map(str, value))
    return str(value)


def build_result_view_status(result: Any) -> tuple[str | None, bool | None]:
    """The masked, bounded text of a tool's observation, and its completeness.

    A structured result goes through the argument walk first (credential-like
    keys blank their value), is serialised, then masked again as text; a
    string is masked as text; anything else is serialised with ``str`` and is
    never reported complete (its text is a rendering, not the value).

    Args:
        result: What the tool produced. Never mutated.

    Returns:
        ``(view, complete)``; ``(None, None)`` when ``result`` is ``None`` or
        the view could not be built.
    """
    if result is None:
        return None, None
    try:
        complete = True
        if isinstance(result, str):
            text = result
        elif isinstance(result, bytes | bytearray):
            text = bytes(result[: MAX_RESULT_VIEW_CHARS * _PRECUT_FACTOR]).decode(
                "utf-8", "replace"
            )
            complete = len(result) <= MAX_RESULT_VIEW_CHARS * _PRECUT_FACTOR
        elif isinstance(result, dict | list | tuple):
            builder = _Builder()
            walked = builder.value(result, 0)
            complete = builder.complete
            text = json.dumps(walked, default=_jsonable, ensure_ascii=False)
        else:
            text = json.dumps(result, default=str, ensure_ascii=False)
            complete = False
        raw, cut = _precut(text, MAX_RESULT_VIEW_CHARS)
        masked = mask_view_text(raw)
        if cut or len(masked) > MAX_RESULT_VIEW_CHARS:
            complete = False
        return masked[:MAX_RESULT_VIEW_CHARS], complete
    except Exception:
        logger.debug("tool_hook_result_view_failed", exc_info=True)
        return None, None


def build_result_view(result: Any) -> str | None:
    """The masked, bounded text of a tool's observation (see the ``_status`` form).

    Args:
        result: What the tool produced. Never mutated.

    Returns:
        The view, or ``None``.
    """
    return build_result_view_status(result)[0]
