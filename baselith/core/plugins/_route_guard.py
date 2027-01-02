"""Stops the routes of a plugin that is not in service.

A route stays in the application's table for the life of the process, so what a
plugin mounted is still matched after it is disabled. Every route it adds is
therefore wrapped: one state lookup per request, before the plugin's code runs.

An HTTP request is answered ``503`` with the code ``plugin_unavailable``. A
WebSocket handshake is refused the same way; a connection that is already open
is closed at its next message. A response already being sent is not cut off.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

from starlette.types import Message, Receive, Scope, Send

from .lifecycle import PluginState

#: ``(app.state, plugin name) -> may the plugin answer?``
Serving = Callable[[Any, str], bool]

#: WebSocket close code "try again later".
_WS_TRY_AGAIN = 1013
_GUARDED = "_baselith_plugin_guard"


def is_active(state: Any, plugin_name: str) -> bool:
    """Whether the plugin is running: what its routers need."""
    lifecycle = getattr(state, "lifecycle_manager", None)
    return lifecycle is None or bool(lifecycle.is_active(plugin_name))


def is_in_service(state: Any, plugin_name: str) -> bool:
    """Whether no operator took the plugin out of service.

    The rule for static assets and for what ``setup_app_middleware`` mounts:
    both are served before the plugin is activated.
    """
    registry = getattr(state, "plugin_registry", None)
    return registry is None or not registry.is_suppressed(plugin_name)


@contextmanager
def guard_new_routes(app: Any, plugin_name: str, serving: Serving) -> Iterator[None]:
    """Guard every route added to ``app`` inside the block.

    Args:
        app: The application the plugin mounts on.
        plugin_name: The plugin's manifest name.
        serving: The rule that decides whether the routes answer.
    """
    # The objects, not only their ids: an id is reused once its object is gone.
    before = list(app.router.routes)
    known = {id(route) for route in before}
    try:
        yield
    finally:
        for route in app.router.routes:
            if id(route) not in known:
                _guard(route, plugin_name, serving)


def _guard(route: Any, plugin_name: str, serving: Serving) -> None:
    """Wrap one route's ``handle`` with the state check."""
    if getattr(route, _GUARDED, False):
        return
    setattr(route, _GUARDED, True)
    handle = route.handle

    async def guarded(scope: Scope, receive: Receive, send: Send) -> None:
        state = scope["app"].state
        if not serving(state, plugin_name):
            await _refuse(scope, send, state, plugin_name)
            return
        if scope["type"] == "websocket":
            receive, send = _close_when_stopped(
                receive, send, lambda: serving(state, plugin_name)
            )
        await handle(scope, receive, send)

    route.handle = guarded

    # FastAPI matches the routes of ``router.frontend()`` on their own, after
    # every other route, without going through the included router's ``handle``.
    low_priority = getattr(route, "effective_low_priority_routes", None)
    if low_priority is None:
        return

    def guarded_low_priority() -> Any:
        contexts = low_priority()
        for context in contexts:
            _guard(
                context.starlette_route or context.original_route, plugin_name, serving
            )
        return contexts

    route.effective_low_priority_routes = guarded_low_priority


async def _refuse(scope: Scope, send: Send, state: Any, plugin_name: str) -> None:
    """Answer for a plugin that is not in service."""
    from fastapi import HTTPException

    lifecycle = getattr(state, "lifecycle_manager", None)
    current = lifecycle.get_state(plugin_name) if lifecycle is not None else None
    reason = "disabled" if current == PluginState.DISABLED else "not running"
    message = f"Plugin '{plugin_name}' is {reason}."
    if scope["type"] == "websocket" and "websocket.http.response" not in scope.get(
        "extensions", {}
    ):
        # The server cannot send an HTTP response to a handshake: it turns this
        # close into its own refusal.
        await send(
            {"type": "websocket.close", "code": _WS_TRY_AGAIN, "reason": message}
        )
        return
    raise HTTPException(
        status_code=503, detail={"code": "plugin_unavailable", "message": message}
    )


def _close_when_stopped(
    receive: Receive, send: Send, running: Callable[[], bool]
) -> tuple[Receive, Send]:
    """Close an accepted WebSocket at its first message after the plugin stopped."""
    closed = False

    async def close() -> None:
        nonlocal closed
        if not closed:
            closed = True
            await send({"type": "websocket.close", "code": _WS_TRY_AGAIN})

    async def guarded_receive() -> Message:
        message = await receive()
        if message["type"] == "websocket.disconnect" or running():
            return message
        await close()
        return {"type": "websocket.disconnect", "code": _WS_TRY_AGAIN}

    async def guarded_send(message: Message) -> None:
        if not closed and running():
            await send(message)
            return
        await close()
        if message["type"] != "websocket.close":
            # What a server raises for a send on a closed connection.
            raise OSError("the plugin is no longer running")

    return guarded_receive, guarded_send


__all__ = ["guard_new_routes", "is_active", "is_in_service"]
