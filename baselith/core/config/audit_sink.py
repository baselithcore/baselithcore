"""Write path of the durable audit sink: group commit.

The sink used to commit every event in its own SQLite transaction, which is one
``fsync`` for the chain and another for its checkpoint file per event, serialized
behind one lock: the audit trail capped request throughput at the disk's flush
rate (about 0.1 ms on a laptop SSD with the default ``fsync``, about 5 ms with
``F_FULLFSYNC``, which is what a real barrier costs on macOS). Events that arrive
while one commit is in flight now share the next one.

These knobs only shape that batching. They change neither what is stored nor
when a caller is told it is stored: ``write`` still returns only after the batch
holding its event has committed (``PRAGMA synchronous=FULL``) and the checkpoint
was published.
"""

from __future__ import annotations

from pydantic import Field
from pydantic_settings import SettingsConfigDict

from baselith.core.config._aliased import AliasedSettings
from baselith.core.config.overrides import overridable


class AuditSinkConfig(AliasedSettings):
    """Group-commit settings for the SQLite audit sink."""

    model_config = SettingsConfigDict(case_sensitive=False, extra="ignore")

    batch_size: int = Field(
        default=64,
        alias="AUDIT_BATCH_SIZE",
        ge=1,
        le=10_000,
        description="Most audit events committed in one transaction (one fsync "
        "for the chain, one for its checkpoint). 1 restores a transaction per "
        "event.",
    )
    batch_linger_ms: float = Field(
        default=0.0,
        alias="AUDIT_BATCH_LINGER_MS",
        ge=0,
        le=1000,
        description="How long the writer waits for a batch to fill before it "
        "commits. 0 (the default) never delays an event: batches form from the "
        "events that arrive while the previous commit is in flight. A few "
        "milliseconds trades latency for fewer commits on a slow disk.",
    )
    queue_size: int = Field(
        default=10_000,
        alias="AUDIT_QUEUE_SIZE",
        ge=1,
        description="Audit events waiting for the writer. When it is full "
        "callers wait for room (back-pressure) instead of dropping events or "
        "growing memory without bound.",
    )


_audit_sink_config: AuditSinkConfig | None = None


@overridable(AuditSinkConfig)
def get_audit_sink_config() -> AuditSinkConfig:
    """Get or create the global audit-sink write configuration."""
    global _audit_sink_config
    if _audit_sink_config is None:
        _audit_sink_config = AuditSinkConfig()
    return _audit_sink_config


__all__ = ["AuditSinkConfig", "get_audit_sink_config"]
