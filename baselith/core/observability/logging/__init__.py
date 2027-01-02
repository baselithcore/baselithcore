"""
Structured Logging Module.

This module provides a unified logging interface for BaselithCore.
It leverages `structlog` for high-performance, context-aware, and JSON-ready
logging, while maintaining a transparent fallback to the standard Python
`logging` library if specialized dependencies are missing.

Core Features:
1. Structured Outputs: Seamlessly switch between Rich-colored console and JSON.
2. Contextual Binding: Bind request IDs or user IDs to all log entries in a scope.
3. Foreign Log Hijacking: Standardizes logs from Uvicorn, FastAPI, and other libraries.
4. Thread/Async Safety: Uses ContextVars to maintain log context across boundaries.
"""

from __future__ import annotations

import atexit
import logging
import queue
import sys
from collections.abc import Iterator, MutableMapping
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache
from logging.handlers import QueueHandler, QueueListener
from typing import TYPE_CHECKING, Any

from baselith.core._lazy import lazy_exports
from baselith.core.config import get_app_config

from ._levels import get_log_level, set_log_level
from ._processors import (
    _count_log_record,
    add_otel_context,
    add_record_correlation,
    add_run_id,
    current_trace_context,
    install_correlation_record_factory,
    record_correlation,
)
from ._safe_logger import SafeLogger
from ._url_filter import install_url_masking_filter

if TYPE_CHECKING:  # pragma: no cover - the eager view, for type checkers
    from ._sinks import add_log_sink, log_sinks

# Check if structlog is available (soft dependency for lean environments).
try:
    import structlog
    from structlog.contextvars import bind_contextvars, unbind_contextvars

    STRUCTLOG_AVAILABLE = True
except ImportError:
    STRUCTLOG_AVAILABLE = False
    structlog = None  # type: ignore[assignment]


# Internal context variable for request-scoped logging if structlog is absent.
# Default is None (not a shared mutable dict): a mutable ContextVar default is
# aliased across every context and can leak state between requests/tasks.
_log_context: ContextVar[dict[str, Any] | None] = ContextVar(
    "log_context", default=None
)

# The QueueListener thread that owns the blocking stream write. Kept at module
# scope so a re-invocation of configure_logging can stop the previous one
# (no thread leak) and atexit can flush it on shutdown.
_log_listener: QueueListener | None = None
# The pre-chain foreign records go through, kept so a sink added later
# (:func:`add_log_sink`) renders exactly like the console.
_foreign_pre_chain: list[Any] | None = None


def _stop_log_listener() -> None:
    """Stop the active QueueListener (idempotent). Flushes queued records."""
    global _log_listener
    if _log_listener is not None:
        try:
            _log_listener.stop()
        # Tearing down the log pipeline itself: there is nowhere left to report.
        except Exception:  # silent-ok: log pipeline teardown, no sink left
            pass
        _log_listener = None


class _EventDictQueueHandler(QueueHandler):
    """Hand a structlog record to the listener thread without formatting it.

    The stock ``prepare()`` formats the record on the calling thread so it can
    be pickled across processes. A structlog record's message is its event
    dict, so that turned every entry into the dict's ``repr`` — which the
    formatter then had to parse back with ``ast.literal_eval``, on a thread
    that shares the GIL with the event loop. Any value whose ``repr`` is not a
    Python literal (a ``UUID``, a ``Path``, an exception) made the parse fail,
    and the line was dropped with a "--- Logging error ---" on stderr. The
    queue here is in-process, so the record can cross it as it is.
    """

    def prepare(self, record: logging.LogRecord) -> logging.LogRecord:
        """Pass an event-dict record through; format foreign records as usual."""
        if isinstance(record.msg, dict):
            return record
        # typeshed types the stock prepare() as returning Any.
        prepared: logging.LogRecord = super().prepare(record)
        return prepared


