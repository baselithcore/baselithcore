"""Overload and liveness-check tuning of the database connection pools.

``StorageConfig`` owns the pool's size and timeouts (``DB_POOL_MIN_SIZE``,
``DB_POOL_MAX_SIZE``, ``DB_POOL_TIMEOUT``, ``DB_POOL_CHECK``); these two knobs
refine how the pool behaves when it is saturated and what the per-checkout
liveness probe costs.
"""

from __future__ import annotations

from pydantic import Field
from pydantic_settings import SettingsConfigDict

from baselith.core.config._aliased import AliasedSettings
from baselith.core.config.overrides import overridable


class DbPoolConfig(AliasedSettings):
    """Saturation and liveness-probe settings for every database pool."""

    model_config = SettingsConfigDict(case_sensitive=False, extra="ignore")

    max_waiting: int | None = Field(
        default=None,
        alias="DB_POOL_MAX_WAITING",
        ge=0,
        description="Requests allowed to queue for a pooled connection when all "
        "are in use; one more is refused at once (503 with Retry-After) instead of "
        "waiting out DB_POOL_TIMEOUT. Unset means 4 x DB_POOL_MAX_SIZE, which an "
        "ordinary burst never reaches; 0 removes the bound, so every request waits "
        "its full timeout however deep the queue.",
    )
    check_skip_seconds: float = Field(
        default=0.0,
        alias="DB_POOL_CHECK_SKIP_SECONDS",
        ge=0,
        le=60,
        description="With DB_POOL_CHECK on, skip the liveness probe (one round "
        "trip per checkout) for a connection handed back to the pool less than "
        "this many seconds ago. 0, the default, probes every checkout. Under load "
        "every pooled connection is 'recent', so a database failover is then "
        "noticed by the first query on each connection instead of by the probe: "
        "keep it small (1-2 s) and only where the probe is a measured cost.",
    )


_db_pool_config: DbPoolConfig | None = None


@overridable(DbPoolConfig)
def get_db_pool_config() -> DbPoolConfig:
    """Get or create the global pool-tuning configuration."""
    global _db_pool_config
    if _db_pool_config is None:
        _db_pool_config = DbPoolConfig()
    return _db_pool_config


__all__ = ["DbPoolConfig", "get_db_pool_config"]
