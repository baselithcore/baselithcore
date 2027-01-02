"""Task-queue configuration (``TASK_QUEUE_``).

Broker endpoint, worker concurrency and retry policy for deferred work.
"""

from typing import Annotated, Any

from pydantic import AliasChoices, Field, field_serializer, field_validator
from pydantic_settings import NoDecode, SettingsConfigDict

from baselith.core.config._aliased import AliasedSettings
from baselith.core.config._collections import csv_list

# The one redaction helper ``StorageConfig`` uses for the very same
# ``QUEUE_REDIS_URL`` (fail-closed: if redaction itself breaks, the value is
# withheld rather than printed).
from baselith.core.config.storage import _redact_url

#: Broker URL fields that may embed ``user:password@``. They stay plain ``str``
#: (consumers connect with them through :meth:`TaskQueueConfig.get_redis_url`),
#: so the credential is closed off at the serialization boundary instead.
_CREDENTIAL_URL_FIELDS = ("redis_url", "queue_redis_url")


class TaskQueueConfig(AliasedSettings):
    """Configuration for task queue system.

    Environment variables are namespaced under ``TASK_QUEUE_`` (for example
    ``TASK_QUEUE_JOB_TIMEOUT``). The broker URL additionally accepts the
    documented, unprefixed ``QUEUE_REDIS_URL`` — the name used by
    ``StorageConfig.queue_redis_url`` and the shipped ``configs/.env.*`` files —
    so producers and consumers keep resolving the same database.

    A broker URL can embed a Redis password. Like ``StorageConfig`` it stays a
    plain ``str`` for its consumers (:meth:`get_redis_url` returns the real
    value), but every serialization surface (``repr``, ``str``,
    ``model_dump``, ``model_dump_json``) redacts the credential, so a config
    dump, a log breadcrumb or a Sentry frame cannot carry it.
    """

    model_config = SettingsConfigDict(
        env_prefix="TASK_QUEUE_",
        case_sensitive=False,
        extra="ignore",
    )

    @field_serializer(*_CREDENTIAL_URL_FIELDS, when_used="always")
    def _redact_credential_urls(self, value: str | None) -> str | None:
        """Redact the embedded password from the broker URL on dump."""
        return _redact_url(value)

    def __repr_args__(self) -> Any:
        """Redact the broker URL credential in ``repr()`` (and so ``str()``).

        Pydantic builds ``repr`` from the raw field values, so the serializer
        above does not cover it, and ``repr(config)`` is what ends up in a
        traceback frame.
        """
        for name, value in super().__repr_args__():
            if name in _CREDENTIAL_URL_FIELDS and isinstance(value, str):
                yield name, _redact_url(value)
            else:
                yield name, value

    # TASK_QUEUE_REDIS_URL — the most specific name, so it wins.
    redis_url: str | None = None
    # QUEUE_REDIS_URL — the documented deployment name. Declared as an explicit
    # validation alias rather than relying on a bare field name: an empty
    # ``env_prefix`` would also bind generic names such as ``REDIS_URL`` or
    # ``MAX_CONNECTIONS``, letting an unrelated service silently redirect the
    # broker and strand every enqueued job on a database no worker listens on.
    # Both spellings are named explicitly. A single-string ``validation_alias``
    # accepts only the alias, so ``TaskQueueConfig(queue_redis_url=...)`` bound
    # nothing and silently fell through to the localhost default on the
    # pydantic-settings version ``uv.lock`` pins; newer releases happen to also
    # match the field name. Listing both removes the dependence on which
    # release is installed, and widens nothing: it is the same env var name,
    # and the generic names this alias exists to keep out stay out.
    queue_redis_url: str | None = Field(
        default=None,
        validation_alias=AliasChoices("QUEUE_REDIS_URL", "queue_redis_url"),
    )

    def get_redis_url(self) -> str:
        """Get Redis URL with fallback logic."""
        return (
            self.redis_url
            or self.queue_redis_url
            # Matches StorageConfig.queue_redis_url and configs/.env.base so
            # producer and consumer agree when nothing is configured. Container
            # deployments set QUEUE_REDIS_URL explicitly (configs/.env.production).
            or "redis://localhost:6379/2"
        )

    # NoDecode + csv_list, same reason as dlq_replay_allowed_modules below:
    # `TASK_QUEUE_QUEUES=default,documents` must configure the queues, not
    # raise a SettingsError out of the whole task-queue configuration.
    queues: Annotated[list[str], NoDecode] = Field(
        default=["default", "documents", "analysis"]
    )
    default_queue: str = "default"

    # Task execution settings
    job_timeout: int = 3600  # 1 hour
    result_ttl: int = 86400  # 24 hours
    failure_ttl: int = 604800  # 7 days

    # Retry settings
    default_retry_count: int = 3
    default_retry_delay: int = 60

    # Admission control at enqueue. Both are off (0) by default, so nothing
    # changes unless a deployment sets them: one tenant (or one runaway
    # producer) enqueueing faster than the workers drain otherwise grows the
    # queue without bound, and every other tenant's work waits behind it.
    max_queue_depth: int = Field(
        default=0,
        ge=0,
        description=(
            "Refuse an enqueue (503, Retry-After) while the target queue "
            "already holds this many waiting jobs. 0 disables the cap."
        ),
    )
    max_tenant_inflight: int = Field(
        default=0,
        ge=0,
        description=(
            "Refuse an enqueue (429, Retry-After) while the tenant already has "
            "this many jobs queued or running. A job counts until it reaches a "
            "terminal status, or until its own timeout (with retries) has "
            "passed, so a job lost with its worker cannot hold a slot forever. "
            "0 disables the cap."
        ),
    )

    # Dead-letter retention. The DLQ is a diagnosis and replay aid, not an
    # archive: without a horizon every terminally-failed job stays in Redis
    # forever, so one bad deploy's failures sit in memory indefinitely.
    # Matches ``failure_ttl`` so the two views of a failed job expire together.
    # 0 disables expiry (keep forever) — only for a deployment that prunes the
    # DLQ by hand.
    dlq_retention_seconds: int = 604800  # 7 days

    # Replay allowlist. A DLQ row is data read back out of Redis, and RQ
    # resolves whatever dotted path it is handed — so a row naming `os.system`
    # is an import away from running. Replay refuses any reference that does
    # not start with one of these module prefixes. Empty list = no replay at
    # all, which is the fail-closed reading of "nothing is allowed".
    # ``NoDecode``: without it pydantic-settings JSON-decodes complex fields in
    # ``EnvSettingsSource`` *before* any validator runs, so the documented
    # ``core.,plugins.`` raises SettingsError out of the whole class — taking
    # enqueue, the worker, the monitor and the CLI down with it, not just
    # replay. Same idiom as baselith/core/config/security.py.
    dlq_replay_allowed_modules: Annotated[list[str], NoDecode] = Field(
        default=["baselith.core.", "baselith.plugins."],
        description=(
            "Comma-separated module prefixes a dead-lettered job may be "
            "replayed from. A stored function reference outside them is "
            "refused before any import happens."
        ),
    )

    @field_validator("queues", "dlq_replay_allowed_modules", mode="before")
    @classmethod
    def _parse_csv_lists(cls, value: Any) -> Any:
        """Accept ``a,b`` and a blank value, as well as a JSON array.

        Paired with ``NoDecode`` on both fields — see
        :mod:`baselith.core.config._collections` for why both halves are needed.
        """
        return csv_list(value)

    # Connection pool settings
    max_connections: int = 50  # cap connections on the shared queue Redis pool
    health_check_interval: float = 30.0  # idle-connection health-check seconds
    # Socket deadlines for the enqueue-side pool (producers, monitor, status,
    # dead-letter queue). Without them a Redis that accepts the TCP connection
    # but stops answering hangs the caller — an HTTP request enqueueing a job —
    # forever while it holds a pooled connection. The worker's blocking dequeue
    # opens its own connection (baselith.core.task_queue.worker), so these never cut a
    # long BLPOP short.
    socket_timeout: float = Field(
        default=10.0,
        gt=0.0,
        description=(
            "Per-operation read deadline, in seconds, on the enqueue-side "
            "task-queue Redis pool. Not applied to the worker's blocking "
            "dequeue connection."
        ),
    )
    socket_connect_timeout: float = Field(
        default=2.0,
        gt=0.0,
        description="TCP connect deadline, in seconds, for a new task-queue "
        "Redis connection.",
    )

    # The worker's own /metrics. The counters of a job end with its process, and
    # no scrape of the API ever sees them.
    metrics_port: int = Field(
        default=0,
        ge=0,
        le=65535,
        description=(
            "Port on which a queue worker serves GET /metrics: everything its "
            "jobs counted. 0 (the default) serves nothing. Needs "
            "PROMETHEUS_MULTIPROC_DIR in the worker's environment, and "
            "METRICS_PASSWORD unless METRICS_AUTH_REQUIRED=false. The API "
            "process does not read it."
        ),
    )
