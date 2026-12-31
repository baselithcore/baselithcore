"""
Memory configuration for BaselithCore.

This module provides configuration for the Supermemory integration —
the intelligent, persistent memory layer for agents. Settings map to
environment variables with the SUPERMEMORY_ prefix.
"""

import logging
from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from baselith.core.config._aliased import AliasedSettings
from baselith.core.config.overrides import overridable

logger = logging.getLogger(__name__)


class SupermemoryConfig(BaseSettings):
    """
    Configuration for the Supermemory intelligent memory layer.

    Supermemory provides persistent, user-aware memory with automatic
    fact extraction, temporal reasoning, hybrid search (vector + profile),
    and multi-tenant isolation via container tags.

    Environment variables (all prefixed with SUPERMEMORY_):
        SUPERMEMORY_API_KEY         — API key from console.supermemory.ai
        SUPERMEMORY_BASE_URL        — Override for self-hosted instances
        SUPERMEMORY_ENABLED         — Toggle the integration on/off
        SUPERMEMORY_DEFAULT_TAG     — Default container tag for unnamed agents
        SUPERMEMORY_SEARCH_LIMIT    — Default number of results returned per query
        SUPERMEMORY_MIN_SCORE       — Minimum relevance score for search results
        SUPERMEMORY_TIMEOUT_SECONDS — Per-request timeout for SDK calls
        SUPERMEMORY_MAX_RETRIES     — SDK retry attempts for transient errors
    """

    model_config = SettingsConfigDict(
        env_prefix="SUPERMEMORY_",
        case_sensitive=False,
        extra="ignore",
    )

    enabled: bool = Field(
        default=False,
        description="Enable the Supermemory integration",
    )

    api_key: SecretStr | None = Field(
        default=None,
        description="API key from console.supermemory.ai",
    )

    base_url: str | None = Field(
        default=None,
        description="Base URL override for self-hosted Supermemory instances",
    )

    default_tag: str = Field(
        default="baselithcore_default",
        description="Default container tag used when no agent/tenant ID is specified",
    )

    search_limit: int = Field(
        default=5,
        ge=1,
        le=100,
        description="Default number of results returned per memory search query",
    )

    min_score: float = Field(
        default=0.0,
        ge=0.0,
        le=1.0,
        description="Minimum relevance score threshold for search results",
    )

    timeout_seconds: float = Field(
        default=10.0,
        gt=0,
        description="Per-request timeout (seconds) for Supermemory API calls. "
        "Without it an unresponsive endpoint would stall memory operations "
        "indefinitely.",
    )

    max_retries: int = Field(
        default=2,
        ge=0,
        le=10,
        description="SDK-level retry attempts for transient Supermemory errors",
    )


class MemoryRuntimeConfig(BaseSettings):
    """Runtime behaviour of the in-process agent memory (``AgentMemory``)."""

    model_config = SettingsConfigDict(
        env_prefix="MEMORY_",
        case_sensitive=False,
        extra="ignore",
    )

    context_folding_enabled: bool = Field(
        default=False,
        description="Wire a ContextFolder into AgentMemory: long working "
        "memory gets LLM-summarized (recent turns verbatim) instead of "
        "hard-truncated. Off keeps the previous truncation behaviour.",
    )

    context_fold_threshold_chars: int = Field(
        default=2000,
        gt=0,
        description="Fold only when the assembled context exceeds this size "
        "(below it the verbatim fast-path is used, no LLM call).",
    )

    persistence_enabled: bool = Field(
        default=True,
        description="Back agent memory with the configured vector store, so "
        "long-term memories survive a restart and are shared between "
        "workers. Off keeps everything in the process: the long-term tier "
        "degrades to a bounded in-process deque searched by substring, and "
        "every memory is lost when the process exits.",
    )


@overridable(MemoryRuntimeConfig)
@lru_cache(maxsize=1)
def get_memory_runtime_config() -> MemoryRuntimeConfig:
    """Return the singleton MemoryRuntimeConfig instance."""
    return MemoryRuntimeConfig()


@overridable(SupermemoryConfig)
@lru_cache(maxsize=1)
def get_supermemory_config() -> SupermemoryConfig:
    """Return the singleton SupermemoryConfig instance."""
    config = SupermemoryConfig()
    if config.enabled and not config.api_key:
        logger.warning(
            "SUPERMEMORY_ENABLED is True but SUPERMEMORY_API_KEY is not set. "
            "The Supermemory provider will fail at runtime."
        )
    return config


class UserMemoryConfig(AliasedSettings):
    """Settings for the facts the assistant remembers about each user.

    Two switches must both be on before anything is learned: this one, for the
    deployment, and the tenant's own (off until an administrator turns it on, see
    :mod:`baselith.core.services.user_memory`).
    """

    model_config = SettingsConfigDict(case_sensitive=False, extra="ignore")

    enabled: bool = Field(
        default=False,
        alias="USER_MEMORY_ENABLED",
        description="Make the feature available: mounts its routes and lets a "
        "tenant switch it on. Nothing is learned for a tenant that has not. To "
        "retire the feature, switch the tenants off and leave this on until the "
        "stored memories have expired: the sweep that deletes them runs with it.",
    )
    retention_days: int = Field(
        default=180,
        alias="USER_MEMORY_RETENTION_DAYS",
        ge=1,
        le=3650,
        description="Delete a memory this many days after the user last stated "
        "it. A shorter value applies to the memories already stored. There is no "
        "value that keeps them forever.",
    )
    max_per_user: int = Field(
        default=100,
        alias="USER_MEMORY_MAX_PER_USER",
        ge=1,
        le=1000,
        description="Memories kept per user. A new one past the limit replaces "
        "the one stated longest ago.",
    )
    recall_limit: int = Field(
        default=30,
        alias="USER_MEMORY_RECALL_LIMIT",
        ge=1,
        le=200,
        description="Memories given to the model with each request, the most "
        "recently stated first.",
    )
    model: str = Field(
        default="",
        alias="USER_MEMORY_MODEL",
        description="Model that reads the messages. Empty uses the deployment's "
        "default. One call per message, so a small model saves most.",
    )
    timeout_seconds: float = Field(
        default=60.0,
        alias="USER_MEMORY_TIMEOUT_SECONDS",
        gt=0,
        le=600,
        description="How long reading one message may take. It runs after the "
        "answer, so it delays nobody; past it the message is not learned from.",
    )
    backend: Literal["auto", "postgres", "memory"] = Field(
        default="auto",
        alias="USER_MEMORY_BACKEND",
        description="Where memories are kept: auto uses Postgres when it is "
        "enabled, else the process (lost on restart, for development).",
    )


@overridable(UserMemoryConfig)
@lru_cache(maxsize=1)
def get_user_memory_config() -> UserMemoryConfig:
    """Return the singleton UserMemoryConfig instance."""
    return UserMemoryConfig()
