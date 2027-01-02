"""Logging in a process forked from one that had it configured.

The pipeline hands each record to a listener thread, and a fork copies the queue
but not the thread: in the child every line would be queued and never written.
"""

from __future__ import annotations

import logging
import queue
from logging.handlers import QueueHandler, QueueListener

import baselith.core.observability.logging as _pipeline


def resume_logging() -> None:
    """Give this forked process a listener of its own.

    The queue is replaced as well: the parent's listener was waiting on it when
    the process was copied, and the records still in it are the parent's to write.
    No-op when logging was not configured.
    """
    inherited = _pipeline._log_listener
    if inherited is None:
        return
    fresh: queue.SimpleQueue[logging.LogRecord] = queue.SimpleQueue()
    for handler in logging.getLogger().handlers:
        if isinstance(handler, QueueHandler) and handler.queue is inherited.queue:
            handler.queue = fresh
    listener = QueueListener(fresh, *inherited.handlers, respect_handler_level=True)
    listener.start()
    _pipeline._log_listener = listener


def flush_logging() -> None:
    """Write out what is queued. For a process that ends by ``os._exit``."""
    _pipeline._stop_log_listener()


__all__ = ["flush_logging", "resume_logging"]
