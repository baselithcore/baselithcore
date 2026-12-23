"""Optional runtime services started/stopped by the app lifespan.

Extracted from :mod:`baselith.core.api.lifespan` for the module size cap. Each service
is configured via env and fail-open at startup: a service that cannot start
logs a warning and the app boots without it (degraded, never down). All are
opt-in except the update check, whose core-release notice is on by default.

Current services:

* **Run-events bridge** (``BASELITH_RUN_EVENTS_BRIDGE=redis``) — cross-replica
  fan-out of run events over Redis pub/sub, so any replica can serve any
  run's SSE feed, plus a log of recent progress (24 h,
  ``BASELITH_RUN_EVENTS_LOG_TTL_SECONDS``) a reconnecting feed catches up from.
* **Prompt sync** (``BASELITH_PROMPT_SYNC=postgres``) — durable prompt
  catalog: write-through Postgres backend + per-replica refresh loop, so
  runtime label promotion reaches every replica.
* **Webhook outbox relay** (``WEBHOOKS_ENABLED`` + ``WEBHOOK_OUTBOX_ENABLED``) —
  delivers the events ``WebhookService.publish`` queued, so a crash between a
  commit and its delivery does not lose the event.
* **Updates** — periodic check for newer releases. The core-release notice
  is **on by default** (``CORE_UPDATE_REPO`` defaults to the public core
  repository; set it empty to turn it off). The plugin check is opt-in via
  ``PLUGIN_UPDATE_SOURCES_FILE``: only fully verified newer plugin releases
  of its release mirrors are reported.
* **Update boot report** (``UPDATE_APPLY_ENABLED``) — each worker records the
  plugins it loaded so the one-click updater can verify a restart.
* **Workflows** (``WORKFLOWS_ENABLED``) - the workflow catalog, its cron
  scheduler and the MCP tools of exposed workflows
  (:class:`baselith.core.workflows.service.WorkflowService`).
* **Online evaluation** (``EVAL_ENABLED`` + ``EVAL_ONLINE_ENABLED``) — the
  sampled evaluation of production flows
  (:class:`baselith.core.evaluation.EvaluationService`), started through the
  lazy registry so a plugin that requires ``evaluation`` gets the same instance.
"""

from __future__ import annotations

import asyncio
import os
from typing import Any

from baselith.core.observability.logging import get_logger

logger = get_logger(__name__)

#: Total seconds a worker may spend on its update boot report.
_BOOT_REPORT_BUDGET = 30.0


async def _start_run_events_bridge(app: Any) -> None:
    """Start the cross-replica run-events bridge when it is configured."""
    if os.environ.get("BASELITH_RUN_EVENTS_BRIDGE", "").strip().lower() != "redis":
        return
    try:
        from baselith.core.config.orchestration import get_orchestration_config
        from baselith.core.orchestration.run_event_log import configured_log_ttl
        from baselith.core.orchestration.run_events_bridge import (
            RedisRunEventsBridge,
        )

        # The feeds read a run's checkpoint first: without a store nobody
        # could read the log.
        checkpointed = get_orchestration_config().checkpoint_enabled
        app.state.run_events_bridge = RedisRunEventsBridge(
            log_ttl_seconds=configured_log_ttl() if checkpointed else 0
        )
        await app.state.run_events_bridge.start()
    except Exception as exc:
        logger.warning("run_events_bridge_start_failed: %s", exc)


