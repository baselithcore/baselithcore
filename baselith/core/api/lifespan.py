"""
API Lifespan Management.

Handles startup and shutdown logic for the FastAPI application, including
resource initialization, plugin loading, and rate limiter setup.
"""

import asyncio
import gc
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI

from baselith.core.api.startup_checks import (
    run_startup_health_checks,
    start_regulatory_subsystems,
    start_retention_scheduler,
    warm_auth_singletons,
    warm_memory_embedder,
)
from baselith.core.config import get_app_config, get_mcp_config, get_storage_config
from baselith.core.observability.logging import get_logger
from baselith.core.plugins.config_file import read_plugin_configs
from baselith.core.services.bootstrap import ensure_startup_bootstrap

logger = get_logger(__name__)

_app_config = get_app_config()
_storage_config = get_storage_config()

INDEX_BOOTSTRAP_BACKGROUND = getattr(_app_config, "index_bootstrap_background", False)
POSTGRES_ENABLED = getattr(_storage_config, "postgres_enabled", False)

# Strong references to fire-and-forget startup tasks so the event loop cannot
# garbage-collect them before they finish (see RUF006 / asyncio docs).
_BACKGROUND_TASKS: set[asyncio.Task[Any]] = set()


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """
    FastAPI Lifecycle:
    - initializes DB
    - creates the configured vector store's collection (Qdrant or pgvector)
    - indexes documents (full scan on first startup)
    """
    logger.info(
        "🚀 Starting FastAPI lifecycle (postgres=%s).",
        "on" if POSTGRES_ENABLED else "off",
    )

    from baselith.core.bootstrap.process import (
        check_configuration,
        start_error_tracking,
        start_telemetry,
    )
    from baselith.core.lifecycle.role import ProcessRole, set_process_role

    set_process_role(ProcessRole.API)
    check_configuration()

    # A worker recycled (UVICORN_LIMIT_MAX_REQUESTS) or respawned by the
    # supervisor leaves its live-gauge metric files behind; its replacement is
    # the first thing that can tell. No-op without PROMETHEUS_MULTIPROC_DIR.
    from baselith.core.observability._multiproc import reap_dead_worker_gauges

    reap_dead_worker_gauges()

    # Mark the process as draining on the first stop signal, so long-lived
    # streams (SSE, WebSocket) can end themselves instead of being cancelled
    # at the graceful-shutdown timeout. Must run inside the server's signal
    # capture, which is where the lifespan startup runs.
    from baselith.core.lifecycle.drain import install_drain_signal_hook

    install_drain_signal_hook()

    # Audit trail, compliance-profile check and the consent DSR provider — each
    # individually opt-in (see baselith.core.api.startup_checks). The audit trail comes
    # up first so every later startup step is already covered by it.
    start_regulatory_subsystems(app)

    # Setup OpenTelemetry tracing + metrics (centralized in observability.otel:
    # rich resource, sampling, OTLP traces/metrics, propagators, shutdown).
    # ``create_app`` already did this (it must: the middleware stack is frozen
    # before we get here). Idempotent, so this only covers other entrypoints.
    start_telemetry(app)
    start_error_tracking()

    logger.info(
        "⏩ Skipping eager service initialization (using lazy loading based on plugin requirements)"
    )

    # Import ServiceRegistry early so it's always available
    from baselith.core.di import ServiceRegistry

    # === LAZY LOADING: Analyze plugin requirements first ===
    logger.info("🔌 Initializing plugin system with lazy loading...")

    # One reader shared with create_app()'s middleware pre-discovery, so the
    # two never disagree on which plugins this process runs.
    plugin_configs: dict[str, Any] = read_plugin_configs()
    from baselith.core.bootstrap.plugin_host import (
        build_plugin_host,
        declare_resources,
        plugins_root,
    )
    from baselith.core.config.plugins import get_plugin_config

    root = plugins_root()

    analyzer = None
    try:
        from baselith.core.config import get_storage_config
        from baselith.core.db.schema import (
            init_core_schema_best_effort,
            should_run_core_schema_init,
        )
        from baselith.core.di.lazy_registry import get_lazy_registry

        resources = declare_resources(root, plugin_configs)
        analyzer = resources.analyzer
        required_resources = resources.required
        optional_resources = resources.optional
        lazy_registry = get_lazy_registry()

        core_resources_initialized = set()

        if get_storage_config().postgres_enabled:
            # One bounded probe whose outcome the later DB steps (core schema,
            # checkpoint store, health checks) reuse: a database that is down
            # costs boot seconds, not a DB_POOL_TIMEOUT per step.
            from baselith.core.db.reachability import probe_postgres

            if not await probe_postgres():
                logger.warning(
                    "🗄️ PostgreSQL unreachable at boot: starting degraded "
                    "(readiness reports it; DB steps retry lazily)."
                )

        if "postgres" in required_resources:
            logger.info("🗄️ Initializing Postgres (required by plugins)...")
            core_storage: Any = await lazy_registry.get_or_create("postgres")
            app.state.core_storage = core_storage
            core_resources_initialized.add("postgres")
        elif should_run_core_schema_init(
            required_resources, postgres_enabled=get_storage_config().postgres_enabled
        ):
            # `chat_feedback`, `interactions`, `feedback` and `tenants` are
            # core's tables, not a plugin's. Without this, a deployment whose
            # enabled plugins list Postgres as merely *optional* booted healthy
            # with no schema at all, and the first core write returned 500.
            logger.info(
                "🗄️ Initializing core Postgres schema (no plugin requires it)..."
            )
            if await init_core_schema_best_effort():
                core_resources_initialized.add("postgres")

        if "vectorstore" in required_resources:
            logger.info("📦 Initializing vector store (required by plugins)...")
            vectorstore_service: Any = await lazy_registry.get_or_create("vectorstore")
            core_resources_initialized.add("vectorstore")

        from baselith.core.interfaces.services import VectorStoreProtocol

        if "vectorstore" in core_resources_initialized:
            ServiceRegistry.register(VectorStoreProtocol, vectorstore_service)  # type: ignore[type-abstract]
            logger.debug("Registered VectorStore service (eager)")

    except ImportError as e:
        logger.warning(f"Feature not fully available: {e}")
        required_resources = set()
        optional_resources = set()

    from baselith.core.plugins import BackstageProvider, set_backstage_provider

    host = build_plugin_host(root, plugin_configs)
    plugin_registry = host.registry
    lifecycle_manager = host.lifecycle
    hot_reload_controller = host.controller

    # === Backstage Software Catalog integration ===
    _backstage_base_url = os.environ.get(
        "BASELITH_BASE_URL", f"http://localhost:{_app_config.port}"
    )
    # No fake default: an unconfigured docs site must yield NO Documentation
    # links in the catalog (a link to a non-resolving host is a broken link).
    _backstage_docs_url = os.environ.get("BASELITH_DOCS_URL")
    _backstage_source_location = os.environ.get(
        "BASELITH_CATALOG_SOURCE_LOCATION",
        "url:https://github.com/baselith/core/blob/main/",
    )
    # Optional human-facing "Manage Plugin" link ({plugin} placeholder), e.g.
    # http://<host>:8000/<console>/#/plugin/{plugin} on deployments that ship a
    # control-plane UI.
    _backstage_plugin_link = os.environ.get("BASELITH_PLUGIN_LINK_TEMPLATE")
    # When set to the repo root on the portal backend's filesystem, TechDocs
    # reads each plugin's docs from disk (a ``dir:`` ref) instead of a git host
    # — the fix for a self-hosted portal whose repo is private/unpushed.
    _backstage_local_root = os.environ.get("BASELITH_CATALOG_LOCAL_ROOT")
    backstage_provider = BackstageProvider(
        lifecycle_manager=lifecycle_manager,
        base_url=_backstage_base_url,
        docs_base_url=_backstage_docs_url,
        catalog_source_location=_backstage_source_location,
        catalog_local_root=_backstage_local_root,
        # Lazy: called at export time, after all plugin routers are mounted —
        # lets each plugin API entity embed its route-scoped OpenAPI contract.
        openapi_supplier=app.openapi,
        plugin_link_template=_backstage_plugin_link,
    )
    set_backstage_provider(backstage_provider, plugin_registry)
    hot_reload_controller.set_backstage_exporter(backstage_provider)
    app.state.backstage_provider = backstage_provider
    logger.info("📦 Backstage exporter initialized (base_url=%s)", _backstage_base_url)

    # Mount/lazy-activation hooks (extracted to _plugin_runtime for the
    # module size cap; same callbacks, now methods on PluginRuntimeHooks).
    from baselith.core.api._plugin_runtime import PluginRuntimeHooks

    hooks = PluginRuntimeHooks(
        app, plugin_registry, plugin_configs, lifecycle_manager, hot_reload_controller
    )
    _mount_plugin_static = hooks.mount_plugin_static
    _activate_plugin_for_runtime = hooks.activate_plugin_for_runtime

    plugin_registry.set_activation_callback(_activate_plugin_for_runtime)
    hot_reload_controller.set_runtime_activation_hook(hooks.on_plugin_activated)
    hot_reload_controller.set_config_provider(hooks.configured_plugin_config)

    discoveries = await host.discover(analyzer)

    # Attach pattern-detection hooks for all plugins now active (and future ones
    # that are enabled at runtime via the hot-reload controller).
    backstage_provider.attach_lifecycle_hooks(lifecycle_manager, plugin_registry)

    app.state.plugin_registry = plugin_registry
    app.state.lifecycle_manager = lifecycle_manager
    app.state.hot_reload_controller = hot_reload_controller

    for plugin_name, static_path in plugin_registry.get_all_static_paths().items():
        _mount_plugin_static(plugin_name, static_path)

    # Auto-activation at startup. The hot-reload controller exposes plugins
    # on-demand (POST /api/plugins/<name>/enable), but with ``PLUGIN_AUTO_LOAD``
    # set (default true) we eagerly activate every plugin marked ``enabled:
    # true`` in ``configs/plugins.yaml`` so their routers/handlers are mounted
    # before the first HTTP request lands. Without this the bare ``baselith
    # run`` only exposes core routes and every plugin endpoint is 404 until
    # an authenticated admin call flips the lifecycle state manually.
    try:
        if get_plugin_config().auto_load:
            await hooks.auto_activate(discoveries)
    except Exception as exc:
        logger.warning("Plugin auto-activation setup failed: %s", exc)

    try:
        from baselith.core.chat.service import initialize_chat_service_with_plugins

        initialize_chat_service_with_plugins(plugin_registry)
        logger.info("✅ Chat service initialized with plugin registry")
    except Exception as exc:
        logger.warning("Chat service unavailable (init skipped): %s", exc)

    if "evaluation" in required_resources:
        try:
            logger.info("⚖️ Initializing Evaluation Service (required by plugins)...")
            evaluation_service: Any = await lazy_registry.get_or_create("evaluation")
            app.state.evaluation_service = evaluation_service
        except Exception as e:
            logger.error(f"Failed to start Evaluation Service: {e}", exc_info=True)

    if "evolution" in required_resources:
        try:
            logger.info("🧬 Initializing Evolution Service (required by plugins)...")
            evolution_service: Any = await lazy_registry.get_or_create("evolution")
            app.state.evolution_service = evolution_service
        except Exception as e:
            logger.error(f"Failed to start Evolution Service: {e}", exc_info=True)

    # Warm the sentence-transformer embedder (see startup_checks) so the
    # first recall/RAG request after boot doesn't stall the event loop.
    await warm_memory_embedder(required_resources | optional_resources)

    if INDEX_BOOTSTRAP_BACKGROUND:
        logger.info(
            "📑 Scheduling background bootstrap (non-blocking startup). "
            "Server will be ready immediately."
        )
        _bootstrap_task = asyncio.create_task(ensure_startup_bootstrap())
        _BACKGROUND_TASKS.add(_bootstrap_task)
        _bootstrap_task.add_done_callback(_BACKGROUND_TASKS.discard)
    else:
        logger.info("📑 Running synchronous bootstrap (blocking startup).")
        await ensure_startup_bootstrap()

    # Durable checkpointing / HITL + crash recovery (cross-replica locked):
    # extracted to _recovery_startup for the module size cap.
    from baselith.core.api._recovery_startup import start_checkpoint_recovery

    await start_checkpoint_recovery(_BACKGROUND_TASKS)

    # === Eager auth/security singleton warmup + health checks ===
    # (baselith.core.api.startup_checks — also warms the async DB pool at startup)
    warm_auth_singletons()
    await run_startup_health_checks()

    # Enforce the storage-limitation principle (GDPR Art. 5(1)(e)): background
    # retention sweep. No-op unless PRIVACY_ENABLED and PRIVACY_RETENTION_DAYS>0.
    start_retention_scheduler(app)

    # Opt-in runtime services (run-events bridge, prompt sync): each is
    # env-gated and fail-open — see baselith.core.api._runtime_services.
    from baselith.core.api._runtime_services import start_runtime_services

    await start_runtime_services(app)

    # External MCP servers named in MCP_SERVERS: mounted into a pool on
    # app.state (the ReAct strategy falls back to their tools). Inert, and the
    # helper is not even imported, while the setting is empty.
    try:
        if get_mcp_config().mcp_servers:
            from baselith.core.api._mcp_startup import start_mcp_servers

            await start_mcp_servers(app)
    except Exception as exc:
        logger.warning("mcp_servers_start_failed: %s", exc)

    # Take the startup heap off the collector's books. Everything built above
    # — the app and its routers, the plugin registries, the config
    # singletons, the pools — lives until shutdown, yet every full collection
    # re-walked it: on the built app that is ~140k tracked objects and a
    # 16ms gen-2 pause, 0ms once frozen. Request-time garbage is still
    # collected as before; what the pass no longer traverses is the part
    # that was never garbage. The collect first drops the garbage startup
    # itself left behind, so the permanent generation holds only what lives.
    # Undone at shutdown, so a process that runs several lifespans (tests)
    # is not left with a permanent generation it never asked for.
    gc.collect()
    gc.freeze()

    try:
        yield
    finally:
        gc.unfreeze()
        # Ordered, isolated teardown: one failing step no longer skips the
        # pool drains and the telemetry flush after it (baselith.core.api._shutdown).
        from baselith.core.api._shutdown import shutdown_application

        await shutdown_application(app, _BACKGROUND_TASKS)
