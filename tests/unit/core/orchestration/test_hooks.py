"""Tests for the tool-invocation hook bus."""

from __future__ import annotations

import pytest

from baselith.core.orchestration.hooks import (
    ToolHookEvent,
    ToolHookRegistry,
    get_tool_hook_registry,
    reset_tool_hook_registry,
)

pytestmark = [pytest.mark.unit]


def _event(tool: str = "search", phase: str = "pre") -> ToolHookEvent:
    return ToolHookEvent(
        tool_name=tool,
        category="read_only",
        phase=phase,
        tenant_id="t1",
        args_digest="abc",
    )


class TestRegistry:
    async def test_pre_hook_receives_matching_event(self):
        registry = ToolHookRegistry()
        seen: list[ToolHookEvent] = []

        async def hook(event: ToolHookEvent) -> None:
            seen.append(event)

        registry.register("pre", "search", hook)
        await registry.dispatch_pre(_event("search"))
        assert len(seen) == 1
        assert seen[0].tool_name == "search"

    async def test_matcher_supports_glob(self):
        registry = ToolHookRegistry()
        seen: list[str] = []

        async def hook(event: ToolHookEvent) -> None:
            seen.append(event.tool_name)

        registry.register("pre", "db_*", hook)
        await registry.dispatch_pre(_event("db_query"))
        await registry.dispatch_pre(_event("web_fetch"))
        assert seen == ["db_query"]

    async def test_pre_hook_exception_propagates(self):
        """A pre-hook that raises blocks the invocation (fail-closed)."""
        registry = ToolHookRegistry()

        async def deny(event: ToolHookEvent) -> None:
            raise PermissionError("blocked by policy")

        registry.register("pre", "*", deny)
        with pytest.raises(PermissionError):
            await registry.dispatch_pre(_event())

    async def test_post_hook_exception_swallowed(self):
        """Post-hooks are observers: a broken one never breaks the loop."""
        registry = ToolHookRegistry()
        seen: list[str] = []

        async def broken(event: ToolHookEvent) -> None:
            raise RuntimeError("boom")

        async def working(event: ToolHookEvent) -> None:
            seen.append(event.tool_name)

        registry.register("post", "*", broken)
        registry.register("post", "*", working)
        await registry.dispatch_post(_event(phase="post"))
        assert seen == ["search"]

    async def test_empty_registry_is_noop(self):
        registry = ToolHookRegistry()
        await registry.dispatch_pre(_event())
        await registry.dispatch_post(_event(phase="post"))


class TestDefaultRegistry:
    def test_singleton_and_reset(self):
        reset_tool_hook_registry()
        first = get_tool_hook_registry()
        assert get_tool_hook_registry() is first
        reset_tool_hook_registry()
        assert get_tool_hook_registry() is not first


# --- argument views, grants, decisions, unregister ---------------------------

from types import MappingProxyType  # noqa: E402

from baselith.core.orchestration.hooks import (  # noqa: E402
    HookArgsGrant,
    PreHookOutcome,
    RedactArgs,
    RequireApproval,
    ToolHookDenied,
)

_ARGS = {"to": "jane.doe@example.com", "api_key": "sk-live-123", "n": 3}


def _granting(owner_allowed: str = "guard"):
    asked: list[str] = []

    def grant(owner: str) -> HookArgsGrant:
        asked.append(owner)
        return HookArgsGrant(owner == owner_allowed, "test")

    return grant, asked


class _Recorder:
    def __init__(self) -> None:
        self.events: list[ToolHookEvent] = []

    async def __call__(self, event: ToolHookEvent) -> None:
        self.events.append(event)


