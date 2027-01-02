"""The tool gate does the work a call needs, once.

Two costs were paid on every gated call whether or not they bought anything:

* the reviewer's preview of the arguments was built before the autonomy
  matrix was asked whether a person has to be asked at all, so a call to a
  read-only tool under an ``AutonomyPolicy`` serialised, masked and cut its
  arguments (2 ms for 8 KB) to throw the text away;
* the SHA-256 of the arguments was computed for the hook event, again for the
  approval binding and a third time for the audit record.

What is shown to a reviewer, what a durable approval is bound to and what the
audit trail records must not change: only when the work happens does.
"""

from __future__ import annotations

from typing import Any

import pytest

from baselith.core.orchestration import enforcement, tool_audit
from baselith.core.orchestration.autonomy import (
    ApprovalPendingError,
    AutonomyLevel,
    AutonomyPolicy,
    enforce_approval,
)
from baselith.core.orchestration.checkpoint import (
    Checkpoint,
    CheckpointManager,
    InMemoryCheckpointStore,
)
from baselith.core.orchestration.checkpoint_approval_match import args_preview
from baselith.core.orchestration.enforcement import enforce_tool_invocation
from baselith.core.orchestration.hook_views import args_digest
from baselith.core.orchestration.hooks import (
    RedactArgs,
    RequireApproval,
    ToolHookRegistry,
)

pytestmark = pytest.mark.unit

ARGS: dict[str, Any] = {"path": "src/app.py", "content": "x = 1\n" * 50, "mode": "w"}


class _Counter:
    """Wraps a function and records how often it ran."""

    def __init__(self, fn: Any) -> None:
        self.fn = fn
        self.calls = 0

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self.calls += 1
        return self.fn(*args, **kwargs)


def _manager() -> CheckpointManager:
    return CheckpointManager(InMemoryCheckpointStore(), Checkpoint(run_id="run-1"))


async def _pending_preview(manager: CheckpointManager) -> str | None:
    saved = await manager.store.load("run-1")
    assert saved is not None
    pending = saved.pending_approval
    assert pending is not None
    preview = pending.get("args_preview")
    return None if preview is None else str(preview)


