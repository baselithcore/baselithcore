"""The bounded call to ``Plugin.initialize`` that every load path makes.

``initialize`` is third-party code the host awaits while it boots, so it gets a
deadline, and whatever it raises reaches the caller as an ordinary exception: a
``sys.exit()`` or a stray ``CancelledError`` fails that plugin, not the process.

The deadline cancels at an ``await``. Code that blocks the event loop (a
synchronous network call, ``time.sleep``) cannot be interrupted.
"""

from __future__ import annotations

import asyncio
import math
import os
from typing import TYPE_CHECKING, Any

from baselith.core.observability.logging import get_logger

from .init_scope import plugin_init_scope

if TYPE_CHECKING:
    from .interface import Plugin

logger = get_logger(__name__)

#: Seconds one plugin's ``initialize()`` may take.
DEFAULT_INIT_TIMEOUT_SECONDS = 60.0

#: Operator override for :data:`DEFAULT_INIT_TIMEOUT_SECONDS`; ``0`` = no limit.
_INIT_TIMEOUT_ENV = "BASELITH_PLUGIN_INIT_TIMEOUT"


class PluginInitError(Exception):
    """A plugin did not complete, for a reason that is not its own exception."""


def get_init_timeout_seconds() -> float | None:
    """How long one plugin's ``initialize()`` may run.

    Returns:
        ``BASELITH_PLUGIN_INIT_TIMEOUT`` in seconds, ``None`` (no limit) when it
        is ``0``, or :data:`DEFAULT_INIT_TIMEOUT_SECONDS` when it is unset or is
        not a non-negative number.
    """
    raw = os.environ.get(_INIT_TIMEOUT_ENV, "").strip()
    if not raw:
        return DEFAULT_INIT_TIMEOUT_SECONDS
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if not math.isfinite(value) or value < 0:
        logger.warning(
            "Ignoring invalid %s=%r; using %ss",
            _INIT_TIMEOUT_ENV,
            raw,
            DEFAULT_INIT_TIMEOUT_SECONDS,
        )
        return DEFAULT_INIT_TIMEOUT_SECONDS
    return value or None


def as_plugin_error(error: BaseException) -> Exception:
    """Turn what plugin code raised into an error the host can record.

    Args:
        error: The exception caught around plugin code.

    Returns:
        ``error`` itself when it is an ``Exception``; otherwise (``SystemExit``,
        ``CancelledError``) a :class:`PluginInitError` naming it.
    """
    if isinstance(error, Exception):
        return error
    return PluginInitError(f"the plugin raised {error!r}")


async def initialize_plugin(plugin: Plugin, config: dict[str, Any]) -> None:
    """Run ``plugin.initialize(config)`` within the configured deadline.

    It runs in the calling task, because a client opened by ``initialize`` may
    have to be closed by the task that opened it.

    Args:
        plugin: The plugin to initialize.
        config: Its configuration.

    Raises:
        PluginInitError: The deadline expired, or the plugin raised
            ``SystemExit`` or ``CancelledError``.
        Exception: Whatever else ``initialize`` raised.
        asyncio.CancelledError: The calling task was cancelled from outside.
    """
    limit = get_init_timeout_seconds()
    deadline = asyncio.timeout(limit)
    cause: BaseException | None = None
    try:
        with plugin_init_scope(plugin.metadata.name):
            async with deadline:
                await plugin.initialize(config)
    except asyncio.CancelledError as exc:
        task = asyncio.current_task()
        if task is not None and task.cancelling():
            raise
        raise as_plugin_error(exc) from exc
    except (Exception, SystemExit) as exc:
        if not deadline.expired():
            raise as_plugin_error(exc) from exc
        cause = exc
    if deadline.expired():
        raise PluginInitError(
            f"initialize() did not finish within {limit:g}s ({_INIT_TIMEOUT_ENV})"
        ) from cause


__all__ = [
    "DEFAULT_INIT_TIMEOUT_SECONDS",
    "PluginInitError",
    "as_plugin_error",
    "get_init_timeout_seconds",
    "initialize_plugin",
]