class TestArgumentViews:
    async def test_ungranted_registry_never_hands_out_a_view(self):
        registry = ToolHookRegistry()  # no args_grant: nobody is granted
        hook = _Recorder()
        registry.register("pre", "*", hook, wants_args=True, owner="guard")
        await registry.dispatch_pre(_event(), args=_ARGS)
        assert hook.events[0].args_view is None

    async def test_hook_that_did_not_ask_gets_no_view(self):
        grant, _ = _granting()
        registry = ToolHookRegistry(args_grant=grant)
        hook = _Recorder()
        registry.register("pre", "*", hook, owner="guard")
        await registry.dispatch_pre(_event(), args=_ARGS)
        assert hook.events[0].args_view is None

    async def test_refused_owner_gets_no_view(self):
        grant, _ = _granting("someone-else")
        registry = ToolHookRegistry(args_grant=grant)
        hook = _Recorder()
        registry.register("pre", "*", hook, wants_args=True, owner="guard")
        await registry.dispatch_pre(_event(), args=_ARGS)
        assert hook.events[0].args_view is None

    async def test_granted_hook_sees_a_frozen_redacted_view(self):
        grant, _ = _granting()
        registry = ToolHookRegistry(args_grant=grant)
        hook = _Recorder()
        registry.register("pre", "*", hook, wants_args=True, owner="guard")
        caller_args = {"to": "jane.doe@example.com", "api_key": "sk-live-123"}
        await registry.dispatch_pre(_event(), args=caller_args)

        view = hook.events[0].args_view
        assert isinstance(view, MappingProxyType)
        assert view["api_key"] == "[REDACTED]"
        assert "jane.doe" not in view["to"] and view["to"].endswith("@example.com")
        with pytest.raises(TypeError):
            view["to"] = "x"  # type: ignore[index]
        # The caller's arguments are untouched.
        assert caller_args == {"to": "jane.doe@example.com", "api_key": "sk-live-123"}

    async def test_caller_supplied_view_is_stripped(self):
        registry = ToolHookRegistry()
        hook = _Recorder()
        registry.register("pre", "*", hook)
        forged = ToolHookEvent(tool_name="search", args_view={"raw": "secret"})
        await registry.dispatch_pre(forged)
        assert hook.events[0].args_view is None
        post = _Recorder()
        registry.register("post", "*", post)
        await registry.dispatch_post(
            ToolHookEvent(tool_name="search", phase="post", result_view="raw")
        )
        assert post.events[0].result_view is None

    async def test_granted_post_hook_sees_a_redacted_result_view(self):
        grant, _ = _granting()
        registry = ToolHookRegistry(args_grant=grant)
        hook = _Recorder()
        registry.register("post", "*", hook, wants_args=True, owner="guard")
        await registry.dispatch_post(
            _event(phase="post"),
            args=_ARGS,
            result={"token": "abc", "mail": "jane.doe@example.com"},
        )
        event = hook.events[0]
        assert event.args_view is not None
        assert event.result_view is not None
        assert "abc" not in event.result_view
        assert "jane.doe" not in event.result_view

    async def test_pre_event_never_carries_a_result_view(self):
        grant, _ = _granting()
        registry = ToolHookRegistry(args_grant=grant)
        hook = _Recorder()
        registry.register("pre", "*", hook, wants_args=True, owner="guard")
        await registry.dispatch_pre(_event(), args=_ARGS)
        assert hook.events[0].result_view is None

    def test_wants_args_requires_an_owner(self):
        registry = ToolHookRegistry()
        with pytest.raises(ValueError):
            registry.register("pre", "*", _Recorder(), wants_args=True)


