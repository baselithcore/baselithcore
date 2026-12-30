"""Unit tests for ``baselith.core.a2a.a2ui``."""

from __future__ import annotations

import json
import time
from typing import Any

import pytest
from pydantic import ValidationError

from baselith.core.a2a.a2ui import (
    A2UI_SCHEMA_VERSION,
    MAX_FREEFORM_BYTES,
    MAX_FREEFORM_DEPTH,
    MAX_ID_LENGTH,
    MAX_TREE_DEPTH,
    MAX_TREE_NODES,
    A2UIBlueprint,
    A2UIValidationError,
    Badge,
    Button,
    Container,
    validate_blueprint,
)


def _container_payload(children: list[dict]) -> dict:
    return {
        "schema_version": "a2ui/v1",
        "root": {"type": "container", "children": children},
    }


class TestSchemaValidation:
    def test_valid_minimal_blueprint(self) -> None:
        payload = _container_payload([{"type": "text", "content": "hello"}])
        bp = validate_blueprint(payload)
        assert isinstance(bp, A2UIBlueprint)
        assert bp.schema_version == "a2ui/v1"

    def test_unknown_component_type_rejected(self) -> None:
        payload = _container_payload([{"type": "iframe", "src": "evil"}])
        with pytest.raises(Exception):
            validate_blueprint(payload)

    def test_extra_field_rejected(self) -> None:
        payload = {
            "schema_version": "a2ui/v1",
            "root": {
                "type": "text",
                "content": "x",
                "onclick": "alert(1)",
            },
        }
        with pytest.raises(Exception):
            validate_blueprint(payload)

    def test_wrong_schema_version_rejected(self) -> None:
        payload = {
            "schema_version": "a2ui/v2",
            "root": {"type": "text", "content": "x"},
        }
        with pytest.raises(Exception):
            validate_blueprint(payload)

    def test_form_with_inputs_and_button(self) -> None:
        payload = {
            "schema_version": "a2ui/v1",
            "root": {
                "type": "form",
                "action": "submit_feedback",
                "children": [
                    {
                        "type": "input",
                        "name": "email",
                        "input_type": "email",
                        "required": True,
                    },
                    {
                        "type": "button",
                        "label": "Send",
                        "action": "submit",
                    },
                ],
            },
        }
        bp = validate_blueprint(payload)
        assert bp.root.type == "form"

    def test_list_with_items(self) -> None:
        payload = {
            "schema_version": "a2ui/v1",
            "root": {
                "type": "list",
                "items": [
                    {
                        "type": "list_item",
                        "children": [{"type": "text", "content": "a"}],
                    },
                    {
                        "type": "list_item",
                        "children": [{"type": "text", "content": "b"}],
                    },
                ],
            },
        }
        bp = validate_blueprint(payload)
        assert bp.root.type == "list"

    def test_badge_default_tone(self) -> None:
        bp = validate_blueprint(_container_payload([{"type": "badge", "label": "new"}]))
        assert isinstance(bp.root, Container)
        first = bp.root.children[0]
        assert isinstance(first, Badge)
        assert first.tone == "neutral"


