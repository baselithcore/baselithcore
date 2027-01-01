"""WebSocket chat endpoint.

Persistent conversational channel over one connection: the client sends
``{"query": ..., "conversation_id": ...}`` frames and receives
``{"type": "chunk"|"final"|"error", ...}`` frames per turn. SSE
(``POST /chat/stream``) remains the one-shot streaming surface.

Authorization is the REST chat gate, not a weaker look-alike: the handshake
runs the same ``require_user`` policy as ``POST /chat`` (same credentials —
``Authorization: Bearer ...``/``ApiKey ...`` or ``x-api-key`` — same allowed
roles, same per-identity rate limit and the same per-IP throttle on failed
credentials), and a rejected handshake is closed with **4401**/**4403**/
**4429** before any model spend. The gate runs again on *every turn*, so one
WebSocket turn is metered exactly like one REST request: a rate-limited turn
costs an error frame (the connection survives), while a credential that
expired or was revoked mid-session closes the socket. The HTTP body-size,
quota and cost-control middlewares do not see WebSocket scopes, so the per-turn
gate is what keeps a long-lived connection from becoming an unmetered channel.
It therefore does what those middlewares do for a request, once per turn:

* **Quota.** With ``QUOTAS_ENABLED`` a turn takes one unit from the caller's
  identity *and* tenant budgets (the middleware's own atomic store call). A turn
  over budget costs an ``error`` frame carrying ``retry_after`` (the connection
  survives, as for a rate-limited turn); a quota store that cannot answer refuses
  the turn rather than admitting it unmetered. The unit is given back when the
  turn did no work (the chat service failed before it produced a stream) and kept
  otherwise, however the turn ends.
* **Cost budget.** A fresh per-turn cost context is opened, so the token,
  graph-query and hop ceilings apply to a socket as they do to a request; a turn
  that breaches one ends with a generic ``error`` frame (never the thresholds).

An inbound frame is bounded (:data:`MAX_FRAME_CHARS`) *before* it is parsed, and
a frame that is not a JSON object costs an ``error`` frame, not the connection.
Cross-site WebSocket hijacking is rejected upstream by the CSWSH origin guard
in :mod:`baselith.core.middleware.csrf`. Each turn's stream goes through the same
size guards and the same wall-clock budget (``CHAT_STREAM_TIMEOUT_SECONDS``)
as the SSE surface, and is closed on every exit — a disconnect included — so
the LLM call behind it is released.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator
from typing import Any

from fastapi import APIRouter, HTTPException, WebSocket, WebSocketDisconnect

from baselith.core.auth import InsufficientScopeError
from baselith.core.auth.scopes import SCOPE_CHAT_WRITE
from baselith.core.middleware.cost_control import (
    BUDGET_EXCEEDED_DETAIL,
    BudgetExceededError,
    cost_controller,
)
from baselith.core.middleware.quota import (
    QuotaTicket,
    QuotaUnavailableError,
    consume_quota_turn,
    quota_retry_after,
    refund_quota_turn,
)
from baselith.core.middleware.scope_gate import enforce_scoped_capability
from baselith.core.observability.logging import get_logger
from baselith.core.quotas.manager import QuotaExceededError

logger = get_logger(__name__)

router = APIRouter(tags=["chat"])

#: Close codes for a rejected handshake (4000-range = app-defined). The
#: HTTP status the gate would have answered with, offset by 4000, so a client
#: can tell "log in again" (4401) from "slow down" (4429).
WS_CLOSE_UNAUTHENTICATED = 4401
WS_CLOSE_FORBIDDEN = 4403
WS_CLOSE_RATE_LIMITED = 4429
#: Gate failure that is neither a credential nor a quota problem (e.g. the
#: fail-closed 503 when the shared limiter store is down).
WS_CLOSE_UNAVAILABLE = 4503

#: Roles admitted to chat — identical to ``baselith.core.middleware.require_user``.
_CHAT_ROLES = frozenset({"user", "admin", "job", "scoped"})

#: Cap on one inbound query frame — ``ChatRequest``'s own ``max_length``, so
#: an oversized frame is rejected with an error frame (REST parity: never
#: silently truncated).
MAX_QUERY_CHARS = 8000

#: Cap on one inbound frame, checked before the JSON parser sees it. A legitimate
#: frame is a ``query`` of at most :data:`MAX_QUERY_CHARS` (a character can cost
#: up to twelve bytes escaped as a surrogate pair) plus a short ``conversation_id``,
#: so this is generous; anything larger is refused outright (close code 1009).
#: The ASGI server's own ``--ws-max-size`` (``UVICORN_WS_MAX_SIZE``) bounds what
#: is *read*; this bounds what is *parsed*, whatever the deployment passed.
MAX_FRAME_CHARS = 128 * 1024

#: WebSocket "Message Too Big" close code (RFC 6455).
WS_CLOSE_TOO_BIG = 1009

#: ``retry_after`` of a turn refused because the quota store is down (the
#: middleware's ``Retry-After`` for the same condition).
_QUOTA_STORE_RETRY_AFTER = "5"


def _get_security_manager() -> Any:
    from baselith.core.middleware.security import get_security_manager

    return get_security_manager()


def _get_chat_service() -> Any:
    from baselith.core.chat import chat_service

    return chat_service


def _close_code(status_code: int) -> int:
    """Map the gate's HTTP status to the app-defined close code."""
    if status_code == 401:
        return WS_CLOSE_UNAUTHENTICATED
    if status_code == 403:
        return WS_CLOSE_FORBIDDEN
    if status_code == 429:
        return WS_CLOSE_RATE_LIMITED
    return WS_CLOSE_UNAVAILABLE


