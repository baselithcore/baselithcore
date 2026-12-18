"""Extra log sinks behind the non-blocking listener.

A file (or any other) handler attached straight to the root logger has two
problems the console sink was built to avoid. It runs on the caller — so every
``logger.info`` on the event loop paid a blocking ``write()`` — and it sees a
structlog record whose message is the event dict, so a plain
``logging.Formatter("%(message)s")`` wrote Python ``repr`` text into the file
(single quotes, ``UUID(...)``) that no log shipper parses as JSON.

:func:`add_log_sink` puts the handler behind the same ``QueueListener`` as the
console and gives it a structlog ``ProcessorFormatter`` that renders JSON
through the same foreign pre-chain — one line of JSON per record, with the
trace and request correlation, whatever produced the record.
"""

from __future__ import annotations

import logging
from typing import Any


def _json_formatter(foreign_pre_chain: list[Any]) -> logging.Formatter:
    import structlog

    formatter: logging.Formatter = structlog.stdlib.ProcessorFormatter(
        processor=structlog.processors.JSONRenderer(),
        foreign_pre_chain=foreign_pre_chain,
    )
    return formatter


def add_log_sink(handler: logging.Handler) -> bool:
    """Attach ``handler`` as a JSON sink of the configured pipeline.

    The handler's own level still applies (the listener respects it). When
    the pipeline is not configured — structlog absent, or ``configure_logging``
    not run yet — the handler is attached to the root logger as it is, which
    is what a caller got before this function existed.

    Returns:
        ``True`` when the handler joined the non-blocking pipeline, ``False``
        when it fell back to the root logger.
    """
    from baselith.core.observability import logging as pipeline

    listener = pipeline._log_listener
    pre_chain = pipeline._foreign_pre_chain
    if listener is None or pre_chain is None or not pipeline.STRUCTLOG_AVAILABLE:
        logging.getLogger().addHandler(handler)
        return False
    handler.setFormatter(_json_formatter(pre_chain))
    if handler not in listener.handlers:
        # ``QueueListener.handle`` iterates ``self.handlers`` on every record,
        # so extending the tuple takes effect from the next record on.
        listener.handlers = (*listener.handlers, handler)
    return True


def log_sinks() -> tuple[logging.Handler, ...]:
    """The handlers currently behind the listener (console first)."""
    from baselith.core.observability import logging as pipeline

    listener = pipeline._log_listener
    return tuple(listener.handlers) if listener is not None else ()


__all__ = ["add_log_sink", "log_sinks"]
