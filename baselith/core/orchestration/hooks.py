"""Deterministic pre/post hooks around tool invocations.

Prompts can only *suggest* side effects ("always log writes", "lint after
editing"); a hook bus enforces them. Operators register async callables
matched by tool name (fnmatch glob); the enforcement chokepoint dispatches
``pre`` hooks before a gated tool runs, and the executors dispatch ``post``
hooks after an observation is produced.

Semantics are asymmetric by design:

- **pre** hooks decide. An exception raised by a pre-hook propagates and
  blocks the invocation (fail-closed) — :class:`ToolHookDenied` is the typed
  veto. A pre-hook may instead *return* obligations
  (:class:`RequireApproval`, :class:`RedactArgs`, or a list/tuple of them);
  ``None`` allows, and any other return value blocks the call.
- **post** hooks are observers: return values are ignored, exceptions are
  logged and swallowed, so a broken audit/lint hook can never break the
  agent loop.

**Argument views.** The raw arguments and observation never ride on the event.
A hook registered with ``wants_args=True`` and an ``owner`` receives a
redacted, bounded, deep-frozen ``args_view`` (and, on ``post``, a redacted
``result_view``) only when the registry's ``args_grant`` says that owner may
have them; every other hook gets ``None`` in both fields. The process-wide
default registry resolves the grant through
:func:`baselith.core.plugins.hook_grants.resolve_hook_args_grant` (a signed,
verified system plugin that declares ``permissions.tool_hooks: [args]`` and
that the operator granted ``tool_hooks.args``); a registry built without
``args_grant`` grants nobody.

Absent registry ⇒ no-op, matching every other primitive consulted by
:mod:`baselith.core.orchestration.enforcement`. A process-wide default registry is
available through :func:`get_tool_hook_registry`; a per-request registry can
be placed on the orchestration context under ``tool_hooks`` to override it.
"""

from __future__ import annotations

import asyncio
import dataclasses
import threading
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from fnmatch import fnmatch
from typing import Any, Literal

from baselith.core.observability.logging import get_logger
from baselith.core.orchestration.hook_decisions import (
    HookArgsGrant,
    PreHookOutcome,
    RedactArgs,
    RequireApproval,
    ToolHookDecision,
    ToolHookDenied,
    collect_pre_hook_result,
)
from baselith.core.orchestration.hook_grant_cache import GrantCache
from baselith.core.orchestration.hook_identity import (
    HookScope,
    current_hook_scope,
    hook_run_scope,
)
from baselith.core.orchestration.hook_views import (
    apply_redactions,
    build_args_view,
    build_args_view_status,
    build_result_view,
    build_result_view_status,
)

logger = get_logger(__name__)

HookPhase = Literal["pre", "post"]


@dataclass(frozen=True)
class ToolHookEvent:
    """What a hook learns about one tool invocation.

    Attributes:
        tool_name: Name of the tool being invoked.
        category: Autonomy category (``read_only`` … ``external_side_effect``).
        phase: ``pre`` (before execution) or ``post`` (after observation).
        tenant_id: Owning tenant, when known.
        args_digest: SHA-256 hex digest of the canonicalized arguments —
            never the raw arguments, which may hold secrets or PII.
        metadata: Phase-specific extras (e.g. ``ok``/``elapsed_ms`` on post).
        agent_id: The calling agent, when the call site knows it.
        run_id: The run the call belongs to, when the call site knows it.
        args_view: Redacted, bounded, deep-frozen copy of the arguments; set
            only for a hook that asked for it and whose owner is granted it.
        result_view: ``post`` only: redacted, bounded text of the
            observation, under the same grant.
        args_view_complete: ``False`` when anything of the arguments was cut,
            dropped, blanked or left out by a budget; ``None`` without a view.
        result_view_complete: The same for ``result_view``.
        user_id: Who the call is for, when the task acts under a principal.
        client_id: The client an agent delegation acts through, when there is one.
    """

    tool_name: str
    category: str = "read_only"
    phase: HookPhase = "pre"
    tenant_id: str | None = None
    args_digest: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    agent_id: str | None = None
    run_id: str | None = None
    args_view: Mapping[str, Any] | None = field(default=None, repr=False)
    result_view: str | None = field(default=None, repr=False)
    args_view_complete: bool | None = None
    result_view_complete: bool | None = None
    user_id: str | None = None
    client_id: str | None = None


ToolHook = Callable[[ToolHookEvent], Awaitable[ToolHookDecision]]
#: Decides whether ``owner`` may receive views: a :class:`HookArgsGrant` or a
#: ``bool`` is definitive, ``None`` means "cannot tell yet" (refused this time,
#: asked again later). Lifetimes: :mod:`baselith.core.orchestration.hook_grant_cache`.
ArgsGrant = Callable[[str], "HookArgsGrant | bool | None"]
#: Whether ``hook`` really is code of plugin ``owner`` (a registration names its
#: owner itself, so the claim is checked before a view is handed over).
HookBinding = Callable[[str, ToolHook], bool]


