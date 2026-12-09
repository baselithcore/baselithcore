"""An allowlist for the ``inputSchema`` an MCP server writes for a tool.

The schema is handed to a model as the tool's parameters, so every string in it is
text the server chose for the model to read, not only the ``description`` fields
a denylist remembers: a ``pattern``, a ``format``, a property name, an ``x-*``
extension, an unknown keyword. This walk keeps what a parameter schema needs and
drops the rest:

* **keywords**: only those in :data:`_KEYWORDS` (the conditional ``if``/``then``/
  ``else``, ``dependentRequired``, ``dependentSchemas`` and ``propertyNames`` are
  among them). An unknown keyword, an ``x-*`` extension, ``patternProperties``
  (its keys are free text), ``$comment``, ``$id`` and ``$schema`` are dropped, and
  the drop is counted in the log, not named;
* **strings**: prose (``description``, ``title``, ``enum`` and ``examples``
  items, string ``default`` and ``const``) is cleaned like a tool description and
  cut to :data:`PROSE_CHARS`; ``format`` must be a well-known one; ``pattern``
  must be short, compile, carry no instruction and no nested quantifier; ``$ref``
  must be a local pointer; ``type`` must name a JSON type;
* **names**: a property name is a short printable label the servers really use
  (``$filter``, ``filter[status]``, ``Content Type``; see
  :mod:`baselith.core.mcp.schema_names`); the property and its ``required`` entry
  go when it is not, and one WARNING names the server and tool (never the name);
* **size**: at most :data:`MAX_DEPTH` levels, :data:`MAX_NODES` nodes,
  :data:`MAX_PROPERTIES` properties per object, :data:`MAX_ENUM` enum values and
  :data:`MAX_BRANCHES` branches per combinator, and the cleaned schema, as JSON,
  at most :data:`MAX_SCHEMA_BYTES`. Past a limit the rest is dropped. A schema
  over the byte budget is **cut to fit, never blanked**: the walk is repeated with
  tighter caps on prose, enum values and examples, and what is still too big keeps
  ``type: object`` and the root properties that fit, in order, required ones first
  (:mod:`baselith.core.mcp.schema_fit`); a WARNING says so.

The shape that is kept is the one a validator needs, so a server that never
sends anything outside the allowlist sees its schema pass through unchanged.
"""

from __future__ import annotations

import itertools
import math
import re
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Final

from baselith.core.mcp.schema_fit import fit_properties, schema_size
from baselith.core.mcp.schema_names import NAME_CHARS, valid_name
from baselith.core.observability.logging import get_logger

logger = get_logger(__name__)

__all__ = [
    "MAX_DEPTH",
    "MAX_NODES",
    "MAX_PROPERTIES",
    "MAX_SCHEMA_BYTES",
    "NAME_CHARS",
    "PROSE_CHARS",
    "clean_input_schema",
    "clean_prose",
]

MAX_DEPTH: Final = 8
MAX_NODES: Final = 2000
MAX_PROPERTIES: Final = 64
MAX_ENUM: Final = 100
MAX_BRANCHES: Final = 16
MAX_EXAMPLES: Final = 5
MAX_SCHEMA_BYTES: Final = 32_768
PROSE_CHARS: Final = 500
PATTERN_CHARS: Final = 200
#: Characters a prose value is read from before it is cut (what a cleaner scans).
_PROSE_READ_FACTOR: Final = 2
#: Entries of a ``properties`` map looked at: a hostile map is not walked to its end.
_EXAMINED: Final = MAX_PROPERTIES * 4


@dataclass(frozen=True)
class _Limits:
    """How much of a schema's text one cleaning keeps (tighter when over budget)."""

    prose: int  #: ``description`` / ``title`` characters; 0 drops them
    value: int  #: characters of a string ``enum`` / ``const`` / ``default`` value
    enum: int  #: ``enum`` values
    data: bool  #: keep ``default`` and ``examples``
    patterns: bool  #: keep ``pattern``


#: The first level is the normal one; each next is used only while the cleaned
#: schema is still over :data:`MAX_SCHEMA_BYTES`.
_LEVELS: Final = (
    _Limits(PROSE_CHARS, PROSE_CHARS, MAX_ENUM, data=True, patterns=True),
    _Limits(200, 100, 50, data=True, patterns=True),
    _Limits(80, 40, 20, data=False, patterns=True),
    _Limits(0, 24, 10, data=False, patterns=False),
)

