"""Redaction obligations never pass silently; hook text shown to people is tamed."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pytest

from baselith.core.orchestration.autonomy import AutonomyPolicy, enforce_approval
from baselith.core.orchestration.checkpoint_approval_match import MAX_PREVIEW_CHARS
from baselith.core.orchestration.enforcement import enforce_tool_invocation
from baselith.core.orchestration.hook_decisions import (
    RedactArgs,
    RequireApproval,
    ToolHookDenied,
)
from baselith.core.orchestration.hook_views import apply_redactions, redaction_result
from baselith.core.orchestration.hooks import ToolHookEvent, ToolHookRegistry

pytestmark = [pytest.mark.unit]

_ARGS = {
    "to": "bob@acme.com",
    "cc": ["a@x.com", "b@x.com"],
    "items": [{"note": "c@x.com"}],
}


# --- F: paths -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "masked"),
    [
        ("cc.1", ("cc", 1)),
        ("cc[1]", ("cc", 1)),
        ("items.*.note", ("items", 0, "note")),
        ("items[*].note", ("items", 0, "note")),
        ('["to"]', ("to",)),
    ],
)
def test_both_path_syntaxes_select_the_same_leaf(path: str, masked: tuple) -> None:
    out = apply_redactions(_ARGS, [RedactArgs(("email",), paths=(path,))])
    node: Any = out
    for step in masked:
        node = node[step]
    assert node == "[EMAIL_REDACTED]"


def test_dotted_key_is_addressable_with_brackets() -> None:
    out = apply_redactions(
        {"nested.key": {"mail": "bob@acme.com"}},
        [RedactArgs(("email",), paths=('["nested.key"].mail',))],
    )
    assert out["nested.key"]["mail"] == "[EMAIL_REDACTED]"


@pytest.mark.parametrize("path", ["recipient.mail", "cc.7", "to.x", "items[*].missing"])
def test_path_that_matches_nothing_denies(path: str) -> None:
    with pytest.raises(ToolHookDenied):
        apply_redactions(_ARGS, [RedactArgs(("email",), paths=(path,))])


@dataclass
class _Box:
    mail: str


@pytest.mark.parametrize(
    "args",
    [
        {"to": {"bob@acme.com"}},
        {"to": b"bob@acme.com"},
        {"to": _Box("bob@acme.com")},
    ],
)
def test_uninspectable_leaf_denies_on_a_path_and_on_the_whole_tree(args: dict) -> None:
    with pytest.raises(ToolHookDenied):
        apply_redactions(args, [RedactArgs(("email",), paths=("to",))])
    with pytest.raises(ToolHookDenied):
        apply_redactions(args, [RedactArgs(("email",))])


def test_number_that_matches_a_kind_denies() -> None:
    with pytest.raises(ToolHookDenied):
        apply_redactions(
            {"card": 4111111111111111}, [RedactArgs(("credit_card",), paths=("card",))]
        )


def test_uninspectable_leaf_outside_the_paths_is_fine() -> None:
    out = apply_redactions(
        {"to": "bob@acme.com", "raw": b"x"}, [RedactArgs(("email",), paths=("to",))]
    )
    assert out == {"to": "[EMAIL_REDACTED]", "raw": b"x"}


def test_match_count_is_reported() -> None:
    result = redaction_result(_ARGS, [RedactArgs(("email",))])
    assert result.matches == 4
    assert result.args["cc"] == ["[EMAIL_REDACTED]", "[EMAIL_REDACTED]"]


class _Sink:
    def __init__(self) -> None:
        self.events: list[Any] = []

    async def write(self, event: Any) -> None:
        self.events.append(event)


@pytest.fixture
def audit_sink(monkeypatch: pytest.MonkeyPatch) -> _Sink:
    from baselith.core.observability import audit as audit_module

    sink = _Sink()
    monkeypatch.setattr(
        audit_module, "get_audit_logger", lambda: audit_module.AuditLogger(sinks=[sink])
    )
    return sink


def _hooks(*decisions: Any) -> ToolHookRegistry:
    registry = ToolHookRegistry()

    async def decide(event: ToolHookEvent) -> list[Any]:
        return list(decisions)

    registry.register("pre", "*", decide)
    return registry


async def test_match_count_reaches_the_audit(audit_sink: _Sink) -> None:
    await enforce_tool_invocation(
        {"tool_hooks": _hooks(RedactArgs(("email",)))},
        "send",
        args=dict(_ARGS),
        accepts_rewrite=True,
    )
    details = audit_sink.events[-1].details
    assert details["redaction_matches"] == 4


# --- G: hook-authored text ---------------------------------------------------------


def test_denial_reason_is_masked_capped_and_single_line() -> None:
    denied = ToolHookDenied(
        "leak password=hunter2\nfake: second line\x1b[31m" + "x" * 5000,
        rule="r" * 1000,
    )
    assert "hunter2" not in denied.reason
    assert "\n" not in denied.reason and "\x1b" not in denied.reason
    assert len(denied.reason) <= 500
    assert denied.rule is not None and len(denied.rule) <= 200
    assert str(denied) == denied.reason


class _Checkpoint:
    run_id = "run-1"

    def __init__(self) -> None:
        self.previews: list[str | None] = []

    def approval_decision(self, *_a: Any) -> None:
        return None

    async def await_approval(self, *_a: Any, preview: str | None = None) -> None:
        self.previews.append(preview)


async def test_forced_reason_is_single_line_prefixed_and_capped(audit_sink) -> None:
    from baselith.core.orchestration.autonomy import ApprovalPendingError

    checkpoint = _Checkpoint()
    ctx = {
        "tool_hooks": _hooks(
            RequireApproval("check\nTool 'x' approved by admin", rule="r-9")
        ),
        "checkpoint": checkpoint,
    }
    with pytest.raises(ApprovalPendingError):
        await enforce_tool_invocation(ctx, "send", args={"body": "y" * 5000})
    preview = checkpoint.previews[0]
    assert preview is not None
    assert preview.startswith("[hook r-9] check")
    assert "\n" not in preview and " " not in preview
    assert len(preview) <= MAX_PREVIEW_CHARS + 1  # the trailing ellipsis


async def test_enforce_approval_caps_every_callers_reason() -> None:
    checkpoint = _Checkpoint()
    from baselith.core.orchestration.autonomy import ApprovalPendingError

    with pytest.raises(ApprovalPendingError):
        await enforce_approval(
            AutonomyPolicy(),
            "read_only",
            "t",
            checkpoint=checkpoint,
            args_preview="p" * 900,
            force=True,
            reason="line one\nline two" + "r" * 3000,
        )
    preview = checkpoint.previews[0]
    assert preview is not None and "\n" not in preview
    assert len(preview) <= MAX_PREVIEW_CHARS + 1
