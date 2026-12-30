"""Run methods of both clients: live events, state history and cancellation.

``/runs/...`` is the operator's surface (admin Basic credentials);
``/agent/runs/...`` is the same feed, a cancel and a way to add to the request for
the user who started the run, behind the credentials ``chat`` takes.
"""

from __future__ import annotations

from typing import AsyncIterator, Callable, Iterator

import httpx

from ._base import _asse_body, _AsyncBase, _sse_body, _SyncBase
from ._sse import _aiter_run_events, _iter_run_events
from .models import RunCancelResult, RunEvent, RunHistoryPage, RunMessageResult


def notify_run_id(
    response: httpx.Response, on_run_id: Callable[[str], None] | None
) -> None:
    """Hand the run named by a chat response's header to the caller."""
    run_id = response.headers.get("X-Baselith-Run-Id")
    if on_run_id is not None and run_id:
        on_run_id(run_id)


class RunsMixin(_SyncBase):
    """Run methods of :class:`~baselith_sdk.BaselithClient`."""

    # --- Any run (operator) ---
    def stream_run_events(
        self, run_id: str, *, last_event_id: str | None = None
    ) -> Iterator[RunEvent]:
        """Stream a run's structured events (SSE) until its terminal event.

        The run must exist (an unknown run id is a 404). After a dropped
        connection pass the ``id`` of the last event you hold as
        ``last_event_id``: a server with the Redis run-events bridge first sends
        what followed it (or all it keeps, without one), possibly repeating an
        event under the same ``id``; any other server starts at the moment of
        attachment. A finished or paused run ends the feed with its outcome.
        """
        events_url = self._url("/runs/{run_id}/events", path_params={"run_id": run_id})
        kw = self._stream_kwargs(self._stream_headers(last_event_id))
        with self._http.stream("GET", events_url, **kw) as r:
            yield from _iter_run_events(_sse_body(r))

    def get_run_history(
        self, run_id: str, *, limit: int | None = None, cursor: str | None = None
    ) -> RunHistoryPage:
        """One page of a run's version-ascending snapshot summaries."""
        resp = self._request(
            "GET",
            "/runs/{run_id}/history",
            path_params={"run_id": run_id},
            params={"limit": limit, "cursor": cursor},
        )
        return RunHistoryPage.model_validate(resp.json())

    # --- Runs the calling user started ---
    def attach_run(
        self, run_id: str, *, last_event_id: str | None = None
    ) -> Iterator[RunEvent]:
        """Follow a run you started (SSE) until its terminal event.

        The feed of :meth:`stream_run_events` behind the credentials ``chat``
        takes. A run you did not start is a 404, as an unknown one is. Leaving
        the loop does not stop the run; :meth:`cancel_run` does.
        """
        events_url = self._url(
            "/agent/runs/{run_id}/events", path_params={"run_id": run_id}
        )
        kw = self._stream_kwargs(self._stream_headers(last_event_id))
        with self._http.stream("GET", events_url, **kw) as r:
            yield from _iter_run_events(_sse_body(r))

    def cancel_run(self, run_id: str, *, reason: str | None = None) -> RunCancelResult:
        """Stop a run you started. Idempotent, so it is retried like a read.

        ``cancel_requested`` means the executing task was told to stop: the
        run's feed then ends on ``error`` with ``cancelled``.
        """
        resp = self._request(
            "POST",
            "/agent/runs/{run_id}/cancel",
            path_params={"run_id": run_id},
            json={"reason": reason},
        )
        return RunCancelResult.model_validate(resp.json())

    def message_run(
        self, run_id: str, message: str, *, idempotency_key: str | None = None
    ) -> RunMessageResult:
        """Tell a run you started something while it works.

        The agent reads it before its next model call, or before it answers. The
        feed of :meth:`attach_run` then carries a ``UserMessageEvent`` with the
        returned ``message_id``; a run that ends without it did not read it.

        Auto ``Idempotency-Key``; never re-sent after a timeout or ``5xx``.
        """
        resp = self._request(
            "POST",
            "/agent/runs/{run_id}/messages",
            path_params={"run_id": run_id},
            json={"message": message},
            **self._unsafe_call(idempotency_key),
        )
        return RunMessageResult.model_validate(resp.json())


class AsyncRunsMixin(_AsyncBase):
    """Run methods of :class:`~baselith_sdk.AsyncBaselithClient`."""

    # --- Any run (operator) ---
    async def stream_run_events(
        self, run_id: str, *, last_event_id: str | None = None
    ) -> AsyncIterator[RunEvent]:
        events_url = self._url("/runs/{run_id}/events", path_params={"run_id": run_id})
        kw = self._stream_kwargs(self._stream_headers(last_event_id))
        async with self._http.stream("GET", events_url, **kw) as r:
            async for event in _aiter_run_events(await _asse_body(r)):
                yield event

    async def get_run_history(
        self, run_id: str, *, limit: int | None = None, cursor: str | None = None
    ) -> RunHistoryPage:
        resp = await self._request(
            "GET",
            "/runs/{run_id}/history",
            path_params={"run_id": run_id},
            params={"limit": limit, "cursor": cursor},
        )
        return RunHistoryPage.model_validate(resp.json())

    # --- Runs the calling user started ---
    async def attach_run(
        self, run_id: str, *, last_event_id: str | None = None
    ) -> AsyncIterator[RunEvent]:
        events_url = self._url(
            "/agent/runs/{run_id}/events", path_params={"run_id": run_id}
        )
        kw = self._stream_kwargs(self._stream_headers(last_event_id))
        async with self._http.stream("GET", events_url, **kw) as r:
            async for event in _aiter_run_events(await _asse_body(r)):
                yield event

    async def cancel_run(
        self, run_id: str, *, reason: str | None = None
    ) -> RunCancelResult:
        resp = await self._request(
            "POST",
            "/agent/runs/{run_id}/cancel",
            path_params={"run_id": run_id},
            json={"reason": reason},
        )
        return RunCancelResult.model_validate(resp.json())

    async def message_run(
        self, run_id: str, message: str, *, idempotency_key: str | None = None
    ) -> RunMessageResult:
        resp = await self._request(
            "POST",
            "/agent/runs/{run_id}/messages",
            path_params={"run_id": run_id},
            json={"message": message},
            **self._unsafe_call(idempotency_key),
        )
        return RunMessageResult.model_validate(resp.json())