_TYPES: Final = frozenset(
    {"string", "number", "integer", "boolean", "array", "object", "null"}
)
_FORMATS: Final = frozenset(
    {
        "date-time", "date", "time", "duration", "email", "hostname", "ipv4",
        "ipv6", "uri", "uri-reference", "uuid", "regex", "json-pointer", "int32",
        "int64", "float", "double", "binary", "byte",
    }
)  # fmt: skip
_REF: Final = re.compile(r"#(?:/[A-Za-z0-9_.~%$\-]{1,64}){0,8}")
#: A group with a quantifier inside that is itself repeated, the shape of
#: ``(a+)+``: it can take a validator exponential time on an input that nearly
#: matches. Conservative: ``(\.[a-z]+)*`` is safe and is dropped too, which costs
#: a hint to the model, never a constraint (the server validates its own input).
_NESTED_QUANTIFIER: Final = re.compile(r"\([^)]*[+*}][^)]*\)[+*{]")
_SENTINEL: Final = object()


def clean_prose(text: str, source: str, limit: int = 2000) -> str:
    """Server-written text made safe to show a model.

    Control and format characters (bidi overrides, zero-width, NULs) are
    dropped, the text is scanned and sanitised as untrusted external content,
    and the result is cut to *limit* characters.
    """
    from baselith.core.guardrails import scan_external_content

    printable = "".join(
        ch
        for ch in text
        if ch in "\n\t" or unicodedata.category(ch) not in {"Cc", "Cf", "Cs", "Co"}
    )
    cleaned = scan_external_content(
        printable[: limit * _PROSE_READ_FACTOR], source=source, sanitize=True
    )
    return cleaned[:limit]