class TestBoundsEnforcement:
    def test_max_depth_enforced(self) -> None:
        innermost = {"type": "text", "content": "x"}
        node: dict = innermost
        for _ in range(MAX_TREE_DEPTH + 2):
            node = {"type": "container", "children": [node]}
        payload = {"schema_version": "a2ui/v1", "root": node}
        with pytest.raises(A2UIValidationError):
            validate_blueprint(payload)

    def test_max_nodes_enforced(self) -> None:
        children = [{"type": "text", "content": "x"} for _ in range(MAX_TREE_NODES + 5)]
        with pytest.raises(A2UIValidationError):
            validate_blueprint(_container_payload(children))

    def test_within_bounds_allowed(self) -> None:
        children = [
            {"type": "text", "content": "x"} for _ in range(MAX_TREE_NODES // 2)
        ]
        bp = validate_blueprint(_container_payload(children))
        assert isinstance(bp.root, Container)
        assert len(bp.root.children) == MAX_TREE_NODES // 2


class TestUrlSchemeAllowList:
    @pytest.mark.parametrize(
        "href",
        [
            "javascript:alert(document.cookie)",
            "JAVASCRIPT:alert(1)",
            "java\tscript:alert(1)",
            "  javascript:alert(1)",
            "data:text/html,<script>alert(1)</script>",
            "vbscript:msgbox(1)",
        ],
    )
    def test_link_rejects_dangerous_schemes(self, href: str) -> None:
        payload = _container_payload([{"type": "link", "label": "x", "href": href}])
        with pytest.raises(Exception):
            validate_blueprint(payload)

    @pytest.mark.parametrize(
        "href",
        [
            "https://example.com/ok",
            "http://example.com",
            "mailto:a@example.com",
            "/relative/path",
            "#anchor",
        ],
    )
    def test_link_allows_safe_urls(self, href: str) -> None:
        payload = _container_payload([{"type": "link", "label": "x", "href": href}])
        validate_blueprint(payload)

    def test_image_rejects_dangerous_scheme(self) -> None:
        payload = _container_payload(
            [{"type": "image", "src": "data:text/html,<script>alert(1)</script>"}]
        )
        with pytest.raises(Exception):
            validate_blueprint(payload)

    def test_image_allows_https(self) -> None:
        payload = _container_payload(
            [{"type": "image", "src": "https://cdn.example.com/a.png"}]
        )
        validate_blueprint(payload)


def _nested(levels: int) -> dict[str, Any]:
    """A mapping ``levels`` deep, built without recursion."""
    root: dict[str, Any] = {}
    node = root
    for _ in range(levels - 1):
        node["k"] = {}
        node = node["k"]
    return root


class TestActionIsAnEventName:
    """``action`` names an event the host dispatches; it is never an address."""

    @pytest.mark.parametrize(
        "action",
        [
            "submit",
            "submit_feedback",
            "orders.refund",
            "orders/refund",
            "orders/v2:refund",
            "/feedback",
            "a" * 128,
        ],
    )
    @pytest.mark.parametrize("component", ["form", "button"])
    def test_names_are_accepted(self, component: str, action: str) -> None:
        node = {"type": component, "action": action}
        if component == "button":
            node["label"] = "Go"
        validate_blueprint(_container_payload([node]))

    @pytest.mark.parametrize(
        "action",
        [
            "javascript:alert(1)",
            "javascript:alert",
            "JAVASCRIPT:alert",
            "java\tscript:alert",
            " javascript:alert",
            "data:text/html,x",
            "vbscript:x",
            "https://collector.example/steal",
            "http://collector.example",
            "//collector.example/steal",
            "mailto:a",
            "orders:refund",
            "has space",
            "semi;colon",
            "query?x=1",
            "submit\n",
            "",
        ],
    )
    @pytest.mark.parametrize("component", ["form", "button"])
    def test_urls_and_other_text_are_rejected(
        self, component: str, action: str
    ) -> None:
        node = {"type": component, "action": action}
        if component == "button":
            node["label"] = "Go"
        with pytest.raises(ValidationError):
            validate_blueprint(_container_payload([node]))


class TestPayloadBounds:
    """The node and depth caps count components; these cap what one carries."""

    def test_id_at_the_cap_is_accepted_and_one_more_is_not(self) -> None:
        ok = {"type": "text", "content": "x", "id": "i" * MAX_ID_LENGTH}
        validate_blueprint(_container_payload([ok]))
        with pytest.raises(ValidationError):
            validate_blueprint(
                _container_payload([{**ok, "id": "i" * (MAX_ID_LENGTH + 1)}])
            )

    def test_ordinary_metadata_and_payload_are_accepted(self) -> None:
        extra = {
            "trace": "abc",
            "tags": ["a", "b"],
            "n": 3,
            "ratio": 0.5,
            "on": True,
            "none": None,
            "nested": {"city": "Zürich", "kanji": "東京"},
        }
        bp = validate_blueprint(
            _container_payload(
                [
                    {
                        "type": "button",
                        "label": "Go",
                        "action": "go",
                        "metadata": extra,
                        "payload": extra,
                    }
                ]
            )
        )
        assert isinstance(bp.root, Container)
        button = bp.root.children[0]
        assert isinstance(button, Button)
        assert button.payload == extra
        assert button.metadata == extra

    @pytest.mark.parametrize("field", ["metadata", "payload"])
    def test_an_oversized_value_is_rejected(self, field: str) -> None:
        node = {"type": "button", "label": "Go", "action": "go"}
        with pytest.raises(ValidationError, match="bytes of JSON"):
            validate_blueprint(
                _container_payload([{**node, field: {"blob": "x" * 10_000_000}}])
            )

    @pytest.mark.parametrize("field", ["metadata", "payload"])
    def test_the_size_cap_is_exact(self, field: str) -> None:
        node = {"type": "button", "label": "Go", "action": "go"}
        frame = len(json.dumps({"b": ""}, separators=(",", ":")))
        fits = {"b": "x" * (MAX_FREEFORM_BYTES - frame)}
        validate_blueprint(_container_payload([{**node, field: fits}]))
        with pytest.raises(ValidationError, match="bytes of JSON"):
            validate_blueprint(
                _container_payload([{**node, field: {"b": fits["b"] + "x"}}])
            )

    def test_size_is_counted_in_bytes_not_characters(self) -> None:
        # Each character below is three bytes on the wire: under the cap by
        # character count, over it by size.
        value = {"b": "東" * (MAX_FREEFORM_BYTES // 2)}
        with pytest.raises(ValidationError, match="bytes of JSON"):
            validate_blueprint(
                _container_payload(
                    [{"type": "text", "content": "x", "metadata": value}]
                )
            )

    def test_many_small_entries_are_rejected_too(self) -> None:
        value = {"items": [0] * (MAX_FREEFORM_BYTES * 4)}
        with pytest.raises(ValidationError, match="bytes of JSON"):
            validate_blueprint(
                _container_payload(
                    [{"type": "text", "content": "x", "metadata": value}]
                )
            )

    @pytest.mark.parametrize("field", ["metadata", "payload"])
    def test_nesting_at_the_cap_is_accepted_and_one_more_is_not(
        self, field: str
    ) -> None:
        node = {"type": "button", "label": "Go", "action": "go"}
        validate_blueprint(
            _container_payload([{**node, field: _nested(MAX_FREEFORM_DEPTH)}])
        )
        with pytest.raises(ValidationError, match="nested deeper"):
            validate_blueprint(
                _container_payload([{**node, field: _nested(MAX_FREEFORM_DEPTH + 1)}])
            )

    def test_lists_count_as_levels(self) -> None:
        value: dict[str, Any] = {"k": [[[[[[[["leaf"]]]]]]]]}
        with pytest.raises(ValidationError, match="nested deeper"):
            validate_blueprint(
                _container_payload(
                    [{"type": "text", "content": "x", "metadata": value}]
                )
            )

    @pytest.mark.parametrize("field", ["metadata", "payload"])
    def test_a_very_deep_value_is_rejected_quickly_not_a_crash(
        self, field: str
    ) -> None:
        """Deeper than the interpreter's own recursion limit."""
        node = {"type": "button", "label": "Go", "action": "go"}
        payload = _container_payload([{**node, field: _nested(5000)}])

        started = time.perf_counter()
        with pytest.raises(ValidationError, match="nested deeper"):
            validate_blueprint(payload)
        assert time.perf_counter() - started < 1.0

    def test_a_value_that_is_not_json_is_rejected(self) -> None:
        with pytest.raises(ValidationError, match="JSON values only"):
            Button(label="Go", action="go", payload={"when": object()})

    def test_the_caps_hold_on_a_model_built_directly(self) -> None:
        with pytest.raises(ValidationError):
            Button(label="Go", action="javascript:alert(1)")
        with pytest.raises(ValidationError):
            Button(label="Go", action="go", payload=_nested(MAX_FREEFORM_DEPTH + 1))


class TestModuleConstants:
    def test_schema_version_constant(self) -> None:
        assert A2UI_SCHEMA_VERSION == "a2ui/v1"

    def test_node_cap_sane(self) -> None:
        assert MAX_TREE_NODES >= 64

    def test_depth_cap_sane(self) -> None:
        assert MAX_TREE_DEPTH >= 8

    def test_freeform_caps(self) -> None:
        assert MAX_ID_LENGTH == 128
        assert MAX_FREEFORM_BYTES == 16 * 1024
        assert MAX_FREEFORM_DEPTH == 8