async def _enforce(websocket: WebSocket) -> str:
    """Run the REST chat gate on this connection; returns the matched role.

    A ``WebSocket`` is a Starlette ``HTTPConnection`` (headers, client,
    state, url), which is all ``enforce_auth`` reads — so the WebSocket
    surface shares the policy object instead of re-implementing it. Raises
    ``HTTPException`` exactly as the REST dependency would.
    """
    manager = _get_security_manager()
    role: str = await manager.enforce_auth(
        websocket,
        allowed_roles=_CHAT_ROLES,
        limit_per_minute=manager.config.rate_limit_user_per_minute,
    )
    try:
        enforce_scoped_capability(websocket, role, SCOPE_CHAT_WRITE)
    except InsufficientScopeError as exc:
        raise HTTPException(status_code=403, detail="Forbidden") from exc
    return role


def _stream_timeout_seconds() -> float:
    """The SSE surface's per-response wall-clock budget, shared by each turn."""
    from baselith.core.config import get_app_config
    from baselith.plugins.api_routers.routes.chat import DEFAULT_STREAM_TIMEOUT_SECONDS

    return float(
        getattr(
            get_app_config(),
            "chat_stream_timeout_seconds",
            DEFAULT_STREAM_TIMEOUT_SECONDS,
        )
    )


async def _relay_turn(
    websocket: WebSocket, source: AsyncIterator[str], timeout_seconds: float
) -> None:
    """Send one turn's chunks, bounded by the clock, and always close ``source``.

    Mirrors ``sse_stream``: a stalled provider used to hold the turn (and the
    connection) open forever, and a client that disconnected mid-turn left the
    upstream generator — and the LLM call behind it — running until garbage
    collection.
    """
    deadline = time.monotonic() + timeout_seconds
    iterator = source.__aiter__()
    try:
        while True:
            remaining = deadline - time.monotonic()
            try:
                if remaining <= 0:
                    raise TimeoutError
                chunk = await asyncio.wait_for(iterator.__anext__(), remaining)
            except StopAsyncIteration:
                break
            except TimeoutError:
                logger.warning(
                    "chat_ws_stream_timeout", extra={"timeout_seconds": timeout_seconds}
                )
                await websocket.send_json(
                    {"type": "error", "detail": "stream timed out"}
                )
                break
            await websocket.send_json({"type": "chunk", "content": chunk})
    finally:
        await _aclose_quietly(iterator)


