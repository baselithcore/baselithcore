"""Logging in a process forked from one that had it configured.

The pipeline hands each record to a listener thread, and a fork copies the queue
but not the thread: in the child every line would be queued and never written.

A fork can also copy a lock in the middle of its use. The listener writes to stdout
all the time, and a process forked during a write finds the stream's own lock taken by
a thread it does not have: its first line waits for ever, and so does whoever waits
for it. The standard library gives the child fresh *handler* locks, not fresh stream
locks. :func:`write_nothing_while_forking` keeps the two apart.
"""

from __future__ import annotations

import logging
import os
import queue
from logging.handlers import QueueHandler, QueueListener

import baselith.core.observability.logging as _pipeline

_guarded = False
#: Handlers locked by the fork in hand. One at a time: the interpreter forks under
#: the lock of the import system.
_held: list[logging.Handler] = []


def write_nothing_while_forking() -> None:
    """From now on, every fork of this process waits for the line being written.

    A handler writes, and counts what it writes, under its own lock: holding the
    locks means that no stream and no metric is in use when the process is copied.
    Idempotent.
    """
    global _guarded
    if _guarded or not hasattr(os, "register_at_fork"):
        return
    _guarded = True
    # Nothing to do in the child: ``logging`` has already replaced these locks there.
    os.register_at_fork(
        before=_hold, after_in_parent=_let_go, after_in_child=_held.clear
    )


def _hold() -> None:
    listener = _pipeline._log_listener
    for handler in listener.handlers if listener is not None else ():
        handler.acquire()
        _held.append(handler)


def _let_go() -> None:
    while _held:
        _held.pop().release()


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


__all__ = ["flush_logging", "resume_logging", "write_nothing_while_forking"]
