"""
Storage configuration.

Database, GraphDB, and Redis settings.
"""

import logging
from typing import Any, Literal
from urllib.parse import quote_plus, urlencode, urlsplit

from pydantic import (
    AliasChoices,
    Field,
    SecretStr,
    field_serializer,
    model_validator,
)
from pydantic_settings import SettingsConfigDict

from baselith.core.config._aliased import AliasedSettings
from baselith.core.config._pg_conninfo import merge_conninfo
from baselith.core.config._pg_conninfo import transport_params as _transport_params
from baselith.core.config._secret_files import FileSecretsMixin
from baselith.core.config.environment import is_production_env
from baselith.core.config.overrides import overridable

# NOTE: Using direct logging.getLogger() here instead of baselith.core.observability.logging.get_logger()
# This is intentional: config modules initialize during framework bootstrap, before the
# observability infrastructure is fully set up. Direct logging prevents circular dependencies.
logger = logging.getLogger(__name__)


def _redis_url_is_unauthenticated(url: str) -> bool:
    """True for a plaintext ``redis://`` URL with no password (not ``rediss://``)."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    if parts.scheme != "redis":
        return False  # rediss:// (TLS) or other schemes are considered fine here
    return not parts.password


# Connection-string fields that may embed ``user:password@`` userinfo. They
# stay plain ``str`` because ~17 call sites consume them directly as DSNs, but
# every *serialization* surface redacts the credential (see
# ``_redact_credential_urls`` and ``__repr_args__``) so a config dump, a log
# breadcrumb or a Sentry frame can never carry the password in clear text.
_CREDENTIAL_URL_FIELDS = (
    "database_url",
    "db_replica_url",
    "graph_db_url",
    "cache_redis_url",
    "queue_redis_url",
)


def _redact_url(value: str | None) -> str | None:
    """Strip ``user:password@`` userinfo from a connection string, if present."""
    if not value:
        return value
    try:
        # Imported lazily: baselith.core.observability.redaction imports baselith.core.config at
        # module level, so a top-level import here would close a cycle during
        # bootstrap (see the module note above).
        from baselith.core.observability.redaction import redact_url_credentials

        return redact_url_credentials(value)
    except Exception as exc:  # pragma: no cover - redaction must never break config
        # Never log the value itself: it is the credentialed URL.
        logger.warning(
            "URL redaction failed (%s); the connection string is withheld",
            type(exc).__name__,
        )
        # Fail closed: the unredacted value is the credentialed URL.
        return "[REDACTED]"


class StorageConfig(FileSecretsMixin, AliasedSettings):
    """
    Storage configuration.

    Handles PostgreSQL, GraphDB (RedisGraph), and Cache Redis settings.

    Connection strings that can embed credentials are redacted on every
    serialization surface (``repr``, ``model_dump``, ``model_dump_json``);
    attribute access still returns the usable DSN.
    """

    model_config = SettingsConfigDict(
        case_sensitive=False,
        extra="ignore",
    )

    @field_serializer(*_CREDENTIAL_URL_FIELDS, when_used="always")
    def _redact_credential_urls(self, value: str | None) -> str | None:
        """Redact embedded credentials from DSNs on dump.

        ``model_dump()``/``model_dump_json()`` feed config breadcrumbs, debug
        endpoints and Sentry frames; a DSN like ``redis://:pw@host`` would put
        the password in every one of them. Attribute access is untouched, so
        callers still connect with the real value.
        """
        return _redact_url(value)

    def __repr_args__(self) -> Any:
        """Redact credential DSNs in ``repr()`` as well as in dumps.

        Pydantic builds ``repr`` from the raw field values, so the serializer
        above does not cover it — and ``repr(config)`` is exactly what ends up
        in a traceback frame.
        """
        for name, value in super().__repr_args__():
            if name in _CREDENTIAL_URL_FIELDS and isinstance(value, str):
                yield name, _redact_url(value)
            else:
                yield name, value

    # === PostgreSQL ===
    # Explicit alias pair, unlike the bare field it used to be. Every
    # neighbouring field names its env var, and callers (tests included) pass
    # the uppercase spelling as a keyword. That only worked because
    # pydantic-settings resolves init kwargs case-insensitively — behaviour
    # that differs across releases, so `StorageConfig(DATABASE_URL=...)`
    # silently produced `None` on the version `uv.lock` pins. Naming both
    # spellings makes the field independent of that.
    database_url: str | None = Field(
        default=None,
        validation_alias=AliasChoices("DATABASE_URL", "database_url"),
        description="Full database connection URL",
    )
    db_host: str = Field(default="postgres", alias="DB_HOST")
    db_port: int = Field(default=5432, alias="DB_PORT")
    db_name: str = Field(default="baselith", alias="DB_NAME")
    db_user: str = Field(default="baselith", alias="DB_USER")
    db_password: SecretStr = Field(default=SecretStr(""), alias="DB_PASSWORD")
    db_ssl_mode: str | None = Field(default=None, alias="DB_SSL_MODE")
    # Optional read replica. When set, callers using the read-only connection
    # API are routed here; unset means reads use the primary (no behaviour change).
    db_replica_url: str | None = Field(default=None, alias="DB_REPLICA_URL")

    @model_validator(mode="after")
    def _require_db_password_in_production(self) -> "StorageConfig":
        if is_production_env() and self.postgres_enabled:
            if not self.database_url and not self.db_password.get_secret_value():
                raise ValueError(
                    "DB_PASSWORD must be set when production mode is enabled and POSTGRES_ENABLED=true"
                )
        return self

    @model_validator(mode="after")
    def _warn_insecure_transport_in_production(self) -> "StorageConfig":
        """Warn (do not fail) when data-tier transport is unencrypted in prod.

        Credentials and PII transit these connections; TLS should be on. Kept
        as a warning rather than a hard error so it never breaks an existing
        deployment on upgrade — operators get an actionable signal to enable
        ``sslmode=require`` (Postgres) and ``rediss://``/AUTH (Redis).
        """
        if not is_production_env():
            return self

        # PostgreSQL: sslmode unset or in a non-encrypting mode.
        if self.postgres_enabled and not self.database_url:
            weak_ssl = (self.db_ssl_mode or "").lower() in (
                "",
                "disable",
                "allow",
                "prefer",
            )
            if weak_ssl:
                logger.warning(
                    "Postgres TLS not enforced in production (DB_SSL_MODE=%r). "
                    "Set DB_SSL_MODE=require (or verify-full) so credentials/PII "
                    "are not sent in plaintext.",
                    self.db_ssl_mode,
                )

        # Redis roles: plaintext scheme without embedded auth.
        for label, url in (
            ("GRAPH_DB_URL", self.graph_db_url),
            ("CACHE_REDIS_URL", self.cache_redis_url),
            ("QUEUE_REDIS_URL", self.queue_redis_url),
        ):
            if _redis_url_is_unauthenticated(url):
                logger.warning(
                    "%s uses an unauthenticated, non-TLS Redis connection in "
                    "production. Use rediss:// with AUTH/ACL so cache, graph, and "
                    "queue data (and pickled jobs) are not exposed to any host "
                    "that can reach Redis.",
                    label,
                )
        return self

    # min_size=2 keeps warm connections through cold start / traffic ramp so
    # early requests skip the TCP+TLS+auth handshake on the hot path; still
    # small enough that idle deployments hold a negligible connection budget.
    db_pool_min_size: int = Field(default=2, alias="DB_POOL_MIN_SIZE", ge=1)
    db_pool_max_size: int = Field(default=20, alias="DB_POOL_MAX_SIZE", ge=1)
    db_pool_timeout: float = Field(default=30.0, alias="DB_POOL_TIMEOUT", ge=0.1)
    db_pool_check: bool = Field(
        default=True,
        alias="DB_POOL_CHECK",
        description=(
            "Validate a pooled connection before handing it out. Without it a "
            "database restart, failover or `pg_terminate_backend` leaves every "
            "pooled connection dead, and each one surfaces as a 500 the first "
            "time it is used ('terminating connection due to administrator "
            "command') — the pool has no idea until the query fails. The check "
            "costs one lightweight round-trip per checkout; disable it only if "
            "that is measurably a problem and you accept the failover burst."
        ),
    )
    # Server-side budgets baked into every pooled connection's startup
    # options, in milliseconds (0 disables the Postgres guard). A statement
    # that outlives ``statement_timeout`` is cancelled by the server, so a
    # runaway query cannot hold a pooled connection indefinitely. The
    # idle-in-transaction cap kills a session that opened a transaction and
    # went quiet (leaked connection, crashed handler mid-transaction) before
    # the locks it holds block everyone else.
    db_statement_timeout_ms: int = Field(
        default=30_000, alias="DB_STATEMENT_TIMEOUT_MS", ge=0
    )
    db_idle_in_transaction_timeout_ms: int = Field(
        default=60_000, alias="DB_IDLE_IN_TRANSACTION_TIMEOUT_MS", ge=0
    )
    # Client-side transport budgets, merged into every DSN this class hands
    # out (see baselith.core.config._pg_conninfo); a parameter an explicit
    # DATABASE_URL already names wins. 0 leaves that knob to libpq / the OS.
    db_connect_timeout: int = Field(
        default=10,
        alias="DB_CONNECT_TIMEOUT",
        ge=0,
        description="libpq connect_timeout in seconds: a blackholed database "
        "fails the connect instead of waiting out the OS TCP timeout.",
    )
    db_tcp_keepalives_idle: int = Field(
        default=30,
        alias="DB_TCP_KEEPALIVES_IDLE",
        ge=0,
        description="Idle seconds before the first TCP keepalive probe, so a "
        "pooled connection whose peer vanished is detected.",
    )
    db_tcp_keepalives_interval: int = Field(
        default=10, alias="DB_TCP_KEEPALIVES_INTERVAL", ge=0
    )
    db_tcp_keepalives_count: int = Field(
        default=3, alias="DB_TCP_KEEPALIVES_COUNT", ge=0
    )
    db_tcp_user_timeout_ms: int = Field(
        default=60_000,
        alias="DB_TCP_USER_TIMEOUT_MS",
        ge=0,
        description="libpq tcp_user_timeout (Linux): how long sent data may "
        "stay unacknowledged before the connection is dropped.",
    )
    # Startup comparison of the schema revision against the packaged head
    # (baselith.core.api._schema_check). Unset: strict in production, skipped elsewhere.
    db_schema_check: Literal["strict", "warn", "off"] | None = Field(
        default=None,
        alias="DB_SCHEMA_CHECK",
        description="Startup schema-revision check: 'strict' refuses to start "
        "when the database is behind the packaged migration head, 'warn' logs "
        "it, 'off' skips it. Unset means strict in production, off elsewhere.",
    )
    db_prepared_statements: bool = Field(
        default=True,
        alias="DB_PREPARED_STATEMENTS",
        description=(
            "Let psycopg promote a query to a server-side prepared statement "
            "after it has run 5 times on a connection (its default "
            "prepare_threshold). Set false behind PgBouncer in transaction "
            "pooling mode older than 1.21 (or without max_prepared_statements): "
            "a statement prepared on one backend is then executed on another "
            "and fails with 'prepared statement \"_pg3_0\" does not exist'."
        ),
    )
    postgres_enabled: bool = Field(default=True, alias="POSTGRES_ENABLED")
    # Run `alembic upgrade head` inside the app lifespan at boot. Default True
    # for single-node/back-compat. Set False when migrations run as a
    # pre-deploy step (Helm hook Job / initContainer): a bad migration then
    # fails one Job instead of crash-looping the whole ReplicaSet, and pods
    # stop contending on the migration advisory lock during rolling deploys.
    db_migrations_on_startup: bool = Field(
        default=True, alias="DB_MIGRATIONS_ON_STARTUP"
    )
    # Row-Level-Security defense-in-depth. When True, every pooled connection
    # has the `app.tenant_id` GUC set to the request's tenant on checkout, so
    # tables with RLS policies (USING tenant_id = current_setting('app.tenant_id'))
    # are isolated at the database. OFF by default: enabling it has no effect
    # until RLS policies exist AND the app connects as a non-owner (or FORCE RLS)
    # role — so toggling the flag alone is a no-op and never a regression.
    db_rls_enabled: bool = Field(default=False, alias="DB_RLS_ENABLED")
    # How `app.tenant_id` is bound on a checkout (see baselith.core.db._tenant_binding).
    # "session": `set_config(..., false)` memoized per pooled connection — one
    # round-trip only when the tenant changes, correct with direct connections
    # and session pooling. "transaction": every checkout runs inside one
    # transaction and binds with `set_config(..., true)`, so the GUC lives
    # exactly as long as the transaction a transaction-mode pooler (PgBouncer
    # `pool_mode = transaction`) pins to one backend. `DB_PREPARED_STATEMENTS=
    # false` is the signal this configuration carries for such a pooler, so RLS
    # plus that flag is refused at boot unless the scope is "transaction".
    db_rls_tenant_scope: Literal["session", "transaction"] = Field(
        default="session",
        alias="DB_RLS_TENANT_SCOPE",
        description=(
            "How DB_RLS_ENABLED binds app.tenant_id: 'session' (set_config "
            "per session, memoized per pooled connection) or 'transaction' "
            "(each checkout is one transaction, set_config is "
            "transaction-local). Use 'transaction' behind a transaction-mode "
            "pooler such as PgBouncer pool_mode=transaction."
        ),
    )
    # Whether a store may run its own `CREATE TABLE IF NOT EXISTS` on the shared
    # pool at first use. `None` (the default) means "decide from the
    # environment": allowed outside production, refused in production, where the
    # migrations Job owns the schema and the runtime role should hold no DDL
    # rights. Set explicitly to override in either direction. See
    # `baselith.core.db.ddl.runtime_ddl_allowed`.
    db_runtime_ddl: bool | None = Field(default=None, alias="DB_RUNTIME_DDL")

    @property
    def session_options(self) -> str:
        """libpq ``options`` string applied to every pooled connection.

        Bakes the server-side budgets (``statement_timeout``,
        ``idle_in_transaction_session_timeout``) into the connection startup
        packet, so no per-checkout ``SET`` round-trip is needed.
        """
        return (
            f"-c statement_timeout={self.db_statement_timeout_ms} "
            "-c idle_in_transaction_session_timeout="
            f"{self.db_idle_in_transaction_timeout_ms}"
        )

    def rls_pooler_conflict(self) -> str | None:
        """Why RLS cannot be trusted with this pooling setup, or ``None``.

        Session-scoped tenant binding needs every statement of a checkout to
        reach the same backend. ``DB_PREPARED_STATEMENTS=false`` declares a
        transaction-mode pooler, where that only holds inside a transaction —
        which is what the ``transaction`` tenant scope provides.
        """
        if not self.db_rls_enabled or self.db_prepared_statements:
            return None
        if self.db_rls_tenant_scope == "transaction":
            return None
        return (
            "DB_RLS_ENABLED=true with DB_PREPARED_STATEMENTS=false and "
            "DB_RLS_TENANT_SCOPE=session: the tenant GUC is bound per session, "
            "which a transaction-mode pooler (PgBouncer pool_mode=transaction) "
            "does not preserve between statements, so row-level security would "
            "not isolate tenants. Set DB_RLS_TENANT_SCOPE=transaction, or use "
            "session pooling."
        )

    @property
    def prepare_threshold(self) -> int | None:
        """psycopg ``prepare_threshold`` for pooled connections.

        ``5`` is psycopg's own default; ``None`` disables server-side prepared
        statements (``DB_PREPARED_STATEMENTS=false``).
        """
        return 5 if self.db_prepared_statements else None

    @property
    def conninfo(self) -> str:
        """Build PostgreSQL connection info string.

        A plain ``@property``, deliberately **not** a ``@computed_field``: the
        DSN embeds ``db_password``, so exposing it through ``model_dump()`` /
        ``model_dump_json()`` (and therefore any config breadcrumb or Sentry
        frame) would leak the plaintext credential and defeat the ``SecretStr``
        wrapping of ``db_password``. Callers read it by attribute access; it is
        never part of the serialized model. ``replica_conninfo`` is a plain
        property for the same reason.
        """
        if self.database_url:
            return merge_conninfo(self.database_url, self.transport_params)

        user = quote_plus(self.db_user or "")
        _pw = self.db_password.get_secret_value() if self.db_password else ""
        password = quote_plus(_pw) if _pw else ""
        password_fragment = f":{password}" if password else ""
        host = self.db_host or "localhost"
        port = self.db_port or 5432

        query_params = {}
        if self.db_ssl_mode:
            query_params["sslmode"] = self.db_ssl_mode
        query_params.update(self.transport_params)
        query = f"?{urlencode(query_params)}" if query_params else ""

        return f"postgresql://{user}{password_fragment}@{host}:{port}/{self.db_name}{query}"

    @property
    def replica_conninfo(self) -> str | None:
        """Read-replica connection string, or ``None`` if no replica is set."""
        if not self.db_replica_url:
            return None
        return merge_conninfo(self.db_replica_url, self.transport_params)

    @property
    def transport_params(self) -> dict[str, str]:
        """libpq connect-timeout / keepalive parameters from the settings."""
        return _transport_params(
            connect_timeout=self.db_connect_timeout,
            keepalives_idle=self.db_tcp_keepalives_idle,
            keepalives_interval=self.db_tcp_keepalives_interval,
            keepalives_count=self.db_tcp_keepalives_count,
            tcp_user_timeout_ms=self.db_tcp_user_timeout_ms,
        )

    # === GraphDB ===
    graph_db_enabled: bool = Field(default=True, alias="GRAPH_DB_ENABLED")
    graph_db_url: str = Field(default="redis://localhost:6379", alias="GRAPH_DB_URL")
    graph_db_name: str = Field(default="agent_graph", alias="GRAPH_DB_NAME")
    graph_db_timeout: float = Field(default=2.0, alias="GRAPH_DB_TIMEOUT", ge=0.1)
    # Deprecated, no effect: no retrieval path queries the graph yet.
    graph_similar_top_k: int = Field(
        default=5,
        alias="GRAPH_SIMILAR_TOP_K",
        ge=1,
        description="Deprecated, no effect: nothing reads it",
    )
    graph_rag_enabled: bool = Field(
        default=False,
        alias="GRAPH_RAG_ENABLED",
        description="Deprecated, no effect: nothing reads it",
    )
    graph_cache_ttl: int = Field(default=3600, alias="GRAPH_CACHE_TTL")

    # === Cache Backend ===
    # For now, simplistic cache config. Ideally dedicated CacheConfig.
    cache_backend: str = Field(default="local", alias="CACHE_BACKEND")
    cache_redis_url: str = Field(
        default="redis://localhost:6379/1", alias="CACHE_REDIS_URL"
    )
    cache_redis_prefix: str = Field(default="baselithcore", alias="CACHE_REDIS_PREFIX")

    # === Task Queue ===
    queue_redis_url: str = Field(
        default="redis://localhost:6379/2", alias="QUEUE_REDIS_URL"
    )

    # Cost control / Performance related to usage
    graph_query_limit: int = Field(default=30, alias="GRAPH_QUERY_LIMIT", ge=1)
    graph_max_hops: int = Field(default=3, alias="GRAPH_MAX_HOPS", ge=1)
    graph_query_timeout: float = Field(
        default=5.0,
        alias="GRAPH_QUERY_TIMEOUT",
        ge=0.1,
        description="Deprecated, no effect: nothing reads it",
    )
    # Per-request cap on *relational* (Postgres) queries. Distinct from the graph
    # (Cypher) budget above: a single agentic HTTP request legitimately issues
    # hundreds of SQL statements (tool reads + the final transcript write), so
    # the tight graph limit must never gate SQL. 0 = unlimited (default) — set a
    # positive value only to guard against pathological query fan-out.
    sql_query_limit: int = Field(default=0, alias="SQL_QUERY_LIMIT", ge=0)


# Global instance
_storage_config: StorageConfig | None = None


@overridable(StorageConfig)
def get_storage_config() -> StorageConfig:
    """Get or create the global storage configuration instance."""
    global _storage_config
    if _storage_config is None:
        _storage_config = StorageConfig()
        logger.info(
            f"Initialized StorageConfig with pg_enabled={_storage_config.postgres_enabled}, graph_enabled={_storage_config.graph_db_enabled}"
        )
    return _storage_config
