"""Helpers of the MCP ``structuredContent`` scan.

Split from :mod:`baselith.core.mcp.client_operations` (module size cap), which
keeps the bounded walk and its two bounds. What lives here is what the walk
does *to a string*: scan it once however often it repeats, and sanitize a
subtree iteratively.

A tabular payload repeats itself. Five thousand rows of five fields hold the
same five keys five thousand times and a handful of distinct statuses; each
occurrence used to be scanned again (6 µs of fixed cost each, 285 ms for the
payload). The scan of a string is a pure function of the string, the source
label and the sanitize policy, all three fixed for one payload, so
:class:`MemoScan` answers a string it has already seen from memory. That is not
a different verdict, and it is deliberately not a *joined-block* shortcut: a
negative lookbehind in the override patterns exempts a benign phrase when the
words before it are such-and-such, and in a block those words could be the end
of the previous field, so a field an attacker controls could exempt the next
one. Each distinct string is scanned alone, as before.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from baselith.core.observability.logging import get_logger

logger = get_logger(__name__)

__all__ = ["MemoScan", "iter_strings", "sanitize_iteratively"]


class MemoScan:
    """``scan_external_content`` that scans each distinct string once.

    Args:
        source: Origin label recorded with any finding.
        sanitize: Force sanitizing on or off; ``None`` defers to the policy.
    """

    def __init__(self, source: str, sanitize: bool | None = None) -> None:
        self.source = source
        self._kw: dict[str, Any] = {"source": source}
        if sanitize is not None:
            self._kw["sanitize"] = sanitize
        self._seen: dict[str, str] = {}

    def __call__(self, text: str) -> str:
        """The scanned (and, under the policy, sanitized) ``text``."""
        known = self._seen.get(text)
        if known is None:
            from baselith.core.guardrails import scan_external_content

            known = self._seen[text] = scan_external_content(text, **self._kw)
        return known


def iter_strings(value: Any) -> Iterator[str]:
    """Yield every string leaf and string key of *value*, iteratively."""
    stack: list[Any] = [value]
    while stack:
        node = stack.pop()
        if isinstance(node, str):
            yield node
        elif isinstance(node, dict):
            for key, item in node.items():
                if isinstance(key, str):
                    yield key
                stack.append(item)
        elif isinstance(node, (list, tuple)):
            stack.extend(node)


def scan_key(
    key: Any,
    original: dict[Any, Any],
    out: dict[Any, Any],
    suffixes: dict[str, int],
    scan: MemoScan,
) -> Any:
    """Scan one object key; disambiguate when the sanitized one collides.

    Sanitizing can map two distinct keys to the same text (``"a​"`` and
    ``"a"``); writing both under one key would silently drop a value. Keeping
    the *original* key instead would hand the flagged, unsanitized text to the
    model — an attacker could force exactly that by sending the clean twin of
    a poisoned key. So the sanitized key gets a numbered suffix that is free
    in both the input and the output built so far: no value is lost and no
    unsanitized key ever leaves. ``suffixes`` (one dict per object) remembers
    the next number to try for each sanitized key, so many colliding keys
    cost linear, not quadratic, work.
    """
    if not isinstance(key, str):
        return key
    scanned = scan(key)
    if scanned == key or (scanned not in original and scanned not in out):
        return scanned
    logger.warning("mcp_structured_key_sanitize_collision source=%s", scan.source)
    n = suffixes.get(scanned, 2)
    while f"{scanned} ({n})" in original or f"{scanned} ({n})" in out:
        n += 1
    suffixes[scanned] = n + 1
    return f"{scanned} ({n})"


def sanitize_iteratively(value: Any, source: str) -> Any:
    """Copy *value* with every string leaf and key sanitized; no recursion.

    Container types are preserved (a tuple stays a tuple), so the payload's
    shape never changes however deep it is. Only flagged strings change.
    """
    scan = MemoScan(source, sanitize=True)

    def fresh(node: Any) -> Any:
        if isinstance(node, str):
            return scan(node)
        if isinstance(node, dict):
            return {}
        if isinstance(node, (list, tuple)):
            return []
        return node

    root = fresh(value)
    # (source container, its copy); tuples are filled as lists, frozen below.
    stack: list[tuple[Any, Any]] = []
    tuples: list[tuple[Any, Any, list[Any]]] = []  # (holder, slot, list)
    if isinstance(value, (dict, list, tuple)):
        stack.append((value, root))
    while stack:
        src, dst = stack.pop()
        suffixes: dict[str, int] = {}
        items = (
            ((scan_key(k, src, dst, suffixes, scan), v) for k, v in src.items())
            if isinstance(src, dict)
            else enumerate(src)
        )
        for slot, item in items:
            copy = fresh(item)
            if isinstance(dst, dict):
                dst[slot] = copy
            else:
                dst.append(copy)
            if isinstance(item, (dict, list, tuple)):
                stack.append((item, copy))
                if isinstance(item, tuple):
                    tuples.append((dst, slot, copy))
    # Children were recorded after their parents: freeze innermost first.
    for holder, slot, lst in reversed(tuples):
        holder[slot] = tuple(lst)
    return tuple(root) if isinstance(value, tuple) else root


def scan_subtree_as_block(value: Any, source: str) -> Any:
    """Scan an over-bound subtree without recursion; never change its shape.

    Detection always runs, once, over the subtree's strings joined into one
    block. Only when that scan changed the block — it was flagged *and* the
    ``BASELITH_SANITIZE_EXTERNAL_CONTENT`` policy sanitizes — is the subtree
    copied with each flagged string leaf (and key) sanitized in place, via an
    explicit stack. Log-only mode keeps the original value byte for byte.
    """
    from baselith.core.guardrails import scan_external_content

    block = "\n".join(iter_strings(value))
    if scan_external_content(block, source=source) == block:
        return value
    return sanitize_iteratively(value, source)