# --- Sensitive-data redaction (moved to baselith.core.observability.redaction; ------
# re-exported here for backward compatibility with existing importers). ------
from baselith.core.observability.redaction import (  # noqa: E402
    _REDACTED,
    _key_is_sensitive,  # (also patched/imported by tests)
    _mask_text,
    _redact_value,
    redact_sensitive,
    redact_url_credentials,
)


def configure_logging(
    level: str | None = None,
    json_output: bool | None = None,
    add_timestamps: bool = True,
    stream: Any = sys.stdout,
) -> None:
    """
    Establish the global logging configuration.

    This should be called during the application's bootstrap phase (e.g., main.py).
    It configures processors for timestamps, log levels, and formatters
    for both stdout and foreign loggers.

    Args:
        level: Log level (DEBUG, INFO, etc.). Overrides system config if provided.
        json_output: If True, forces JSON format (useful for Splunk/ELK).
        add_timestamps: If True, injects ISO timestamps into every entry.
    """
    config = get_app_config()

    # Determine runtime settings from arguments or Pydantic config.
    log_level_str = level or config.log_level_console
    use_json = json_output if json_output is not None else config.log_json
    log_level = getattr(logging, log_level_str.upper(), logging.INFO)
    # HTTP client libraries log full request URLs; mask them on every path.
    install_url_masking_filter()
    # Capture trace + request context where a record is made: the formatter
    # runs on the listener thread, where neither exists any more.
    install_correlation_record_factory()

    if not STRUCTLOG_AVAILABLE:
        # Resilient fallback to basic logging to avoid system failure.
        logging.basicConfig(
            level=log_level,
            format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
            stream=stream,
        )
        logging.getLogger().warning(
            "structlog not available, using standard logging. "
            "Install with: pip install structlog"
        )
        return

    # Configuration for timestamps and UTC alignment.
    fmt = "iso" if use_json else "%Y-%m-%d %H:%M:%S"
    utc = True if use_json else False

    # Define the shared pipeline for non-structlog (foreign) logs. It runs on
    # the listener thread, so request/trace context cannot be read from the
    # context there (``merge_contextvars``/``add_otel_context`` would find
    # nothing): ``add_record_correlation`` takes what the record factory
    # captured on the caller instead.
    common_processors: list[Any] = [
        structlog.stdlib.add_log_level,
        structlog.stdlib.add_logger_name,
        structlog.stdlib.PositionalArgumentsFormatter(),
        add_record_correlation,
        _count_log_record,
        structlog.processors.TimeStamper(fmt=fmt, utc=utc),
        # Redact secrets/PII from foreign (uvicorn/fastapi/3rd-party) logs.
        redact_sensitive,
    ]

    # Initialize the appropriate renderer based on the environment.
    final_renderer: Any
    if use_json:
        final_renderer = structlog.processors.JSONRenderer()
    else:
        try:
            import rich  # Attempt to use Rich for beautiful dev logs.

            exception_formatter = structlog.dev.rich_traceback
        except ImportError:
            exception_formatter = structlog.dev.plain_traceback
        final_renderer = structlog.dev.ConsoleRenderer(
            colors=True, exception_formatter=exception_formatter
        )

    # 1. One formatter for both origins: structlog event dicts arrive as
    # ``record.msg`` (see ``_EventDictQueueHandler``), foreign records go
    # through the pre-chain first.
    formatter = structlog.stdlib.ProcessorFormatter(
        processor=final_renderer,
        foreign_pre_chain=common_processors,
    )

    # 2. Main structlog configuration.
    structlog.configure(
        processors=[
            structlog.stdlib.filter_by_level,
            structlog.stdlib.add_log_level,
            structlog.stdlib.add_logger_name,
            structlog.contextvars.merge_contextvars,
            add_otel_context,
            add_run_id,
            _count_log_record,
            structlog.stdlib.PositionalArgumentsFormatter(),
            structlog.processors.StackInfoRenderer(),
            structlog.processors.format_exc_info,
            # Stamped here, on the caller: the listener thread renders later,
            # and the foreign pre-chain never sees a structlog event.
            structlog.processors.TimeStamper(fmt=fmt, utc=utc),
            # Redact secrets/PII by key and mask credentials/emails in strings.
            # Runs after format_exc_info so rendered tracebacks are masked too,
            # and last before hand-off to the formatter.
            redact_sensitive,
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=True,
    )

    # 3. Clean environment and mount the unified handler to the root logger.
    root_l = logging.getLogger()
    for h in list(root_l.handlers):
        root_l.removeHandler(h)

    # Non-blocking hand-off: the event-loop thread only enqueues a record; a
    # dedicated listener thread owns the blocking write() (structlog rendering +
    # JSON serialization + stream I/O). Without this, every logger.info() on the
    # hot path pays the full render+write synchronously inside the event loop.
    # A prior listener (re-invocation / re-init) is stopped first so its thread
    # is not leaked, and atexit flushes the queue on shutdown.
    _stop_log_listener()
    stream_handler = logging.StreamHandler(stream)
    stream_handler.setFormatter(formatter)

    log_queue: queue.SimpleQueue[Any] = queue.SimpleQueue()
    root_l.addHandler(_EventDictQueueHandler(log_queue))
    root_l.setLevel(log_level)

    global _log_listener, _foreign_pre_chain
    _foreign_pre_chain = common_processors
    _log_listener = QueueListener(log_queue, stream_handler, respect_handler_level=True)
    _log_listener.start()
    atexit.register(_stop_log_listener)

    # 4. Standardize Uvicorn and FastAPI logs to match the main system format.
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access", "fastapi"):
        logger = logging.getLogger(name)
        logger.handlers.clear()
        logger.propagate = True


def get_log_config() -> dict[str, Any]:
    """
    Generate a Uvicorn-compatible logging configuration dictionary.

    Returns:
        Dict: Config suitable for `uvicorn.run(..., log_config=get_log_config())`.
    """
    config = get_app_config()
    use_json = config.log_json
    log_level = config.log_level_console.upper()

    return {
        "version": 1,
        "disable_existing_loggers": False,
        "formatters": {
            "default": {
                "()": "structlog.stdlib.ProcessorFormatter",
                "processor": "structlog.dev.ConsoleRenderer"
                if not use_json
                else "structlog.processors.JSONRenderer",
                "foreign_pre_chain": [
                    "structlog.stdlib.add_log_level",
                    "structlog.stdlib.add_logger_name",
                    "structlog.stdlib.PositionalArgumentsFormatter",
                    "structlog.processors.TimeStamper",
                ],
            },
        },
        "handlers": {
            "default": {
                "formatter": "default",
                "class": "logging.StreamHandler",
                "stream": "ext://sys.stdout",
            },
        },
        "loggers": {
            "uvicorn": {
                "handlers": ["default"],
                "level": log_level,
                "propagate": False,
            },
            "uvicorn.error": {
                "handlers": ["default"],
                "level": log_level,
                "propagate": False,
            },
            "uvicorn.access": {
                "handlers": ["default"],
                "level": "WARNING",
                "propagate": False,
            },
        },
    }


def _install_library_defaults() -> None:
    """Route structlog through stdlib ``logging`` until someone configures it.

    Unconfigured structlog prints every event, debug included, straight to
    stdout — so merely importing the framework (``import baselith``) used to
    write log lines into the host program's output. A library must leave
    output to the application: this routes events through stdlib logging,
    whose levels and handlers then apply (with nothing configured, only
    WARNING and above reach stderr via ``logging.lastResort``). It installs
    nothing when structlog is already configured, and the application's own
    :func:`configure_logging` (or ``structlog.configure``) replaces it later;
    ``cache_logger_on_first_use=False`` lets loggers created before that pick
    up the real configuration.
    """
    if structlog.is_configured():
        return
    structlog.configure(
        processors=[
            structlog.stdlib.filter_by_level,
            structlog.stdlib.add_log_level,
            structlog.stdlib.PositionalArgumentsFormatter(),
            structlog.processors.format_exc_info,
            redact_sensitive,
            structlog.dev.ConsoleRenderer(colors=False),
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=False,
    )


@lru_cache(maxsize=128)
def get_logger(name: str | None = None) -> Any:
    """
    Retrieve a logger instance for a given module.

    Until the application configures logging, events go through stdlib
    ``logging`` (see :func:`_install_library_defaults`), so importing the
    framework never prints.

    Args:
        name: Typically `__name__`. Defaults to 'app' if not provided.

    Returns:
        A structlog BoundLogger or a SafeLogger wrapper depending on availability.
    """
    if STRUCTLOG_AVAILABLE:
        _install_library_defaults()
        return structlog.get_logger(name or "app")
    return SafeLogger(logging.getLogger(name or "app"))


class bind_context:
    """
    Context manager for request-scoped logging metadata.

    Usage:
        with bind_context(request_id="abc-123"):
            log.info("Processing")  # Logs as: {"msg": "Processing", "request_id": "abc-123"}
    """

    def __init__(self, **kwargs: Any):
        self.context = kwargs
        self._previous: dict[str, Any] = {}

    def __enter__(self) -> bind_context:
        if STRUCTLOG_AVAILABLE:
            self._previous = dict(structlog.contextvars.get_contextvars())
            bind_contextvars(**self.context)
        else:
            # ContextVar fallback for thread/async safety in standard logging.
            current = _log_context.get() or {}
            self._previous = current.copy()
            _log_context.set({**current, **self.context})
        return self

    def __exit__(self, *args: Any) -> None:
        if STRUCTLOG_AVAILABLE:
            unbind_contextvars(*self.context.keys())
            # A nested block hands the outer value back, it does not erase it.
            outer = self.context.keys() & self._previous.keys()
            bind_contextvars(**{key: self._previous[key] for key in outer})
        else:
            _log_context.set(self._previous)


@contextmanager
def isolated_context(**kwargs: Any) -> Iterator[None]:
    """Bind only *kwargs* for the block, and put back what was bound before.

    For a unit of work that shares a process with others, like a queued job:
    it starts without the previous one's fields, and whatever it adds with
    :func:`add_context` ends with it.
    """
    if STRUCTLOG_AVAILABLE:
        before = dict(structlog.contextvars.get_contextvars())
    else:
        before = dict(_log_context.get() or {})
    clear_context()
    add_context(**kwargs)
    try:
        yield
    finally:
        clear_context()
        add_context(**before)


def add_context(**kwargs: Any) -> None:
    """
    Bind metadata to all subsequent logs in the current execution context.
    """
    if STRUCTLOG_AVAILABLE:
        bind_contextvars(**kwargs)
    else:
        current = _log_context.get() or {}
        _log_context.set({**current, **kwargs})


def clear_context() -> None:
    """
    Flush all active metadata from the logging context.
    """
    if STRUCTLOG_AVAILABLE:
        structlog.contextvars.clear_contextvars()
    else:
        _log_context.set({})


# Lifecycle management.
_configured = False


def ensure_configured(stream: Any = sys.stdout) -> None:
    """
    Safe entry point to guarantee logging setup without double initialization.
    """
    global _configured
    if not _configured:
        configure_logging(stream=stream)
        _configured = True


# Sinks are an opt-in extension of the pipeline: resolved on first access, so a
# process that never adds one does not import the module (see benchmarks/).
_EXPORTS = {"add_log_sink": "_sinks", "log_sinks": "_sinks"}
__getattr__ = lazy_exports(__name__, _EXPORTS)

__all__ = [
    "STRUCTLOG_AVAILABLE",
    "SafeLogger",
    "add_context",
    "add_log_sink",
    "add_otel_context",
    "add_record_correlation",
    "bind_context",
    "clear_context",
    "configure_logging",
    "current_trace_context",
    "ensure_configured",
    "get_log_config",
    "get_log_level",
    "get_logger",
    "install_correlation_record_factory",
    "log_sinks",
    "record_correlation",
    "redact_sensitive",
    "redact_url_credentials",
    "set_log_level",
]
