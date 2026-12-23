"""
A2UI (Agent-to-User Interface) blueprint schema.

Agents emit JSON "blueprints" describing a UI tree from a closed
whitelist of components rather than raw HTML/JS. The client renders the
blueprint natively (web, mobile, desktop) so:

- Agents cannot inject ``<script>`` or other code paths.
- The same payload renders consistently across surfaces.
- Schema validation rejects unknown component types at the boundary.

Only the schema and validator live here; rendering is a UI concern.
"""

from __future__ import annotations

import json
import re
from enum import Enum
from typing import Annotated, Any, Final, Literal
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, field_validator

A2UI_SCHEMA_VERSION: Final[str] = "a2ui/v1"
MAX_TREE_DEPTH: Final[int] = 16
MAX_TREE_NODES: Final[int] = 256

# Only these URL schemes may appear in agent-emitted href/src. Blocking
# ``javascript:``/``data:``/``vbscript:`` closes the XSS/exfil path a client
# would otherwise open by rendering the value into an <a>/<img>. Relative URLs
# (no scheme) are allowed.
_ALLOWED_URL_SCHEMES: Final[frozenset[str]] = frozenset({"http", "https", "mailto"})

#: Longest ``id`` a node may carry.
MAX_ID_LENGTH: Final[int] = 128
#: Largest ``metadata`` / ``payload`` mapping, in bytes of compact UTF-8 JSON.
#: The node and depth caps count components only; without this one a single
#: node could still carry megabytes to every client that renders it.
MAX_FREEFORM_BYTES: Final[int] = 16 * 1024
#: Deepest nesting of ``metadata`` / ``payload``; the mapping itself is level 1.
MAX_FREEFORM_DEPTH: Final[int] = 8

# An action is the name of an event the host application dispatches, never an
# address: the same blueprint is rendered on surfaces that have no URL to post
# to. Names are grouped with a dot or a slash (``orders.refund``); a word
# followed by a colon reads as a URL scheme and is refused with the rest.
_ACTION_NAME: Final[re.Pattern[str]] = re.compile(r"[A-Za-z0-9_.:\-/]{1,128}")


def _url_scheme(value: str) -> str:
    """The scheme a browser would read in ``value``, lowercased ("" for none)."""
    # Strip whitespace/control characters that a browser ignores but an
    # attacker can use to smuggle a scheme (e.g. ``java\tscript:``). Detection
    # only — callers return the original value unchanged when they accept it.
    cleaned = "".join(ch for ch in value if ch not in "\t\n\r\x00 ").strip()
    return urlparse(cleaned).scheme.lower()


def _validate_safe_url(value: str) -> str:
    """Reject non-allow-listed URL schemes in agent-emitted href/src values."""
    scheme = _url_scheme(value)
    if scheme and scheme not in _ALLOWED_URL_SCHEMES:
        raise ValueError(
            f"URL scheme {scheme!r} is not allowed "
            f"(use http/https/mailto or a relative URL)"
        )
    return value


def _validate_action(value: str) -> str:
    """Accept an event name; reject anything a client could follow as a URL.

    A client that renders the value into ``<form action>`` or a click handler
    would run ``javascript:`` and would send what the user typed to any other
    origin, so a scheme of any kind and a leading ``//`` are both refused. The
    scheme is read by the helper ``href``/``src`` use, so the two cannot disagree
    about what counts as one.
    """
    if _ACTION_NAME.fullmatch(value) is None:
        raise ValueError(
            "action must be 1-128 characters of letters, digits, '_', '.', "
            "':', '-' or '/'"
        )
    if _url_scheme(value) or value.startswith("//"):
        raise ValueError("action must be an event name, not a URL")
    return value


def _validate_freeform(value: dict[str, Any]) -> dict[str, Any]:
    """Bound a free-form mapping by nesting depth and by serialized size.

    Walks with an explicit stack: a value nested thousands of levels deep has to
    be refused, and a recursive walk (``json.dumps`` included) would overflow the
    interpreter stack on it instead. The walk also keeps a running lower bound of
    the serialized size, so an oversized value is refused before it is serialized.
    """
    budget = MAX_FREEFORM_BYTES
    stack: list[tuple[Any, int]] = [(value, 1)]
    while stack:
        node, depth = stack.pop()
        if isinstance(node, str):
            budget -= len(node) + 2  # the text and its quotes
        elif isinstance(node, dict | list | tuple):
            if depth > MAX_FREEFORM_DEPTH:
                raise ValueError(f"nested deeper than {MAX_FREEFORM_DEPTH} levels")
            budget -= len(node) + 1  # brackets and separators
            if budget >= 0 and isinstance(node, dict):
                for key, child in node.items():
                    budget -= len(key) + 3 if isinstance(key, str) else 3
                    stack.append((child, depth + 1))
            elif budget >= 0:
                stack.extend((child, depth + 1) for child in node)
        else:
            budget -= 1
        if budget < 0:
            raise ValueError(f"larger than {MAX_FREEFORM_BYTES} bytes of JSON")
    try:
        encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError) as exc:
        raise ValueError("must hold JSON values only") from exc
    if len(encoded.encode("utf-8", "surrogatepass")) > MAX_FREEFORM_BYTES:
        raise ValueError(f"larger than {MAX_FREEFORM_BYTES} bytes of JSON")
    return value