async def start_runtime_services(app: Any) -> None:
    """Start the opt-in runtime services; failures degrade, never abort."""
    from pathlib import Path

    from baselith.core.config.plugins import get_plugin_config
    from baselith.core.plugins.overlay import bundled_shadow_modules

    # The root the loader scanned, not a cwd-relative ``plugins``.
    plugins_root = Path(get_plugin_config().plugins_path)
    shadows = bundled_shadow_modules(plugins_root)
    if shadows:
        logger.error(
            "plugin_overlay_shadowed: modules of overlaid plugins were loaded from "
            "the bundled tree before the overlay registered: %s",
            ", ".join(shadows),
        )
    await _start_run_events_bridge(app)

    try:
        from baselith.core.prompts.sync import start_prompt_sync_from_env

        app.state.prompt_sync = await start_prompt_sync_from_env()
    except Exception as exc:
        logger.warning("prompt_sync_start_failed: %s", exc)

    try:
        from baselith.core.config.plugin_updates import get_plugin_update_config
        from baselith.core.plugin_updates.service import (
            PluginUpdateService,
            set_plugin_update_service,
        )

        update_cfg = get_plugin_update_config()
        if update_cfg.enabled:
            app.state.plugin_updates = PluginUpdateService(
                update_cfg, bundled_root=plugins_root
            )
            set_plugin_update_service(app.state.plugin_updates)
            await app.state.plugin_updates.start()
    except Exception as exc:
        logger.warning("plugin_updates_start_failed: %s", exc)

    await _start_webhook_outbox(app)
    await _start_online_evaluation(app)
    await _start_workflows(app)
    await _write_update_boot_report()
    _start_update_outcomes(app)


#: How often the web tier sweeps the one-click run store into the run metrics.
_OUTCOME_SWEEP_SECONDS = 60.0


def _start_update_outcomes(app: Any) -> None:
    """Count finished one-click runs and gauge stuck or failed ones (host installs).

    A no-op unless ``UPDATE_APPLY_ENABLED``. Every worker sweeps; the store's
    metering marks make each finished run count once.
    """
    try:
        from baselith.core.config.plugin_update_apply import get_update_apply_config

        apply_cfg = get_update_apply_config()
        if not apply_cfg.enabled:
            return
        from baselith.core.plugin_updates.apply.store import RunStore
        from baselith.core.plugin_updates.outcomes import run_sweeps

        stop = asyncio.Event()
        task = asyncio.create_task(
            run_sweeps(RunStore(apply_cfg.state_dir), _OUTCOME_SWEEP_SECONDS, stop),
            name="update-outcomes",
        )
        app.state.update_outcomes = (task, stop)
    except Exception as exc:  # metrics must never block a boot
        logger.warning("update_outcomes_start_failed: %s", type(exc).__name__)


async def _start_webhook_outbox(app: Any) -> None:
    """Start the webhook outbox relay when webhooks and the outbox are both on."""
    try:
        from baselith.core.config.webhooks import get_webhook_config

        config = get_webhook_config()
        if not (config.enabled and config.outbox_enabled):
            return
        from baselith.core.webhooks.service import get_webhook_service

        app.state.webhook_outbox_relay = get_webhook_service().build_relay()
        await app.state.webhook_outbox_relay.start()
    except Exception as exc:
        logger.warning("webhook_outbox_start_failed: %s", exc)


async def _start_workflows(app: Any) -> None:
    """Start the workflow catalog, scheduler and MCP sync when enabled."""
    try:
        from baselith.core.workflows.service import start_workflow_service

        await start_workflow_service(app)
    except Exception as exc:
        logger.warning("workflow_service_start_failed: %s", exc)


async def _start_online_evaluation(app: Any) -> None:
    """Start online evaluation when both evaluation switches are on."""
    try:
        from baselith.core.config.evaluation import get_evaluation_config

        config = get_evaluation_config()
        if not (config.enabled and config.online_enabled):
            return
        if getattr(app.state, "evaluation_service", None) is not None:
            return  # already started for a plugin that requires it
        from baselith.core.di.lazy_registry import get_lazy_registry

        app.state.evaluation_service = await get_lazy_registry().get_or_create(
            "evaluation"
        )
    except Exception as exc:
        logger.warning("online_evaluation_start_failed: %s", exc)


async def _write_update_boot_report() -> None:
    """Record what this worker loaded for the one-click updater (host installs).

    A no-op unless ``UPDATE_APPLY_ENABLED``; bounded by the activation timeout
    and any failure is logged and swallowed, so it can never block a boot.
    """
    try:
        from baselith.core.config.plugin_update_apply import get_update_apply_config

        apply_cfg = get_update_apply_config()
        if not apply_cfg.enabled:
            return
        from baselith.core._version import __version__
        from baselith.core.di.container import ServiceRegistry
        from baselith.core.plugin_updates.apply.boot_report import write_boot_report
        from baselith.core.plugin_updates.apply.store import RunStore
        from baselith.core.plugins import PluginRegistry

        if not ServiceRegistry.has(PluginRegistry):
            return
        await asyncio.wait_for(  # backstop over the report's own deadline
            write_boot_report(
                ServiceRegistry.get(PluginRegistry),
                RunStore(apply_cfg.state_dir),
                core_version=__version__,
                activation_timeout=_BOOT_REPORT_BUDGET,
            ),
            _BOOT_REPORT_BUDGET + 5.0,
        )
    except Exception as exc:  # the report must never block a boot
        logger.warning("plugin_update_boot_report_failed: %s", type(exc).__name__)