async def _aclose_quietly(stream: Any) -> None:
    """Close an async generator on any exit path, WebSocketDisconnect included.

    A source already finished or cancelled by the timeout may raise from
    ``aclose``; that must not mask the exit reason, so it is logged, not raised.
    """
    aclose = getattr(stream, "aclose", None)
    if aclose is not None:
        try:
            await aclose()
        except Exception:
            logger.debug("chat_ws_source_close_failed", exc_info=True)


def _user_id(websocket: WebSocket) -> str:
    user = getattr(websocket.state, "user", None)
    return getattr(user, "user_id", "anonymous")


async def _receive_frame(websocket: WebSocket) -> str | bytes:
    """The next inbound frame, raw: nothing is parsed or decoded here.

    Raises:
        WebSocketDisconnect: The peer closed the connection.
    """
    message = await websocket.receive()
    if message["type"] == "websocket.disconnect":
        raise WebSocketDisconnect(message.get("code", 1000), message.get("reason"))
    text: str | None = message.get("text")
    return text if text is not None else (message.get("bytes") or b"")


def _parse_frame(raw: str) -> dict[str, Any] | None:
    """``raw`` as a JSON object, or ``None`` when it is anything else."""
    try:
        payload = json.loads(raw)
    except (ValueError, RecursionError):
        # RecursionError: a frame of 100 000 ``[`` is under the size cap yet
        # nests deeper than the parser's stack allows.
        return None
    return payload if isinstance(payload, dict) else None


def _error_frame(detail: Any, retry_after: Any = None) -> dict[str, Any]:
    """An ``error`` frame; ``retry_after`` (seconds, as a string) when known."""
    frame: dict[str, Any] = {"type": "error", "detail": detail}
    if retry_after is not None:
        frame["retry_after"] = retry_after
    return frame


async def _take_quota(websocket: WebSocket) -> tuple[bool, QuotaTicket | None]:
    """Take this turn's quota unit; returns ``(admitted, ticket)``.

    A refusal has already been answered with an ``error`` frame, and nothing was
    consumed.
    """
    try:
        return True, await consume_quota_turn(getattr(websocket.state, "user", None))
    except QuotaExceededError as exc:
        await websocket.send_json(
            _error_frame(
                f"Quota exceeded for the {exc.window.value} window",
                str(quota_retry_after(exc)),
            )
        )
    except QuotaUnavailableError:
        await websocket.send_json(
            _error_frame("Quota service unavailable", _QUOTA_STORE_RETRY_AFTER)
        )
    return False, None


async def _stream_turn(
    websocket: WebSocket,
    chat_service: Any,
    request: Any,
    ticket: QuotaTicket | None,
) -> None:
    """Run one admitted turn: chunks, then ``final`` (or an ``error`` frame).

    A run that failed ends on ``final`` like an answer, or on an ``error`` frame
    with its ``code`` under ``CHAT_ERROR_STATUS_CODES``.

    Opens the turn's cost context first, so the budget ceilings apply. A breach
    ends the turn with a generic frame and keeps the quota unit (the budget was
    spent). A failure before the service produced a stream did no work: the unit
    is given back and the failure propagates as it always has.
    """
    from baselith.plugins.api_routers.routes._outcome import stream_failure_code
    from baselith.plugins.api_routers.routes.chat import (
        STREAM_MAX_BYTES,
        STREAM_MAX_CHUNK_BYTES,
        bounded_stream,
    )

    cost_controller.initialize()
    try:
        stream = await chat_service.handle_chat_stream_async(request)
    except BudgetExceededError as exc:
        await _refuse_over_budget(websocket, exc)
        return
    except BaseException:
        await refund_quota_turn(ticket)
        raise
    try:
        await _relay_turn(
            websocket,
            bounded_stream(stream, STREAM_MAX_BYTES, STREAM_MAX_CHUNK_BYTES),
            _stream_timeout_seconds(),
        )
    except BudgetExceededError as exc:
        await _refuse_over_budget(websocket, exc)
        return
    finally:
        # Closing the size-guard wrapper does not close the generator it
        # iterates, so the upstream is closed explicitly.
        await _aclose_quietly(stream)
    if (code := stream_failure_code(stream)) is not None:
        await websocket.send_json({**_error_frame("run failed"), "code": code})
        return
    await websocket.send_json({"type": "final"})