@dataclass(eq=False)
class _Registration:
    """One registered hook. Compared by identity, so unregistering removes
    exactly this registration and never an identical one made separately."""

    matcher: str
    hook: ToolHook
    wants_args: bool = False
    owner: str | None = None
    bound: bool | None = None


class _Views:
    """The views of one dispatch, each built at most once and only on demand."""

    def __init__(self, args: Any, result: Any) -> None:
        self._args = args
        self._result = result
        self._args_view: tuple[Mapping[str, Any] | None, bool | None] | None = None
        self._result_view: tuple[str | None, bool | None] | None = None

    def args_view(self) -> tuple[Mapping[str, Any] | None, bool | None]:
        if self._args_view is None:
            self._args_view = build_args_view_status(self._args)
        return self._args_view

    def result_view(self) -> tuple[str | None, bool | None]:
        if self._result_view is None:
            self._result_view = build_result_view_status(self._result)
        return self._result_view


class ToolHookRegistry:
    """Matcher-keyed registry of :data:`ToolHook` callables.

    Args:
        args_grant: Decides which owners may receive argument/result views.
            ``None`` (the default for a registry built by hand) grants nobody;
            passing one is the embedder's explicit opt-in.
        hook_binding: Optional check that a hook registered under ``owner``
            is that plugin's code; a hook failing it gets no view.
        clock: Monotonic seconds for the grant cache's lifetimes
            (:mod:`baselith.core.orchestration.hook_grant_cache`); tests only.
    """

    def __init__(
        self,
        *,
        args_grant: ArgsGrant | None = None,
        hook_binding: HookBinding | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._hooks: dict[HookPhase, list[_Registration]] = {"pre": [], "post": []}
        self._hook_binding = hook_binding
        self._grants = GrantCache(args_grant, clock)
        self._lock = threading.Lock()

    def register(
        self,
        phase: HookPhase,
        matcher: str,
        hook: ToolHook,
        *,
        wants_args: bool = False,
        owner: str | None = None,
    ) -> Callable[[], None]:
        """Attach ``hook`` to every tool whose name matches ``matcher``.

        Args:
            phase: ``pre`` (may decide) or ``post`` (observer).
            matcher: fnmatch glob against the tool name (``*``, ``db_*``).
            hook: Async callable receiving the :class:`ToolHookEvent`.
            wants_args: Ask for ``args_view`` / ``result_view``. Handed over
                only when ``owner`` is granted them.
            owner: The registering plugin's name; required with
                ``wants_args``.

        Returns:
            A callable that removes exactly this registration. Calling it
            again is a no-op.

        Raises:
            ValueError: ``wants_args`` without an ``owner``.
        """
        if wants_args and not owner:
            raise ValueError("a hook that wants argument views must name its owner")
        registration = _Registration(matcher, hook, wants_args, owner or None)
        with self._lock:
            self._hooks[phase].append(registration)

        def unregister() -> None:
            with self._lock:
                hooks = self._hooks[phase]
                for index, existing in enumerate(hooks):
                    if existing is registration:
                        del hooks[index]
                        return

        return unregister

    def _matching(self, phase: HookPhase, tool_name: str) -> list[_Registration]:
        with self._lock:
            registrations = list(self._hooks[phase])
        return [r for r in registrations if fnmatch(tool_name, r.matcher)]

    def forget_grant(self, owner: str) -> None:
        """Forget ``owner``'s grant and code bindings; the next dispatch re-checks.

        The plugin lifecycle calls this on the default registry when a plugin
        is unloaded, reloaded or disabled, so new code is verified before it
        receives a view.

        Args:
            owner: The plugin name hooks registered under.
        """
        self._grants.forget(owner)
        with self._lock:
            for registrations in self._hooks.values():
                for registration in registrations:
                    if registration.owner == owner:
                        registration.bound = None

    def tracked_grant_owners(self) -> int:
        """How many owners the grant cache remembers (diagnostics, tests)."""
        return self._grants.tracked()

    async def _sees_views(self, registration: _Registration) -> bool:
        if not registration.wants_args or registration.owner is None:
            return False
        if not await self._grants.granted(registration.owner):
            return False
        if self._hook_binding is None:
            return True
        if registration.bound is None:
            try:
                registration.bound = bool(
                    await asyncio.to_thread(
                        self._hook_binding, registration.owner, registration.hook
                    )
                )
            except Exception:
                logger.warning("tool_hook_binding_failed", exc_info=True)
                registration.bound = False
        return registration.bound

    async def _event_for(
        self, registration: _Registration, event: ToolHookEvent, views: _Views
    ) -> ToolHookEvent:
        """The event this hook may see: views only when asked for and granted."""
        if await self._sees_views(registration):
            args_view, args_complete = views.args_view()
            result_view, result_complete = (
                views.result_view() if event.phase == "post" else (None, None)
            )
            return dataclasses.replace(
                event,
                args_view=args_view,
                result_view=result_view,
                args_view_complete=args_complete,
                result_view_complete=result_complete,
            )
        if (
            event.args_view is None
            and event.result_view is None
            and event.args_view_complete is None
            and event.result_view_complete is None
        ):
            return event
        # A caller-built view is never trusted, and never reaches a hook that
        # was not granted one.
        return dataclasses.replace(
            event,
            args_view=None,
            result_view=None,
            args_view_complete=None,
            result_view_complete=None,
        )

    async def dispatch_pre(
        self, event: ToolHookEvent, *, args: Any = None
    ) -> PreHookOutcome:
        """Run matching pre-hooks and collect their obligations.

        Args:
            event: The invocation (no raw arguments on it).
            args: The real arguments, used only to build the view a granted
                hook receives.

        Returns:
            Every :class:`RequireApproval` / :class:`RedactArgs` returned.

        Raises:
            ToolHookDenied: A hook returned something that is not ``None``
                or an obligation.
            Exception: Whatever a hook raised (its veto).
        """
        approvals: list[RequireApproval] = []
        redactions: list[RedactArgs] = []
        views = _Views(args, None)
        for registration in self._matching("pre", event.tool_name):
            hook_event = await self._event_for(registration, event, views)
            result = await registration.hook(hook_event)
            collect_pre_hook_result(result, event.tool_name, approvals, redactions)
        return PreHookOutcome(tuple(approvals), tuple(redactions))

    async def dispatch_post(
        self, event: ToolHookEvent, *, args: Any = None, result: Any = None
    ) -> None:
        """Run matching post-hooks; failures are logged, never raised.

        Args:
            event: The finished invocation.
            args: The arguments the tool ran with (view source only).
            result: What the tool produced (view source only).
        """
        views = _Views(args, result)
        for registration in self._matching("post", event.tool_name):
            try:
                await registration.hook(
                    await self._event_for(registration, event, views)
                )
            except Exception as exc:
                logger.warning(
                    "tool_post_hook_failed tool=%s error=%s",
                    event.tool_name,
                    exc,
                )


def _takes_keyword(fn: Any, name: str) -> bool:
    import inspect

    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return name in params or any(
        p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
    )


async def dispatch_post_event(
    hooks: Any, event: ToolHookEvent, *, args: Any = None, result: Any = None
) -> None:
    """``hooks.dispatch_post`` with the view sources when the registry takes them.

    A duck-typed registry written before argument views takes the event only;
    it keeps receiving exactly that.

    Args:
        hooks: A :class:`ToolHookRegistry` or a compatible object.
        event: The finished invocation.
        args: The arguments the tool ran with.
        result: What the tool produced.
    """
    dispatch = hooks.dispatch_post
    if _takes_keyword(dispatch, "args") and _takes_keyword(dispatch, "result"):
        await dispatch(event, args=args, result=result)
    else:
        await dispatch(event)


def _default_args_grant(owner: str) -> HookArgsGrant | None:
    from baselith.core.plugins.hook_grants import resolve_hook_args_grant

    return resolve_hook_args_grant(owner)


def _default_hook_binding(owner: str, hook: ToolHook) -> bool:
    from baselith.core.plugins.hook_grants import hook_defined_by

    return hook_defined_by(owner, hook)


_default_registry: ToolHookRegistry | None = None


def get_tool_hook_registry() -> ToolHookRegistry:
    """Process-wide default registry (lazily created).

    Its argument-view grant is the plugin grant
    (:func:`baselith.core.plugins.hook_grants.resolve_hook_args_grant`).
    """
    global _default_registry
    if _default_registry is None:
        _default_registry = ToolHookRegistry(
            args_grant=_default_args_grant, hook_binding=_default_hook_binding
        )
    return _default_registry


def forget_tool_hook_grant(owner: str) -> None:
    """Forget ``owner``'s grant on the process-wide registry, if it exists.

    Called by the plugin lifecycle on unload, reload and disable. A registry
    an embedder built and placed on a context is the embedder's to manage
    (:meth:`ToolHookRegistry.forget_grant`).

    Args:
        owner: The plugin name.
    """
    if _default_registry is not None:
        _default_registry.forget_grant(owner)


def reset_tool_hook_registry() -> None:
    """Drop the default registry (tests / reconfiguration)."""
    global _default_registry
    _default_registry = None


__all__ = [
    "ArgsGrant",
    "HookArgsGrant",
    "HookBinding",
    "HookPhase",
    "HookScope",
    "PreHookOutcome",
    "RedactArgs",
    "RequireApproval",
    "ToolHook",
    "ToolHookDecision",
    "ToolHookDenied",
    "ToolHookEvent",
    "ToolHookRegistry",
    "apply_redactions",
    "build_args_view",
    "build_args_view_status",
    "build_result_view",
    "build_result_view_status",
    "current_hook_scope",
    "dispatch_post_event",
    "forget_tool_hook_grant",
    "get_tool_hook_registry",
    "hook_run_scope",
    "reset_tool_hook_registry",
]