async def stop_runtime_services(app: Any) -> None:
    """Stop whatever runtime services were started (idempotent)."""
    bridge = getattr(app.state, "run_events_bridge", None)
    if bridge is not None:
        try:
            await bridge.stop()
        except Exception as exc:
            logger.warning("run_events_bridge_stop_failed: %s", exc)

    relay = getattr(app.state, "webhook_outbox_relay", None)
    if relay is not None:
        try:
            await relay.stop()
        except Exception as exc:
            logger.warning("webhook_outbox_stop_failed: %s", exc)

    prompt_sync = getattr(app.state, "prompt_sync", None)
    if prompt_sync is not None:
        try:
            await prompt_sync.stop()
        except Exception as exc:
            logger.warning("prompt_sync_stop_failed: %s", exc)

    # Stop sampling first: flows completing during the drain below are not
    # evaluated. The lazy registry's own teardown repeats this harmlessly.
    evaluation = getattr(app.state, "evaluation_service", None)
    if evaluation is not None and hasattr(evaluation, "shutdown"):
        try:
            await evaluation.shutdown()
        except Exception as exc:
            logger.warning("evaluation_service_stop_failed: %s", exc)

    try:
        from baselith.core.workflows.service import stop_workflow_service

        await stop_workflow_service(app)
    except Exception as exc:
        logger.warning("workflow_service_stop_failed: %s", exc)

    outcomes = getattr(app.state, "update_outcomes", None)
    if outcomes is not None:
        task, stop = outcomes
        stop.set()
        try:
            await asyncio.wait_for(task, 5.0)
        except Exception as exc:
            logger.warning("update_outcomes_stop_failed: %s", type(exc).__name__)
        app.state.update_outcomes = None

    plugin_updates = getattr(app.state, "plugin_updates", None)
    if plugin_updates is not None:
        try:
            from baselith.core.plugin_updates.service import set_plugin_update_service

            await plugin_updates.stop()
            set_plugin_update_service(None)
        except Exception as exc:
            logger.warning("plugin_updates_stop_failed: %s", exc)


async def drain_orchestrator() -> None:
    """Let the chat orchestrator finish its background memory writes.

    Runs before the storage pools close: a write still in flight when the
    Postgres/Redis pools go away fails with a closed-pool error and the turn's
    memory is lost. Reads the module global rather than ``get_chat_service()``
    so a process that never served a chat does not build one just to close it.
    """
    try:
        from baselith.core.chat import service as chat_service_module

        chat_service = chat_service_module._chat_service
        orchestrator = getattr(chat_service, "_agent", None)
        aclose = getattr(orchestrator, "aclose", None)
        if aclose is not None:
            await aclose()
    except Exception as exc:
        logger.warning("orchestrator_drain_failed: %s", exc)
    try:
        from baselith.core.config.memory import get_user_memory_config

        if get_user_memory_config().enabled:
            from baselith.core.services.user_memory.background import drain_learning

            await drain_learning(timeout=5.0)
    except Exception as exc:
        logger.warning("user_memory_drain_failed: %s", exc)


async def close_shared_clients() -> None:
    """Close the cached LLM services and the vector-store client (idempotent)."""
    try:
        from baselith.core.services.llm.runtime import close_llm_services

        await close_llm_services()
    except Exception as exc:
        logger.warning("llm_services_close_failed: %s", exc)
    try:
        from baselith.core.services.vectorstore.service import close_vectorstore_service

        await close_vectorstore_service()
    except Exception as exc:
        logger.warning("vectorstore_close_failed: %s", exc)


__all__ = [
    "close_shared_clients",
    "drain_orchestrator",
    "start_runtime_services",
    "stop_runtime_services",
]