async def _refuse_over_budget(websocket: WebSocket, exc: BudgetExceededError) -> None:
    """End a turn that breached a cost ceiling, without naming the threshold."""
    logger.warning("chat_ws_budget_exceeded", extra={"reason": str(exc)})
    await websocket.send_json(_error_frame(BUDGET_EXCEEDED_DETAIL))


@router.websocket("/chat/ws")
async def chat_ws(websocket: WebSocket) -> None:
    """Conversational WebSocket: one authenticated connection, many turns."""
    try:
        await _enforce(websocket)
    except HTTPException as exc:
        # Close BEFORE accept: the handshake is rejected outright, with the
        # gate's generic detail (never the discriminating reason).
        await websocket.close(code=_close_code(exc.status_code), reason=str(exc.detail))
        return

    await websocket.accept()
    from pydantic import ValidationError

    from baselith.core.models.chat import ChatRequest

    chat_service = _get_chat_service()
    try:
        while True:
            raw = await _receive_frame(websocket)
            # Size first, parse never: an oversized frame is refused on its
            # length alone, before it costs a gate check or a parse.
            if len(raw) > MAX_FRAME_CHARS:
                await websocket.close(code=WS_CLOSE_TOO_BIG, reason="frame too large")
                return
            # Re-run the gate per turn: one turn is metered like one REST
            # request (per-identity limit), and a credential revoked or
            # expired mid-session stops being honoured at the next turn.
            try:
                await _enforce(websocket)
            except HTTPException as exc:
                if exc.status_code == 429:
                    retry_after = (exc.headers or {}).get("Retry-After")
                    await websocket.send_json(_error_frame(exc.detail, retry_after))
                    continue
                await websocket.close(
                    code=_close_code(exc.status_code), reason=str(exc.detail)
                )
                return
            if isinstance(raw, bytes):
                await websocket.send_json(
                    _error_frame("binary frames are not supported")
                )
                continue
            payload = _parse_frame(raw)
            if payload is None:
                await websocket.send_json(_error_frame("frame must be a JSON object"))
                continue
            query = str(payload.get("query") or "").strip()
            if not query:
                await websocket.send_json(_error_frame("query is required"))
                continue
            if len(query) > MAX_QUERY_CHARS:
                await websocket.send_json(
                    _error_frame(f"query exceeds {MAX_QUERY_CHARS} characters")
                )
                continue
            try:
                request = ChatRequest(
                    query=query,
                    conversation_id=payload.get("conversation_id"),
                )
            except ValidationError as exc:
                # A malformed frame must cost one error frame, never the
                # connection.
                await websocket.send_json(
                    _error_frame(f"invalid request: {exc.error_count()} field error(s)")
                )
                continue
            # Last, so a frame that does no work burns no budget: the unit is
            # taken for a turn that is about to run.
            admitted, ticket = await _take_quota(websocket)
            if not admitted:
                continue
            await _stream_turn(websocket, chat_service, request, ticket)
    except WebSocketDisconnect:
        logger.debug("chat_ws_disconnected", extra={"user_id": _user_id(websocket)})


__all__ = ["router"]
