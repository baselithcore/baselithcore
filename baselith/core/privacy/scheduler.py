"""
Background retention scheduler.

Periodically runs a retention sweep (DSR ``purge_expired``) so the
storage-limitation principle (GDPR Art. 5(1)(e)) is actually *enforced*, not
merely available on demand. Opt-in: started only when ``PRIVACY_ENABLED`` and
``PRIVACY_RETENTION_DAYS > 0`` (see :mod:`baselith.core.api.startup_checks`).

The sweep is global (all tenants) and runs once shortly after startup, then on a
fixed interval. It runs inside :func:`~baselith.core.db.connection.system_tenant_scope`:
a background task has no request tenant, and under ``DB_RLS_ENABLED`` an unbound
checkout is refused, which used to surface as a sweep that "purged 0". A provider
that failed makes the sweep a *failed* one (logged at error level and counted);
failures never kill the loop.
"""

from __future__ import annotations

import asyncio

from baselith.core.observability.logging import get_logger
from baselith.core.privacy._metrics import PRIVACY_RETENTION_SWEEPS_TOTAL
from baselith.core.privacy.service import get_data_subject_service

logger = get_logger(__name__)

# Day granularity matches PRIVACY_RETENTION_DAYS; a daily sweep keeps DB load
# negligible while bounding how long expired data lingers to ~24h past horizon.
_DEFAULT_INTERVAL_SECONDS = 24 * 3600


class RetentionScheduler:
    """Owns the periodic retention-sweep task and its lifecycle."""

    def __init__(
        self,
        retention_seconds: int,
        interval_seconds: int = _DEFAULT_INTERVAL_SECONDS,
    ) -> None:
        self._retention_seconds = retention_seconds
        self._interval = interval_seconds
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        """Schedule the sweep loop. Idempotent — a second call is a no-op."""
        if self._task is not None:
            return
        self._task = asyncio.create_task(self._run(), name="privacy-retention-sweep")
        logger.info(
            "privacy_retention_scheduler_started",
            extra={
                "retention_seconds": self._retention_seconds,
                "interval_seconds": self._interval,
            },
        )

    async def stop(self) -> None:
        """Cancel the sweep loop and await its teardown. Idempotent."""
        if self._task is None:
            return
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass
        self._task = None

    async def _run(self) -> None:
        while True:
            try:
                # Imported here, as the other maintenance loops do: this module
                # is loaded with the app, the DB layer need not be.
                from baselith.core.db.connection import system_tenant_scope

                with system_tenant_scope():
                    report = await get_data_subject_service().purge_expired(
                        self._retention_seconds
                    )
                if report.complete:
                    logger.info(
                        "privacy_retention_sweep_done",
                        extra={"purged": report.total},
                    )
                else:
                    logger.error(
                        "privacy_retention_sweep_failed",
                        extra={"purged": report.total, "failed": dict(report.failed)},
                    )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                PRIVACY_RETENTION_SWEEPS_TOTAL.labels(outcome="error").inc()
                logger.error(
                    "privacy_retention_sweep_failed", extra={"error": str(exc)}
                )
            await asyncio.sleep(self._interval)