class TestPreviewIsBuiltOnlyWhenAPersonIsAsked:
    async def test_a_call_that_needs_no_approval_builds_no_preview(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        spy = _Counter(args_preview)
        monkeypatch.setattr(enforcement, "args_preview", spy)
        context = {"autonomy_policy": AutonomyPolicy(level=AutonomyLevel.SUPERVISED)}

        await enforce_tool_invocation(context, "search", "read_only", args=ARGS)

        assert spy.calls == 0

    async def test_a_call_that_needs_approval_shows_the_same_preview_as_before(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        spy = _Counter(args_preview)
        monkeypatch.setattr(enforcement, "args_preview", spy)
        manager = _manager()
        context = {
            "autonomy_policy": AutonomyPolicy(level=AutonomyLevel.SUPERVISED),
            "checkpoint": manager,
        }

        with pytest.raises(ApprovalPendingError):
            await enforce_tool_invocation(context, "deploy", "destructive", args=ARGS)

        assert spy.calls == 1
        assert await _pending_preview(manager) == args_preview(ARGS)

    async def test_a_hook_that_requires_approval_still_shows_the_arguments(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        spy = _Counter(args_preview)
        monkeypatch.setattr(enforcement, "args_preview", spy)
        hooks = ToolHookRegistry()

        async def ask(_event: Any) -> RequireApproval:
            return RequireApproval(reason="touches prod", rule="r1")

        hooks.register("pre", "search", ask)
        manager = _manager()
        context = {"tool_hooks": hooks, "checkpoint": manager}

        with pytest.raises(ApprovalPendingError):
            await enforce_tool_invocation(context, "search", "read_only", args=ARGS)

        assert spy.calls == 1
        preview = await _pending_preview(manager)
        assert preview is not None and "src/app.py" in preview

    async def test_the_preview_of_redacted_arguments_is_the_redacted_one(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: list[Any] = []
        real = args_preview

        def spy(args: Any, **kwargs: Any) -> str | None:
            seen.append(args)
            return real(args, **kwargs)

        monkeypatch.setattr(enforcement, "args_preview", spy)
        hooks = ToolHookRegistry()

        async def mask(_event: Any) -> RedactArgs:
            return RedactArgs(("email",), rule="pii")

        hooks.register("pre", "send", mask)
        manager = _manager()
        context = {
            "tool_hooks": hooks,
            "autonomy_policy": AutonomyPolicy(level=AutonomyLevel.SUPERVISED),
            "checkpoint": manager,
        }
        args = {"to": "bob@example.com", "body": "hi"}

        with pytest.raises(ApprovalPendingError):
            await enforce_tool_invocation(
                context, "send", "external_side_effect", args=args, accepts_rewrite=True
            )

        assert len(seen) == 1
        assert "bob@example.com" not in str(seen[0])

    async def test_a_preview_callable_is_resolved_only_past_the_matrix(self) -> None:
        built: list[str] = []

        def preview() -> str:
            built.append("x")
            return "the arguments"

        policy = AutonomyPolicy(level=AutonomyLevel.SUPERVISED)
        await enforce_approval(policy, "read_only", "search", args_preview=preview)
        assert built == []

        manager = _manager()
        with pytest.raises(ApprovalPendingError):
            await enforce_approval(
                policy,
                "destructive",
                "deploy",
                checkpoint=manager,
                args_preview=preview,
            )
        assert built == ["x"]
        assert await _pending_preview(manager) == "the arguments"


class TestTheArgumentsAreHashedOncePerGate:
    async def test_one_digest_for_a_call_nothing_rewrites(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        spy = _Counter(args_digest)
        monkeypatch.setattr(tool_audit, "args_digest", spy)
        context = {"autonomy_policy": AutonomyPolicy(level=AutonomyLevel.SUPERVISED)}

        await enforce_tool_invocation(context, "search", "read_only", args=ARGS)

        assert spy.calls == 1

    async def test_one_digest_for_a_call_that_pauses_for_approval(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        spy = _Counter(args_digest)
        monkeypatch.setattr(tool_audit, "args_digest", spy)
        context = {
            "autonomy_policy": AutonomyPolicy(level=AutonomyLevel.SUPERVISED),
            "checkpoint": _manager(),
        }

        with pytest.raises(ApprovalPendingError):
            await enforce_tool_invocation(context, "deploy", "destructive", args=ARGS)

        assert spy.calls == 1

    async def test_a_redaction_costs_one_more_digest_for_the_new_arguments(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        spy = _Counter(args_digest)
        monkeypatch.setattr(tool_audit, "args_digest", spy)
        hooks = ToolHookRegistry()

        async def mask(_event: Any) -> RedactArgs:
            return RedactArgs(("email",), rule="pii")

        hooks.register("pre", "send", mask)

        await enforce_tool_invocation(
            {"tool_hooks": hooks},
            "send",
            "read_only",
            args={"to": "bob@example.com"},
            accepts_rewrite=True,
        )

        assert spy.calls == 2

    async def test_the_bound_digest_is_the_digest_of_the_arguments(self) -> None:
        manager = _manager()
        context = {
            "autonomy_policy": AutonomyPolicy(level=AutonomyLevel.SUPERVISED),
            "checkpoint": manager,
        }

        with pytest.raises(ApprovalPendingError):
            await enforce_tool_invocation(context, "deploy", "destructive", args=ARGS)

        saved = await manager.store.load("run-1")
        assert saved is not None and saved.pending_approval is not None
        assert saved.pending_approval["args_digest"] == args_digest(ARGS)

    async def test_the_audit_record_and_the_hook_event_carry_the_same_digest(
        self,
    ) -> None:
        events: list[Any] = []
        hooks = ToolHookRegistry()

        async def watch(event: Any) -> None:
            events.append(event)

        hooks.register("pre", "search", watch)
        recorded: list[dict[str, Any]] = []

        class _Audit:
            async def log(self, *_a: Any, **kw: Any) -> None:
                recorded.append(kw["details"])

        from unittest.mock import patch

        with patch(
            "baselith.core.observability.audit.get_audit_logger", return_value=_Audit()
        ):
            await enforce_tool_invocation(
                {"tool_hooks": hooks}, "search", "read_only", args=ARGS
            )

        assert events and events[0].args_digest == args_digest(ARGS)
        assert recorded and recorded[0]["args_digest"] == args_digest(ARGS)