class ComponentType(str, Enum):
    """Whitelisted UI component types. Reject anything else."""

    CONTAINER = "container"
    TEXT = "text"
    HEADING = "heading"
    BUTTON = "button"
    LINK = "link"
    IMAGE = "image"
    INPUT = "input"
    FORM = "form"
    LIST = "list"
    LIST_ITEM = "list_item"
    DIVIDER = "divider"
    BADGE = "badge"


class BaseComponent(BaseModel):
    """Common base for any A2UI node."""

    model_config = ConfigDict(extra="forbid")

    id: str | None = Field(default=None, max_length=MAX_ID_LENGTH)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("metadata")
    @classmethod
    def _bounded_metadata(cls, v: dict[str, Any]) -> dict[str, Any]:
        return _validate_freeform(v)


class Text(BaseComponent):
    type: Literal[ComponentType.TEXT] = ComponentType.TEXT
    content: str = Field(..., max_length=4096)


class Heading(BaseComponent):
    type: Literal[ComponentType.HEADING] = ComponentType.HEADING
    content: str = Field(..., max_length=512)
    level: int = Field(default=1, ge=1, le=6)


class Button(BaseComponent):
    type: Literal[ComponentType.BUTTON] = ComponentType.BUTTON
    label: str = Field(..., max_length=64)
    action: str = Field(..., max_length=128)
    payload: dict[str, Any] = Field(default_factory=dict)

    @field_validator("action")
    @classmethod
    def _safe_action(cls, v: str) -> str:
        return _validate_action(v)

    @field_validator("payload")
    @classmethod
    def _bounded_payload(cls, v: dict[str, Any]) -> dict[str, Any]:
        return _validate_freeform(v)


class Link(BaseComponent):
    type: Literal[ComponentType.LINK] = ComponentType.LINK
    label: str = Field(..., max_length=128)
    href: str = Field(..., max_length=2048)

    @field_validator("href")
    @classmethod
    def _safe_href(cls, v: str) -> str:
        return _validate_safe_url(v)


class Image(BaseComponent):
    type: Literal[ComponentType.IMAGE] = ComponentType.IMAGE
    src: str = Field(..., max_length=2048)
    alt: str = Field(default="", max_length=256)

    @field_validator("src")
    @classmethod
    def _safe_src(cls, v: str) -> str:
        return _validate_safe_url(v)


class Input(BaseComponent):
    type: Literal[ComponentType.INPUT] = ComponentType.INPUT
    name: str = Field(..., max_length=64)
    label: str | None = Field(default=None, max_length=128)
    placeholder: str | None = Field(default=None, max_length=128)
    input_type: Literal["text", "number", "email", "password", "textarea"] = "text"
    required: bool = False


class ListItem(BaseComponent):
    type: Literal[ComponentType.LIST_ITEM] = ComponentType.LIST_ITEM
    children: list[Component] = Field(default_factory=list)


class List(BaseComponent):
    type: Literal[ComponentType.LIST] = ComponentType.LIST
    items: list[ListItem] = Field(default_factory=list)


class Divider(BaseComponent):
    type: Literal[ComponentType.DIVIDER] = ComponentType.DIVIDER


class Badge(BaseComponent):
    type: Literal[ComponentType.BADGE] = ComponentType.BADGE
    label: str = Field(..., max_length=64)
    tone: Literal["neutral", "success", "warning", "danger", "info"] = "neutral"


class Form(BaseComponent):
    type: Literal[ComponentType.FORM] = ComponentType.FORM
    action: str = Field(..., max_length=128)
    children: list[Component] = Field(default_factory=list)

    @field_validator("action")
    @classmethod
    def _safe_action(cls, v: str) -> str:
        return _validate_action(v)


class Container(BaseComponent):
    type: Literal[ComponentType.CONTAINER] = ComponentType.CONTAINER
    children: list[Component] = Field(default_factory=list)


Component = Annotated[
    Container
    | Text
    | Heading
    | Button
    | Link
    | Image
    | Input
    | Form
    | List
    | ListItem
    | Divider
    | Badge,
    Field(discriminator="type"),
]


Container.model_rebuild()
Form.model_rebuild()
ListItem.model_rebuild()


class A2UIBlueprint(BaseModel):
    """Top-level envelope for an A2UI payload."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["a2ui/v1"] = "a2ui/v1"
    root: Component


class A2UIValidationError(ValueError):
    """Raised when a payload violates depth, size, or schema constraints."""


def _walk(node: Any) -> list[Any]:
    """Return the direct children of ``node`` regardless of variant."""
    if hasattr(node, "children") and isinstance(node.children, list):
        return list(node.children)
    if hasattr(node, "items") and isinstance(node.items, list):
        return list(node.items)
    return []


def _check_bounds(root: Any) -> None:
    """Walk the tree and enforce depth and node-count caps."""
    stack: list[tuple[Any, int]] = [(root, 1)]
    node_count = 0
    while stack:
        node, depth = stack.pop()
        node_count += 1
        if node_count > MAX_TREE_NODES:
            raise A2UIValidationError(f"blueprint exceeds {MAX_TREE_NODES} nodes")
        if depth > MAX_TREE_DEPTH:
            raise A2UIValidationError(f"blueprint exceeds depth {MAX_TREE_DEPTH}")
        for child in _walk(node):
            stack.append((child, depth + 1))


def validate_blueprint(payload: dict[str, Any]) -> A2UIBlueprint:
    """Parse and validate an A2UI payload. Raises on any violation."""
    blueprint = A2UIBlueprint.model_validate(payload)
    _check_bounds(blueprint.root)
    return blueprint