class _Walk:
    """One cleaning of one schema: the node budget and what was dropped."""

    def __init__(self, source: str, limits: _Limits = _LEVELS[0]) -> None:
        self.source = source
        self.limits = limits
        self.nodes = MAX_NODES
        self.dropped = 0
        #: ``required`` entries that did not survive (the model is told less than
        #: the server declared, and that is logged).
        self.lost_required = 0

    def take(self) -> bool:
        self.nodes -= 1
        return self.nodes >= 0

    def drop(self) -> Any:
        self.dropped += 1
        return _SENTINEL

    # --- values -----------------------------------------------------------

    def prose(self, value: Any, limit: int | None = None) -> Any:
        limit = self.limits.value if limit is None else limit
        if not isinstance(value, str) or limit <= 0:
            return self.drop()
        return clean_prose(value, self.source, limit)

    def scalar(self, value: Any) -> Any:
        """A JSON scalar; a string is prose."""
        if isinstance(value, str):
            return self.prose(value)
        if value is None or isinstance(value, bool):
            return value
        if isinstance(value, (int, float)) and math.isfinite(value):
            return value
        return self.drop()

    def data(self, value: Any, depth: int = 0) -> Any:
        """A JSON value kept as data (``default``, ``const``, ``examples``)."""
        if isinstance(value, list):
            if depth >= 3 or not self.take():
                return self.drop()
            items = [self.data(v, depth + 1) for v in value[:20]]
            return [v for v in items if v is not _SENTINEL]
        if isinstance(value, dict):
            if depth >= 3 or not self.take():
                return self.drop()
            out: dict[str, Any] = {}
            for key, item in list(value.items())[:20]:
                cleaned = self.data(item, depth + 1)
                if valid_name(key) and cleaned is not _SENTINEL:
                    out[key] = cleaned
            return out
        return self.scalar(value)

    # --- schemas ----------------------------------------------------------

    def schema(self, node: Any, depth: int) -> Any:
        if isinstance(node, bool):
            return node
        if not isinstance(node, dict) or depth > MAX_DEPTH or not self.take():
            return self.drop()
        out: dict[str, Any] = {}
        for key, value in node.items():
            handler = _KEYWORDS.get(key) if isinstance(key, str) else None
            if handler is None:
                self.dropped += 1
                continue
            cleaned = handler(self, value, depth)
            if cleaned is not _SENTINEL:
                out[key] = cleaned
        required = out.get("required")
        properties = out.get("properties")
        if isinstance(required, list) and isinstance(properties, dict):
            out["required"] = [name for name in required if name in properties]
            self.lost_required += len(required) - len(out["required"])
        return out

    def properties(self, value: Any, depth: int) -> Any:
        if not isinstance(value, dict):
            return self.drop()
        out: dict[str, Any] = {}
        self.dropped += max(0, len(value) - _EXAMINED)
        for name, sub in itertools.islice(value.items(), _EXAMINED):
            if len(out) >= MAX_PROPERTIES:
                self.dropped += 1
                break
            if not valid_name(name):
                self.dropped += 1
                continue
            cleaned = self.schema(sub, depth + 1)
            if cleaned is not _SENTINEL:
                out[name] = cleaned
        return out

    def definitions(self, value: Any, depth: int) -> Any:
        if not isinstance(value, dict):
            return self.drop()
        out: dict[str, Any] = {}
        for name, sub in list(value.items())[: MAX_PROPERTIES // 2]:
            cleaned = self.schema(sub, depth + 1) if valid_name(name) else _SENTINEL
            if cleaned is not _SENTINEL:
                out[name] = cleaned
        return out

    def branches(self, value: Any, depth: int) -> Any:
        if not isinstance(value, list):
            return self.drop()
        cleaned = [self.schema(v, depth + 1) for v in value[:MAX_BRANCHES]]
        return [c for c in cleaned if c is not _SENTINEL]

    def items(self, value: Any, depth: int) -> Any:
        if isinstance(value, list):
            return self.branches(value, depth)
        return self.schema(value, depth + 1)

    def nested(self, value: Any, depth: int) -> Any:
        return self.schema(value, depth + 1)

    def type_(self, value: Any, _depth: int) -> Any:
        if isinstance(value, str) and value in _TYPES:
            return value
        if isinstance(value, list):
            kept = [
                t for t in dict.fromkeys(value) if isinstance(t, str) and t in _TYPES
            ]
            return kept or self.drop()
        return self.drop()

    def required(self, value: Any, _depth: int) -> Any:
        if not isinstance(value, list):
            return self.drop()
        kept = [n for n in value[:MAX_PROPERTIES] if valid_name(n)]
        self.lost_required += len(value) - len(kept)
        return kept

    def dependent_required(self, value: Any, _depth: int) -> Any:
        """``{name: [names]}``: a key or a dependency that is not a valid name goes."""
        if not isinstance(value, dict):
            return self.drop()
        out: dict[str, list[str]] = {}
        for key, deps in itertools.islice(value.items(), MAX_PROPERTIES):
            kept = (
                [n for n in deps[:MAX_PROPERTIES] if valid_name(n)]
                if isinstance(deps, list)
                else []
            )
            if valid_name(key) and isinstance(deps, list) and (kept or not deps):
                out[key] = kept
            else:
                self.dropped += 1
        return out

    def enum(self, value: Any, _depth: int) -> Any:
        if not isinstance(value, list):
            return self.drop()
        kept = [self.scalar(v) for v in value[: self.limits.enum]]
        return [v for v in kept if v is not _SENTINEL]

    def examples(self, value: Any, _depth: int) -> Any:
        if not isinstance(value, list) or not self.limits.data:
            return self.drop()
        kept = [self.data(v) for v in value[:MAX_EXAMPLES]]
        return [v for v in kept if v is not _SENTINEL]

    def any_data(self, value: Any, _depth: int) -> Any:
        return self.data(value)

    def default(self, value: Any, _depth: int) -> Any:
        return self.data(value) if self.limits.data else self.drop()

    def text(self, value: Any, _depth: int) -> Any:
        return self.prose(value, self.limits.prose)

    def number(self, value: Any, _depth: int) -> Any:
        ok = isinstance(value, (int, float)) and not isinstance(value, bool)
        return value if ok and math.isfinite(value) else self.drop()

    def count(self, value: Any, _depth: int) -> Any:
        ok = isinstance(value, int) and not isinstance(value, bool)
        return value if ok and 0 <= value <= 10**9 else self.drop()

    def flag(self, value: Any, _depth: int) -> Any:
        return value if isinstance(value, bool) else self.drop()

    def format_(self, value: Any, _depth: int) -> Any:
        return value if isinstance(value, str) and value in _FORMATS else self.drop()

    def pattern(self, value: Any, _depth: int) -> Any:
        if not isinstance(value, str) or len(value) > PATTERN_CHARS:
            return self.drop()
        if not self.limits.patterns:
            return self.drop()
        try:
            re.compile(value)
        except re.error:
            return self.drop()
        if _NESTED_QUANTIFIER.search(value):
            return self.drop()
        from baselith.core.guardrails import IndirectInjectionScanner

        if IndirectInjectionScanner().scan(value).is_suspicious:
            return self.drop()
        return value

    def ref(self, value: Any, _depth: int) -> Any:
        ok = isinstance(value, str) and _REF.fullmatch(value) is not None
        return value if ok else self.drop()

    def additional(self, value: Any, depth: int) -> Any:
        return value if isinstance(value, bool) else self.schema(value, depth + 1)


_Handler = Callable[[_Walk, Any, int], Any]
_KEYWORDS: Final[dict[str, _Handler]] = {
    "type": _Walk.type_,
    "properties": _Walk.properties,
    "required": _Walk.required,
    "items": _Walk.items,
    "prefixItems": _Walk.branches,
    "additionalProperties": _Walk.additional,
    "enum": _Walk.enum,
    "const": _Walk.any_data,
    "default": _Walk.default,
    "examples": _Walk.examples,
    "description": _Walk.text,
    "title": _Walk.text,
    "oneOf": _Walk.branches,
    "anyOf": _Walk.branches,
    "allOf": _Walk.branches,
    "not": _Walk.nested,
    "if": _Walk.nested,
    "then": _Walk.nested,
    "else": _Walk.nested,
    "propertyNames": _Walk.nested,
    "dependentSchemas": _Walk.definitions,
    "dependentRequired": _Walk.dependent_required,
    "$ref": _Walk.ref,
    "$defs": _Walk.definitions,
    "definitions": _Walk.definitions,
    "format": _Walk.format_,
    "pattern": _Walk.pattern,
    "minimum": _Walk.number,
    "maximum": _Walk.number,
    "exclusiveMinimum": _Walk.number,
    "exclusiveMaximum": _Walk.number,
    "multipleOf": _Walk.number,
    "minLength": _Walk.count,
    "maxLength": _Walk.count,
    "minItems": _Walk.count,
    "maxItems": _Walk.count,
    "minProperties": _Walk.count,
    "maxProperties": _Walk.count,
    "uniqueItems": _Walk.flag,
    "nullable": _Walk.flag,
}


def clean_input_schema(schema: dict[str, Any], source: str) -> dict[str, Any]:
    """A server-written ``inputSchema`` reduced to what a parameter schema needs.

    A schema over :data:`MAX_SCHEMA_BYTES` once cleaned is cleaned again with
    tighter caps on prose, enum values and examples, and, if that is still not
    enough, cut to the root properties that fit. It is never replaced by ``{}``.

    Args:
        schema: The schema as the server sent it.
        source: Where it came from (``mcp_tool_schema:<server>.<tool>``), for
            the log. Only this name is ever logged, never a name from the schema.

    Returns:
        The cleaned schema, or ``{}`` when nothing usable is left.
    """
    first = 0
    cleaned: dict[str, Any]
    for level, limits in enumerate(_LEVELS):
        walk = _Walk(source, limits)
        walked = walk.schema(schema, 0)
        if not isinstance(walked, dict):
            return {}
        cleaned = walked
        size = schema_size(cleaned)
        first = first or size
        if size <= MAX_SCHEMA_BYTES:
            break
    lost = walk.lost_required
    if size > MAX_SCHEMA_BYTES:
        required = len(cleaned.get("required", []))
        cleaned = fit_properties(cleaned, MAX_SCHEMA_BYTES)
        lost += required - len(cleaned.get("required", []))
    if first > MAX_SCHEMA_BYTES:
        logger.warning(
            "mcp_schema_over_budget",
            source=source,
            bytes=first,
            kept_bytes=schema_size(cleaned),
            kept_properties=len(cleaned.get("properties", {})),
            tightened=level,
        )
    if walk.dropped:
        logger.info("mcp_schema_cleaned", source=source, dropped=walk.dropped)
    if lost:
        logger.warning("mcp_schema_required_dropped", source=source, dropped=lost)
    return cleaned
