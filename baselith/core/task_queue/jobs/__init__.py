"""
Task Queue Job Definitions.

Contains RQ job wrappers for async task processing
(document indexing, background operations).
"""

from __future__ import annotations

import gc
import importlib

from baselith.core.observability.logging import get_logger

logger = get_logger(__name__)

# No ``__all__``: ``preload`` is the worker's own start-up hook, not public API.

#: What a job imports when it runs. The job modules import these inside their
#: functions, which keeps the API process (it only enqueues) from loading the
#: agent stack; the worker is the one process that always needs them.
_JOB_IMPORTS: tuple[str, ...] = (
    "baselith.core.task_queue.jobs.agent_run",
    "baselith.core.task_queue.jobs.indexing",
    "baselith.core.task_queue.jobs.documents",
    "baselith.core.task_queue.status",
    "baselith.core.webhooks.service",
    "baselith.core.chat",
    "baselith.core.models.chat",
    "baselith.core.services.user_memory.background",
)


def preload() -> int:
    """Import what jobs need once, in the worker, before it takes a job.

    RQ runs every job in a freshly forked child. Left to the job, these
    imports are repeated in each child and thrown away with it; done here,
    the child inherits them. ``gc.freeze`` then moves what was just loaded out
    of the collector's reach, so a collection in a child does not touch (and
    so copy) the pages it shares with the worker.

    A module that fails to import is left to the job that needs it, which
    reports the failure where it can be acted on.

    Returns:
        int: How many of the modules were loaded.
    """
    loaded = 0
    for name in _JOB_IMPORTS:
        try:
            importlib.import_module(name)
        except Exception as exc:  # never stop the worker for a warm-up
            logger.warning("worker_preload_failed", module=name, error=str(exc))
        else:
            loaded += 1
    gc.collect()
    gc.freeze()
    return loaded
