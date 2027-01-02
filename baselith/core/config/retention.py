"""Retention of runtime state: how long finished runs and their records are kept.

Durable runs, A2A tasks, the tool-call ledger and the webhook tables only ever
grow: every finished row stays until somebody deletes it. These settings bound
that growth, **off by default** — ``0`` keeps every row forever, which is what
the release did before this existed — and a boot warning names the tables that
grow without a bound while they are off (``baselith.core.privacy.runtime_retention``).

Only **terminal** rows are ever selected: a checkpoint ``running`` or
``awaiting_approval`` is never touched whatever its age, nor is an A2A task that
is ``submitted``, ``working`` or waiting on its client, an unfinished webhook
delivery, a pending outbox entry, or a ledger row that is ``in_flight`` or
``failed``. Every delete runs in bounded batches (``RETENTION_DELETE_BATCH_ROWS``)
so a sweep over a large table never holds one long statement under
``DB_STATEMENT_TIMEOUT_MS``.

The personal-data horizon (``PRIVACY_RETENTION_DAYS``) is a separate, regulatory
setting and keeps its own switch (:mod:`baselith.core.config.privacy`).
"""

from __future__ import annotations

from pydantic import Field
from pydantic_settings import SettingsConfigDict

from baselith.core.config._aliased import AliasedSettings
from baselith.core.config.overrides import overridable


class RetentionConfig(AliasedSettings):
    """Retention horizons for runtime state, in days (``0`` keeps forever)."""

    model_config = SettingsConfigDict(case_sensitive=False, extra="ignore")

    delete_batch_rows: int = Field(
        default=5_000,
        alias="RETENTION_DELETE_BATCH_ROWS",
        ge=100,
        le=100_000,
        description="Rows removed per DELETE statement by every retention sweep "
        "(privacy retention, tenant purge, the runtime retention below). Each "
        "batch commits on its own, so a large table never holds one long "
        "statement under DB_STATEMENT_TIMEOUT_MS.",
    )
    checkpoint_days: int = Field(
        default=0,
        alias="RETENTION_CHECKPOINT_DAYS",
        ge=0,
        description="Delete completed/failed checkpoints (and their history "
        "snapshots) not updated for this many days. Runs that are running or "
        "awaiting approval are never deleted. 0 keeps them forever.",
    )
    tool_ledger_days: int = Field(
        default=0,
        alias="RETENTION_TOOL_LEDGER_DAYS",
        ge=0,
        description="Delete completed tool-call ledger rows older than this "
        "many days. Keep it above the longest redelivery window of the task "
        "queue. In-flight and failed rows are kept. 0 keeps them forever.",
    )
    webhook_delivery_days: int = Field(
        default=0,
        alias="RETENTION_WEBHOOK_DELIVERY_DAYS",
        ge=0,
        description="Delete finished (success/failed) webhook delivery records "
        "older than this many days. Pending deliveries are kept. 0 keeps them "
        "forever.",
    )
    a2a_task_days: int = Field(
        default=0,
        alias="RETENTION_A2A_TASK_DAYS",
        ge=0,
        description="Delete terminal A2A tasks (completed, canceled, failed, "
        "rejected) not updated for this many days. 0 keeps them forever.",
    )
    webhook_outbox_days: int = Field(
        default=0,
        alias="RETENTION_WEBHOOK_OUTBOX_DAYS",
        ge=0,
        description="Delete dead-lettered webhook outbox entries older than "
        "this many days (delivered entries are removed on delivery; pending "
        "ones are never touched). 0 keeps them forever.",
    )

    @property
    def horizons(self) -> dict[str, int]:
        """Retention days per sweep, in the order the sweeper runs them.

        The ledger before the runs: a destruction hold is looked up for a ledger
        row through its run.
        """
        return {
            "tool_ledger": self.tool_ledger_days,
            "checkpoints": self.checkpoint_days,
            "webhook_deliveries": self.webhook_delivery_days,
            "a2a_tasks": self.a2a_task_days,
            "webhook_outbox": self.webhook_outbox_days,
        }

    @property
    def enabled(self) -> bool:
        """Whether any runtime table has a retention horizon."""
        return any(days > 0 for days in self.horizons.values())


_retention_config: RetentionConfig | None = None


@overridable(RetentionConfig)
def get_retention_config() -> RetentionConfig:
    """Get or create the global runtime-retention configuration."""
    global _retention_config
    if _retention_config is None:
        _retention_config = RetentionConfig()
    return _retention_config


__all__ = ["RetentionConfig", "get_retention_config"]
