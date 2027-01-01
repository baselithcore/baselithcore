"""How the chat routes report a run that failed.

``/chat`` has always answered a failed run with **200** and the failure notice
as ``answer``, and ``/chat/stream`` with the same notice as its last ``data:``
frame. ``error`` and ``error_code`` in the body tell the two apart. With
``CHAT_ERROR_STATUS_CODES`` on (off by default for one minor release, the
default from 2.0) the protocol says so too:

====================== ======== =================================================
``error_code``         ``/chat`` Meaning
====================== ======== =================================================
``budget_exceeded``    429      A token, cost, graph or SQL cap stopped the run.
``provider_unavailable`` 503    The model, or a service the answer needs, is down.
``run_failed``         500      Anything else.
====================== ======== =================================================

and the stream ends with an ``event: error`` frame carrying the code. A request
the guardrails refused (``input_blocked``) or that no handler can serve
(``invalid_request``) got an answer about itself, not a failure of the service:
it stays **200**.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Final

from fastapi import Request
from fastapi.responses import JSONResponse

from baselith.core.api.errors import problem_response
from baselith.core.config import get_app_config
from baselith.core.middleware.cost_control import WORK_DONE_SCOPE_KEY
from baselith.core.models.chat import ChatResponse
from baselith.core.observability.setup import request_id_ctx
from baselith.core.orchestration.run_failure import (
    BUDGET_EXCEEDED,
    PROVIDER_UNAVAILABLE,
    REQUEST_REFUSALS,
)
from baselith.core.utils import jsoncodec
from baselith.plugins.api_routers.routes._sse import run_id_header

__all__ = [
    "failed_run_problem",
    "sse_error_event",
    "stream_failure",
    "stream_failure_code",
]

# In-band failure notice. Response headers are long gone by the time a provider
# read fails mid-stream, so a 200 that simply stops is indistinguishable from a
# dropped socket. The payload is a fixed JSON object — a stable ``code``, the
# fixed ``detail`` and the ``request_id`` an operator greps the log for: the
# exception text can carry provider detail, prompt fragments or credentials,
# and it is already in the log, keyed by that request id.
SSE_ERROR_CODE: Final = "stream_failed"
SSE_ERROR_DETAIL: Final = "stream failed"

_FAILURES: Final[dict[str, tuple[int, str]]] = {
    BUDGET_EXCEEDED: (429, "Request budget exceeded for this deployment."),
    PROVIDER_UNAVAILABLE: (503, "The model provider is unavailable; retry later."),
}
_OTHER_FAILURE: Final = (500, "The request could not be completed.")


def _status_codes_enabled() -> bool:
    # ``is True``: test doubles stub the config with a mock or a partial namespace.
    return getattr(get_app_config(), "chat_error_status_codes", False) is True


def failed_run_problem(
    result: ChatResponse, request: Request, run_id: str
) -> JSONResponse | None:
    """The problem document of a failed run, ``None`` to answer 200 as usual.

    The run did work before it failed, so its quota unit stays spent: the
    request is marked for :class:`~baselith.core.middleware.quota.QuotaMiddleware`,
    which refunds a 429 or a 5xx it cannot tell from a refusal.

    Args:
        result: What the chat service returned.
        request: The HTTP request.
        run_id: The run, named in the body and in ``X-Baselith-Run-Id``.
    """
    if (
        not result.error
        or result.error_code in REQUEST_REFUSALS
        or not _status_codes_enabled()
    ):
        return None
    code = result.error_code or "run_failed"
    status, detail = _FAILURES.get(code, _OTHER_FAILURE)
    request.scope[WORK_DONE_SCOPE_KEY] = True
    return problem_response(
        status_code=status,
        code=code,
        detail=detail,
        instance=request.url.path,
        extra={"run_id": run_id},
        headers=run_id_header(run_id),
    )


def stream_failure_code(stream: Any) -> str | None:
    """The code a drained chat stream ends on when its run failed.

    ``None`` for an answer, a refused request, or while the status codes are off.
    """
    code = getattr(stream, "error_code", None)
    if not isinstance(code, str) or code in REQUEST_REFUSALS:
        return None
    return code if _status_codes_enabled() else None


def stream_failure(stream: Any) -> Callable[[], str | None]:
    """:func:`stream_failure_code` bound to ``stream``, to ask once it ended."""
    return lambda: stream_failure_code(stream)


def sse_error_event(event_id: int | None = None, code: str | None = None) -> str:
    """Render the in-band ``event: error`` frame.

    Args:
        event_id: The event's ``id:`` field, when the stream numbers events.
        code: The failed run's code; the generic one when the stream broke.
    """
    detail = (
        SSE_ERROR_DETAIL if code is None else _FAILURES.get(code, _OTHER_FAILURE)[1]
    )
    payload = jsoncodec.dumps(
        {
            "code": code or SSE_ERROR_CODE,
            "detail": detail,
            "request_id": request_id_ctx.get(None),
        }
    ).decode()
    id_line = f"id: {event_id}\n" if event_id is not None else ""
    return f"{id_line}event: error\ndata: {payload}\n\n"
