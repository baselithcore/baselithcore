"""A warning that is allowed to repeat only once a minute.

A backend outage on a hot path (the shared rate-limit counter, consulted for
every rejected request) turns one useful warning into one line per request. The
condition does not change between those lines, so the second and every later one
only buries the rest of the log. :func:`warn_at_most_once_a_minute` keeps the
first and drops the repeats for a minute.

State is per process and keyed by a short static name, so it stays a handful of
floats; it is not a metric, and the dropped lines are not counted.
"""

from __future__ import annotations

import time
from typing import Any

#: Seconds between two emissions of the same key.
INTERVAL_SECONDS = 60.0

#: Indirection so tests can move the clock without touching ``time.monotonic``,
#: which the event loop itself schedules on.
_monotonic = time.monotonic

_last_emitted: dict[str, float] = {}


def warn_at_most_once_a_minute(
    logger: Any, key: str, message: str, *args: object, exc_info: bool = False
) -> bool:
    """Log ``message`` as a warning unless ``key`` already did within the minute.

    Args:
        logger: The logger to write on.
        key: A short static name for the condition (never a request value: the
            table is not pruned).
        message: A ``%``-style message.
        *args: Its arguments.
        exc_info: Attach the current exception.

    Returns:
        ``True`` when the line was written, ``False`` when it was dropped.
    """
    now = _monotonic()
    last = _last_emitted.get(key)
    if last is not None and 0 <= now - last < INTERVAL_SECONDS:
        return False
    _last_emitted[key] = now
    logger.warning(message, *args, exc_info=exc_info)
    return True


def reset() -> None:
    """Forget every key, so the next warning of each is written (tests)."""
    _last_emitted.clear()


__all__ = ["INTERVAL_SECONDS", "reset", "warn_at_most_once_a_minute"]
