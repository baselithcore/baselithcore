"""Post-hook dispatch for :class:`~baselith.core.orchestration.parallel.ParallelToolExecutor`.

Split from :mod:`baselith.core.orchestration.parallel` (module size cap).
"""

from __future__ import annotations

from typing import Any

from baselith.core.observability.logging import get_logger

logger = get_logger(__name__)

__all__ = ["dispatch_parallel_post"]


async def dispatch_parallel_post(
    hooks: Any | None,
    tool_name: str,
    category: str,
    *,
    ok: bool,
    elapsed_ms: float,
    args: Any | None = None,
    result: Any | None = None,
    tenant_id: str | None = None,
    agent_id: str | None = None,
    run_id: str | None = None,
) -> None:
    """Fire ``post`` hooks for a finished parallel call.

    Post hooks are observers by contract (the registry swallows their
    failures), so this never affects the tool's result. Without it the
    deterministic side-effect bus was write-only: operators could register
    "always audit writes" hooks that core never called.

    Args:
        hooks: The executor's registry; the process-wide one when ``None``.
        tool_name: The tool that ran.
        category: Its registered autonomy category.
        ok: Whether it succeeded.
        elapsed_ms: Its wall-clock duration.
        args: The parameters the tool ran with (digest and view source).
        result: The tool's own return value, before sanitising (view
            source), or the error text.
        tenant_id: The tenant the call was gated under.
        agent_id: The executor's agent; the ambient hook scope's when None.
        run_id: The executor's run-level id; the ambient hook scope's when
            None (:func:`~baselith.core.orchestration.hook_identity.resolve_hook_identity`).
    """
    from baselith.core.orchestration.hook_identity import (
        principal_identity,
        resolve_hook_identity,
    )
    from baselith.core.orchestration.hook_views import args_digest
    from baselith.core.orchestration.hooks import (
        ToolHookEvent,
        dispatch_post_event,
        get_tool_hook_registry,
    )

    registry = hooks if hooks is not None else get_tool_hook_registry()
    agent_id, run_id = resolve_hook_identity(agent_id, run_id)
    user_id, client_id = principal_identity()
    try:
        await dispatch_post_event(
            registry,
            ToolHookEvent(
                tool_name=tool_name,
                category=category,
                phase="post",
                tenant_id=tenant_id,
                args_digest=args_digest(args) if args is not None else None,
                metadata={"ok": ok, "elapsed_ms": round(elapsed_ms, 3)},
                agent_id=agent_id,
                run_id=run_id,
                user_id=user_id,
                client_id=client_id,
            ),
            args=args,
            result=result,
        )
    except Exception:  # pragma: no cover - observers never break a tool
        logger.debug("tool_post_hook_dispatch_failed", exc_info=True)