class TestGrantResolution:
    async def test_definitive_answer_is_cached_and_audited_once(self, monkeypatch):
        logged: list[tuple] = []

        class _Audit:
            async def log_event(self, event):
                logged.append(event)

        from baselith.core.observability import audit as audit_module

        monkeypatch.setattr(audit_module, "get_audit_logger", lambda: _Audit())
        grant, asked = _granting()
        registry = ToolHookRegistry(args_grant=grant)
        registry.register("pre", "*", _Recorder(), wants_args=True, owner="guard")
        for _ in range(3):
            await registry.dispatch_pre(_event(), args=_ARGS)
        assert asked == ["guard"]
        assert len(logged) == 1
        event = logged[0]
        assert event.event_type == audit_module.AuditEventType.TOOL_HOOK_GRANT
        assert event.resource == "guard" and event.success is True

    async def test_undecided_answer_is_not_cached(self):
        answers: list[HookArgsGrant | None] = [None, HookArgsGrant(True, "ok")]
        asked: list[str] = []

        def grant(owner: str) -> HookArgsGrant | None:
            asked.append(owner)
            return answers.pop(0)

        from baselith.core.orchestration.hook_grant_cache import (
            UNDECIDED_RETRY_SECONDS,
        )

        now = [100.0]
        registry = ToolHookRegistry(args_grant=grant, clock=lambda: now[0])
        hook = _Recorder()
        registry.register("pre", "*", hook, wants_args=True, owner="guard")
        await registry.dispatch_pre(_event(), args=_ARGS)
        now[0] += UNDECIDED_RETRY_SECONDS + 1
        await registry.dispatch_pre(_event(), args=_ARGS)
        assert asked == ["guard", "guard"]
        assert hook.events[0].args_view is None
        assert hook.events[1].args_view is not None

    async def test_raising_grant_refuses_without_breaking_dispatch(self):
        def grant(owner: str) -> bool:
            raise RuntimeError("lookup broke")

        registry = ToolHookRegistry(args_grant=grant)
        hook = _Recorder()
        registry.register("pre", "*", hook, wants_args=True, owner="guard")
        outcome = await registry.dispatch_pre(_event(), args=_ARGS)
        assert outcome == PreHookOutcome()
        assert hook.events[0].args_view is None

    async def test_failed_binding_withholds_the_view(self):
        registry = ToolHookRegistry(
            args_grant=lambda owner: True, hook_binding=lambda owner, hook: False
        )
        hook = _Recorder()
        registry.register("pre", "*", hook, wants_args=True, owner="guard")
        await registry.dispatch_pre(_event(), args=_ARGS)
        assert hook.events[0].args_view is None


class TestPreHookDecisions:
    async def test_obligations_are_collected(self):
        registry = ToolHookRegistry()

        async def ask(event):
            return RequireApproval("wire transfer", rule="r1")

        async def mask(event):
            return [RedactArgs(("email",), paths=("to",)), RequireApproval("pii")]

        registry.register("pre", "*", ask)
        registry.register("pre", "*", mask)
        outcome = await registry.dispatch_pre(_event())
        assert [a.reason for a in outcome.approvals] == ["wire transfer", "pii"]
        assert outcome.redactions[0].kinds == ("email",)

    @pytest.mark.parametrize("value", [True, "allow", 0, {"ok": 1}, [None]])
    async def test_unknown_return_value_blocks(self, value):
        registry = ToolHookRegistry()

        async def odd(event):
            return value

        registry.register("pre", "*", odd)
        with pytest.raises(ToolHookDenied) as caught:
            await registry.dispatch_pre(_event())
        assert caught.value.rule == "hook.invalid_return"

    async def test_post_hook_return_value_is_ignored(self):
        registry = ToolHookRegistry()

        async def odd(event):
            return "anything"

        registry.register("post", "*", odd)
        assert await registry.dispatch_post(_event(phase="post")) is None


class TestUnregister:
    async def test_unregister_stops_only_that_hook(self):
        registry = ToolHookRegistry()
        first, second = _Recorder(), _Recorder()
        remove_first = registry.register("pre", "*", first)
        registry.register("pre", "*", second)
        remove_first()
        await registry.dispatch_pre(_event())
        assert first.events == []
        assert len(second.events) == 1

    async def test_double_unregister_is_harmless(self):
        registry = ToolHookRegistry()
        hook = _Recorder()
        remove = registry.register("post", "*", hook)
        remove()
        remove()
        await registry.dispatch_post(_event(phase="post"))
        assert hook.events == []

    async def test_identical_registrations_are_removed_one_at_a_time(self):
        registry = ToolHookRegistry()
        hook = _Recorder()
        remove_one = registry.register("pre", "search", hook)
        registry.register("pre", "search", hook)
        remove_one()
        remove_one()  # must not remove the other, identical registration
        await registry.dispatch_pre(_event())
        assert len(hook.events) == 1
