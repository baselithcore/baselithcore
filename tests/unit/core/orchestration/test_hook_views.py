"""Argument/result views for tool hooks, and the redaction applied to real args."""

from __future__ import annotations

from types import MappingProxyType

import pytest

from baselith.core.orchestration.hook_decisions import RedactArgs, ToolHookDenied
from baselith.core.orchestration.hook_views import (
    MAX_RESULT_VIEW_CHARS,
    MAX_VIEW_DEPTH,
    MAX_VIEW_ITEMS,
    MAX_VIEW_STRING_CHARS,
    apply_redactions,
    build_args_view,
    build_result_view,
    redaction_changes,
)

pytestmark = [pytest.mark.unit]


class _Secretive:
    def __repr__(self) -> str:
        return "password=hunter2"


class TestArgsView:
    def test_none_stays_none(self) -> None:
        assert build_args_view(None) is None

    def test_view_is_deep_frozen(self) -> None:
        view = build_args_view(
            {"items": [{"a": 1}], "tags": {"x"}, "pair": (1, 2), "flag": True}
        )
        assert isinstance(view, MappingProxyType)
        assert isinstance(view["items"], tuple)
        assert isinstance(view["items"][0], MappingProxyType)
        assert view["tags"] == frozenset({"x"})
        assert view["pair"] == (1, 2) and view["flag"] is True
        with pytest.raises(TypeError):
            view["items"][0]["a"] = 2  # type: ignore[index]
        with pytest.raises(AttributeError):
            view["items"].append(1)  # type: ignore[attr-defined]

    def test_credentials_and_email_local_parts_are_masked(self) -> None:
        args = {
            "recipient": "jane.doe@example.com",
            "Authorization": "Bearer abcdefghijklmnop",
            "nested": {"client_secret": "s3cr3t", "note": "token=abc123"},
        }
        view = build_args_view(args)
        assert view is not None
        assert "jane.doe" not in view["recipient"]
        assert view["recipient"].endswith("@example.com")
        assert view["Authorization"] == "[REDACTED]"
        assert view["nested"]["client_secret"] == "[REDACTED]"
        assert "abc123" not in view["nested"]["note"]

    def test_caller_object_is_untouched(self) -> None:
        args = {"to": ["jane.doe@example.com"], "api_key": "k"}
        build_args_view(args)
        assert args == {"to": ["jane.doe@example.com"], "api_key": "k"}

    def test_non_mapping_is_wrapped(self) -> None:
        view = build_args_view(["a", "b"])
        assert view is not None and view["value"] == ("a", "b")

    def test_other_objects_become_their_type_name_never_repr(self) -> None:
        view = build_args_view({"obj": _Secretive(), "raw": b"bytes"})
        assert view is not None
        assert view["obj"] == "<_Secretive>"
        assert view["raw"] == "<bytes>"

    def test_bounds(self) -> None:
        deep: dict = {}
        cursor = deep
        for _ in range(MAX_VIEW_DEPTH + 3):
            cursor["d"] = {}
            cursor = cursor["d"]
        view = build_args_view(
            {
                "long": "x" * (MAX_VIEW_STRING_CHARS * 2),
                "many": list(range(MAX_VIEW_ITEMS * 2)),
                "deep": deep,
            }
        )
        assert view is not None
        assert len(view["long"]) == MAX_VIEW_STRING_CHARS
        assert len(view["many"]) == MAX_VIEW_ITEMS
        node = view["deep"]
        depth = 1
        while isinstance(node, MappingProxyType):
            node = node["d"]
            depth += 1
        assert node == "<max depth>"
        assert depth <= MAX_VIEW_DEPTH + 1

    def test_failure_yields_none_not_an_exception(self, monkeypatch) -> None:
        from baselith.core.orchestration import hook_views

        def broken(value):
            raise RuntimeError("boom")

        monkeypatch.setattr(hook_views, "mask_view_text", broken)
        assert build_args_view({"a": 1}) is None


class TestResultView:
    def test_structured_result_is_redacted_by_key_then_text(self) -> None:
        view = build_result_view(
            {"access_token": "abc", "body": "mail jane.doe@example.com"}
        )
        assert view is not None
        assert "abc" not in view
        assert "jane.doe" not in view

    def test_text_result_is_masked_and_cut(self) -> None:
        text = "password=hunter2 " + "y" * (MAX_RESULT_VIEW_CHARS * 2)
        view = build_result_view(text)
        assert view is not None
        assert "hunter2" not in view
        assert len(view) == MAX_RESULT_VIEW_CHARS

    def test_none_stays_none(self) -> None:
        assert build_result_view(None) is None


class TestApplyRedactions:
    def test_masks_every_string_leaf_without_paths(self) -> None:
        args = {"to": "jane@example.com", "cc": ["bob@example.com"], "n": 1}
        out = apply_redactions(args, [RedactArgs(("email",))])
        assert out == {"to": "[EMAIL_REDACTED]", "cc": ["[EMAIL_REDACTED]"], "n": 1}
        assert args["to"] == "jane@example.com"
        assert args["cc"] == ["bob@example.com"]

    def test_paths_select_leaves_and_subtrees(self) -> None:
        args = {
            "to": "jane@example.com",
            "items": [{"note": "a@example.com"}, {"note": "b@example.com"}],
            "keep": "c@example.com",
        }
        out = apply_redactions(
            args, [RedactArgs(("email",), paths=("to", "items.*.note"))]
        )
        assert out["to"] == "[EMAIL_REDACTED]"
        assert [i["note"] for i in out["items"]] == ["[EMAIL_REDACTED]"] * 2
        assert out["keep"] == "c@example.com"
        subtree = apply_redactions(args, [RedactArgs(("email",), paths=("items",))])
        assert subtree["to"] == "jane@example.com"
        assert subtree["items"][0]["note"] == "[EMAIL_REDACTED]"

    def test_unknown_kind_denies(self) -> None:
        with pytest.raises(ToolHookDenied):
            apply_redactions({"a": "b"}, [RedactArgs(("not_a_kind",), rule="r9")])

    def test_empty_kinds_denies(self) -> None:
        with pytest.raises(ToolHookDenied):
            apply_redactions({"a": "b"}, [RedactArgs(())])

    def test_change_detection(self) -> None:
        _, changed = redaction_changes({"a": "nothing here"}, [RedactArgs("email")])
        assert changed is False
        _, changed = redaction_changes({"a": "x@example.com"}, [RedactArgs("email")])
        assert changed is True
