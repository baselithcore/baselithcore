"""Deterministic per-request counters.

Wall-clock numbers move with the machine; **counts do not**. These counters are
what the bench budget gates, because "this request now makes one Redis round
trip fewer" is a fact and "this request is 7% faster" is weather.

Everything is installed by patching a seam *before the application is imported*,
so a call is counted wherever the application makes it:

``log_records``       every record that reaches a logger's ``handle`` (i.e. that
                      passed its level check), plus the loggers that emitted it
``spans``             spans started on the core tracer and on OpenTelemetry's
                      no-op / SDK tracers (a disabled tracer still costs a call)
``thread_hops``       work handed to another thread: ``run_in_executor`` (and so
                      ``asyncio.to_thread``) and ``anyio.to_thread.run_sync``
``db_calls``          ``execute`` on psycopg connections and cursors (zero when
                      Postgres is off - which is itself the assertion)
``audit_events``      events fanned out by ``AuditLogger.log_event``
``redis_*``           see :mod:`benchmarks._fake_redis`
``modules``           ``len(sys.modules)``; the delta across a request is the
                      number of modules imported lazily while serving it
"""

from __future__ import annotations

import functools
import logging
import sys
from collections import Counter
from typing import Any

from benchmarks import _fake_redis

counts: Counter[str] = Counter()
log_loggers: Counter[str] = Counter()
installed: list[str] = []


def _bump(name: str, n: int = 1) -> None:
    counts[name] += n


def _wrap_method(owner: Any, attr: str, counter: str) -> bool:
    original = getattr(owner, attr, None)
    if original is None:
        return False

    @functools.wraps(original)
    def counted(*args: Any, **kwargs: Any) -> Any:
        _bump(counter)
        return original(*args, **kwargs)

    setattr(owner, attr, counted)
    return True


def _wrap_async_method(owner: Any, attr: str, counter: str) -> bool:
    original = getattr(owner, attr, None)
    if original is None:
        return False

    @functools.wraps(original)
    async def counted(*args: Any, **kwargs: Any) -> Any:
        _bump(counter)
        return await original(*args, **kwargs)

    setattr(owner, attr, counted)
    return True


def _install_logging() -> None:
    original = logging.Logger.handle

    def handle(self: logging.Logger, record: logging.LogRecord) -> None:
        _bump("log_records")
        log_loggers[record.name] += 1
        original(self, record)

    logging.Logger.handle = handle  # type: ignore[method-assign]
    installed.append("logging.Logger.handle")


def _install_threads() -> None:
    import asyncio.base_events as base_events

    original = base_events.BaseEventLoop.run_in_executor

    def run_in_executor(self: Any, executor: Any, func: Any, *args: Any) -> Any:
        _bump("thread_hops")
        return original(self, executor, func, *args)

    base_events.BaseEventLoop.run_in_executor = run_in_executor  # type: ignore[method-assign]
    installed.append("loop.run_in_executor")
    try:
        import anyio.to_thread as to_thread

        original_run_sync = to_thread.run_sync

        async def run_sync(*args: Any, **kwargs: Any) -> Any:
            _bump("thread_hops")
            return await original_run_sync(*args, **kwargs)

        to_thread.run_sync = run_sync  # type: ignore[assignment]
        installed.append("anyio.to_thread.run_sync")
    except ImportError:
        pass


def _install_db() -> None:
    try:
        import psycopg
    except ImportError:
        return
    for owner in (psycopg.Cursor, psycopg.Connection):
        if _wrap_method(owner, "execute", "db_calls"):
            installed.append(f"psycopg.{owner.__name__}.execute")
    for owner in (psycopg.AsyncCursor, psycopg.AsyncConnection):
        if _wrap_async_method(owner, "execute", "db_calls"):
            installed.append(f"psycopg.{owner.__name__}.execute")


def _install_spans() -> None:
    try:
        from opentelemetry import trace as otel_trace

        for attr in ("start_span", "start_as_current_span"):
            if _wrap_method(otel_trace.NoOpTracer, attr, "spans"):
                installed.append(f"otel.NoOpTracer.{attr}")
    except ImportError:
        pass
    try:
        from opentelemetry.sdk import trace as sdk_trace

        for attr in ("start_span", "start_as_current_span"):
            if _wrap_method(sdk_trace.Tracer, attr, "spans"):
                installed.append(f"otel.sdk.Tracer.{attr}")
    except ImportError:
        pass


def install_application_counters() -> None:
    """Patch the seams that need the application importable (call it after the
    import, before the first request)."""
    try:
        from baselith.core.observability.tracing import Tracer

        if _wrap_method(Tracer, "start_span", "spans"):
            installed.append("baselith.Tracer.start_span")
    except ImportError:
        pass
    try:
        from baselith.core.observability.audit import AuditLogger

        if _wrap_async_method(AuditLogger, "log_event", "audit_events"):
            installed.append("AuditLogger.log_event")
    except ImportError:
        pass


def install(*, fake_redis: bool = True) -> None:
    """Install every library-level counter. Call before importing the app."""
    if installed:
        return
    _install_logging()
    _install_threads()
    _install_db()
    _install_spans()
    if fake_redis:
        _fake_redis.install()
        installed.append("redis (in-process)")


def snapshot() -> dict[str, int]:
    """Every counter right now, as plain numbers."""
    snap = {
        "log_records": counts["log_records"],
        "spans": counts["spans"],
        "thread_hops": counts["thread_hops"],
        "db_calls": counts["db_calls"],
        "audit_events": counts["audit_events"],
        "modules": len(sys.modules),
    }
    snap.update(_fake_redis.snapshot())
    return snap


def delta(before: dict[str, int], after: dict[str, int]) -> dict[str, int]:
    """``after - before`` per counter (``modules`` becomes ``modules_imported``)."""
    out = {k: after[k] - before.get(k, 0) for k in after if k != "modules"}
    out["modules_imported"] = after["modules"] - before["modules"]
    return out
