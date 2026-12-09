"""Opt-in uvicorn knobs shared by every way of starting the server.

``backend.py`` (``python backend.py``), ``baselith run`` and the image's ``CMD``
each build their own uvicorn invocation, and they have drifted apart before
(keep-alive, graceful-shutdown and WebSocket limits each had to be copied
across by hand). The two knobs added here are read in one place so the Python
entry points cannot disagree:

``UVICORN_LIMIT_MAX_REQUESTS`` / ``UVICORN_LIMIT_MAX_REQUESTS_JITTER``
    Recycle a worker after that many requests (plus a random 0..jitter), the
    standard defence against slow memory growth in a long-lived process. Off by
    default. Honoured **only with more than one worker**: the multiprocess
    supervisor restarts a worker that exits, but a lone server process has no
    supervisor, so the same setting would end the process — and the container —
    after N requests. With one worker it is ignored, and the log says so.

``UVICORN_ACCESS_LOG``
    ``false``/``0``/``no``/``off`` stops uvicorn's per-request access line, for
    a deployment whose gateway already logs every request. On by default.
"""

from __future__ import annotations

import inspect
import os
from collections.abc import Mapping

from baselith.core.observability.logging import get_logger

__all__ = [
    "ACCESS_LOG_ENV",
    "LIMIT_MAX_REQUESTS_ENV",
    "LIMIT_MAX_REQUESTS_JITTER_ENV",
    "access_log_enabled",
    "resolve_workers",
    "worker_recycling_options",
]

LIMIT_MAX_REQUESTS_ENV = "UVICORN_LIMIT_MAX_REQUESTS"
LIMIT_MAX_REQUESTS_JITTER_ENV = "UVICORN_LIMIT_MAX_REQUESTS_JITTER"
ACCESS_LOG_ENV = "UVICORN_ACCESS_LOG"

_FALSE_WORDS = frozenset({"0", "false", "no", "off"})

logger = get_logger(__name__)


def _env(environ: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if environ is None else environ


def _non_negative_int(raw: str, name: str) -> int | None:
    """``int(raw)`` when it is a non-negative integer, else ``None`` (logged)."""
    try:
        value = int(raw)
    except ValueError:
        value = -1
    if value < 0:
        logger.warning("%s=%r is not a non-negative integer; ignoring it", name, raw)
        return None
    return value


def resolve_workers(
    environ: Mapping[str, str] | None = None, *, reload: bool = False
) -> int:
    """The worker count uvicorn will run with.

    ``--reload`` runs a single server process whatever ``WEB_CONCURRENCY``
    says; otherwise uvicorn reads that variable itself and defaults to 1.
    """
    if reload:
        return 1
    raw = _env(environ).get("WEB_CONCURRENCY", "").strip()
    try:
        return max(1, int(raw)) if raw else 1
    except ValueError:
        return 1


def _jitter_supported() -> bool:
    """Whether the installed uvicorn knows ``limit_max_requests_jitter``."""
    import uvicorn

    return "limit_max_requests_jitter" in inspect.signature(uvicorn.Config).parameters


def worker_recycling_options(
    workers: int, environ: Mapping[str, str] | None = None
) -> dict[str, int]:
    """The ``uvicorn.run`` keyword arguments that recycle workers, or ``{}``.

    Args:
        workers: The worker count the server will actually run with
            (see :func:`resolve_workers`).
        environ: Environment to read (the process environment by default).

    Returns:
        ``limit_max_requests`` (and ``limit_max_requests_jitter`` when set and
        supported) — empty when recycling is off, malformed, or unsafe for a
        single worker.
    """
    env = _env(environ)
    raw = env.get(LIMIT_MAX_REQUESTS_ENV, "").strip()
    if not raw:
        return {}
    limit = _non_negative_int(raw, LIMIT_MAX_REQUESTS_ENV)
    if not limit:  # malformed, or 0 (uvicorn's "no limit")
        return {}
    if workers <= 1:
        logger.warning(
            "%s is ignored with one worker: nothing would restart the process "
            "when it reaches the limit, so the container would exit. Set "
            "WEB_CONCURRENCY above 1 to recycle workers.",
            LIMIT_MAX_REQUESTS_ENV,
        )
        return {}
    options = {"limit_max_requests": limit}
    raw_jitter = env.get(LIMIT_MAX_REQUESTS_JITTER_ENV, "").strip()
    if raw_jitter:
        jitter = _non_negative_int(raw_jitter, LIMIT_MAX_REQUESTS_JITTER_ENV)
        if jitter:
            if _jitter_supported():
                options["limit_max_requests_jitter"] = jitter
            else:
                logger.warning(
                    "%s is ignored: this uvicorn has no limit_max_requests_jitter.",
                    LIMIT_MAX_REQUESTS_JITTER_ENV,
                )
    return options


def access_log_enabled(environ: Mapping[str, str] | None = None) -> bool:
    """Whether uvicorn should write its per-request access log (default: yes)."""
    return _env(environ).get(ACCESS_LOG_ENV, "").strip().lower() not in _FALSE_WORDS
