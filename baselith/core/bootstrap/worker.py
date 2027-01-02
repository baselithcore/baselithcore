"""Start-up of a queue worker, split across the fork.

A worker runs every job in a process forked for it, which leaves by ``os._exit``:
no ``atexit``, no interpreter shutdown. So each piece of the shared bootstrap
(:mod:`baselith.core.bootstrap.process`) runs on the side where it is safe:

* :func:`prepare_worker`, in the worker, before it takes a job: logging, the checks
  that may refuse a start, error tracking, and the code jobs need, plugins
  included. A forked job inherits all of it.
* :func:`job_process`, around a job in its own process: what holds a file or a
  thread, neither of which survives a fork (the audit trail, the trace exporter,
  the log writer), opened when the job starts and written out when it ends.
* :func:`activate_plugins`, on the loop of a job that runs an agent: every plugin
  the API would have active, so the run finds the same intents, tools and policies.
  With ``BASELITH_RUN_EVENTS_BRIDGE=redis`` the job also joins the run-events
  bridge: its events reach the API's subscribers, and a cancel or a stop reaches it.
  A plugin's ``initialize`` therefore runs once per agent job;
  :func:`~baselith.core.lifecycle.role.process_role` tells it where it is, and
  ``worker: false`` in its block of ``configs/plugins.yaml`` keeps it out.
* :func:`wind_down`, on the same loop before it closes: what the job started is
  stopped.

Left to the API: the external MCP servers of ``MCP_SERVERS``, the prompt sync and
every periodic sweep.
"""

from __future__ import annotations

import asyncio
import contextvars
import os
import socket
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from baselith.core.bootstrap._job_flush import FLUSH_TIMEOUT_S, FlushMemory
from baselith.core.bootstrap.process import (
    check_compliance_profile,
    check_configuration,
    drain_orchestrator,
    start_error_tracking,
    start_telemetry,
)
from baselith.core.lifecycle.role import ProcessRole, set_process_role
from baselith.core.observability.logging import get_logger

if TYPE_CHECKING:
    from baselith.core.bootstrap.plugin_host import PluginHost, PluginResources
    from baselith.core.orchestration.run_events_bridge import RedisRunEventsBridge
    from baselith.core.plugins._activator import PluginActivator

logger = get_logger(__name__)

__all__ = [
    "activate_plugins",
    "check_worker_start",
    "job_process",
    "prepare_worker",
    "wind_down",
]

#: Longest the plugins and the orchestrator of a job may take to stop, together.
WIND_DOWN_TIMEOUT_S = 15.0
#: What waits for the writes a job started and did not wait for, by module.
_PENDING_WRITES = (
    ("baselith.core.services.llm.usage_sinks", "drain_usage_sinks"),
    ("baselith.core.observability.audit", "flush_pending_audit_events"),
)


@dataclass
class _Runtime:
    """The plugin host of this process, and whether its plugins were started."""

    host: PluginHost
    activator: PluginActivator
    resources: PluginResources
    discoveries: dict[str, Any]
    active: bool = False


_runtime: _Runtime | None = None
_bridge: RedisRunEventsBridge | None = None
#: Shared with the processes of the jobs, so created before any is forked.
_flush_memory: FlushMemory | None = None


# -- in the worker, before any job ------------------------------------------


def check_worker_start() -> None:
    """Set up logging and refuse to start where the API would refuse.

    Raises:
        AuditChainKeyError: The audit trail must be keyed and there is no key.
        ComplianceProfileError: Strict profile, and the configuration has a gap.
    """
    from baselith.core.observability.logging import ensure_configured
    from baselith.core.observability.logging._forked import write_nothing_while_forking

    set_process_role(ProcessRole.WORKER)
    ensure_configured()
    write_nothing_while_forking()
    check_configuration()
    _open_audit_trail()
    # Opened to find out whether it can be: a job's process opens its own.
    _close_audit_trail()
    check_compliance_profile()


def prepare_worker() -> None:
    """Bring the worker up, once, before it takes a job.

    Raises:
        AuditChainKeyError: See :func:`check_worker_start`.
        ComplianceProfileError: See :func:`check_worker_start`.
    """
    global _flush_memory
    check_worker_start()
    _flush_memory = FlushMemory()
    start_error_tracking()
    if _telemetry_enabled():
        _quietly(_import_telemetry, "telemetry_import")
    try:
        asyncio.run(_load_plugins())
    except Exception as exc:  # a job that needs them tries again, and reports it
        logger.error("worker_plugins_not_loaded", error=str(exc), exc_info=True)
        from baselith.core.plugins.guards import install_unresolved_guards

        install_unresolved_guards()
    from baselith.core.task_queue.jobs import preload

    # Last: it ends with ``gc.freeze``, which covers all that was loaded so far.
    preload()


def _telemetry_enabled() -> bool:
    from baselith.core.config import get_app_config

    return bool(getattr(get_app_config(), "telemetry_enabled", False))


def _import_telemetry() -> None:
    """Load the tracing SDK here, so that no job's process has to."""
    import opentelemetry.sdk.trace.export  # noqa: F401

    import baselith.core.observability._span_drops
    import baselith.core.observability.otel  # noqa: F401


async def _load_plugins() -> _Runtime:
    """Discover the enabled plugins and import their code; start none of them."""
    global _runtime
    if _runtime is not None:
        return _runtime
    from baselith.core.bootstrap.plugin_host import (
        build_plugin_host,
        declare_resources,
        plugins_root,
    )
    from baselith.core.config.plugins import get_plugin_config
    from baselith.core.plugins._activator import PluginActivator
    from baselith.core.plugins.config_file import (
        read_plugin_configs,
        worker_plugin_configs,
    )

    configs = worker_plugin_configs(read_plugin_configs())
    root = plugins_root()
    resources = declare_resources(root, configs)
    host = build_plugin_host(root, configs)
    activator = PluginActivator(host.registry, configs, host.lifecycle, host.controller)
    host.registry.set_activation_callback(activator.activate_plugin_for_runtime)
    host.controller.set_config_provider(activator.configured_plugin_config)
    discoveries = await host.discover(resources.analyzer)
    if get_plugin_config().auto_load:
        await activator.preload(discoveries)
    _runtime = _Runtime(host, activator, resources, discoveries)
    return _runtime


# -- in the process of a job ------------------------------------------------


async def activate_plugins() -> None:
    """Start the plugins on the running loop and hand their registry to the chat.

    Follows ``PLUGIN_AUTO_LOAD`` as the API does: with it off, a plugin starts when
    an intent it serves comes up. One that fails to start is logged and left out,
    and the run goes on without it. Idempotent.
    """
    await _join_bridge()
    runtime = await _load_plugins()
    if runtime.active:
        return
    runtime.active = True
    from baselith.core.chat.service import initialize_chat_service_with_plugins
    from baselith.core.config.plugins import get_plugin_config

    if "vectorstore" in runtime.resources.required:
        _quietly(_register_vectorstore, "vectorstore")
    if get_plugin_config().auto_load:
        await runtime.activator.auto_activate(runtime.discoveries)
    initialize_chat_service_with_plugins(runtime.host.registry)


async def _join_bridge() -> None:
    """Connect this job to the run-control channel, before its run can start.

    One that cannot be joined leaves the run out of an operator's reach, so it is
    logged as an error: a cancel then answers that nobody confirmed it.
    """
    global _bridge
    # Asked here too: a deployment without the bridge must not load its module.
    if _bridge is not None or not os.environ.get("BASELITH_RUN_EVENTS_BRIDGE"):
        return
    try:
        from baselith.core.orchestration.run_events_bridge import (
            start_configured_bridge,
        )

        _bridge = await start_configured_bridge()
    except Exception as exc:
        logger.error("job_run_control_unavailable", error=str(exc), exc_info=True)


async def _leave_bridge() -> None:
    """Send the events still queued, the run's outcome among them, and leave."""
    global _bridge
    bridge, _bridge = _bridge, None
    if bridge is None:
        return
    try:
        await bridge.stop(drain_timeout=FLUSH_TIMEOUT_S)
    except Exception as exc:
        logger.warning("job_run_control_stop_failed", error=str(exc))


def _register_vectorstore() -> None:
    """What a plugin that requires it looks up. Its collection is the API's to create."""
    from baselith.core.di import ServiceRegistry
    from baselith.core.interfaces.services import VectorStoreProtocol
    from baselith.core.services.vectorstore.service import get_vectorstore_service

    ServiceRegistry.register(VectorStoreProtocol, get_vectorstore_service())  # type: ignore[type-abstract]


async def wind_down() -> None:
    """Stop what the job started, on the loop it ran on, before that loop closes.

    In the order the API uses: the orchestrator's pending memory writes, the
    plugins, then the ledger writes and audit events any of them may have left
    running, and the run-control channel last. Never raises.
    """
    global _runtime
    runtime = _runtime
    if runtime is not None and runtime.active:
        # A stopped plugin does not start again: another job in this process (a
        # worker that does not fork) gets new ones.
        _runtime = None
        try:
            async with asyncio.timeout(WIND_DOWN_TIMEOUT_S):
                await drain_orchestrator()
                for plugin in runtime.host.registry.get_all():
                    await _stop_plugin(runtime.host.registry, plugin)
        except TimeoutError:
            logger.warning("job_wind_down_incomplete", timeout_s=WIND_DOWN_TIMEOUT_S)
    for module, drain in _PENDING_WRITES:
        # Looked up, not imported: most jobs bill and audit nothing.
        loaded = sys.modules.get(module)
        if loaded is None:
            continue
        try:
            await getattr(loaded, drain)(timeout=FLUSH_TIMEOUT_S)
        except Exception as exc:
            logger.warning("job_pending_writes_lost", drain=drain, error=str(exc))
    await _leave_bridge()


async def _stop_plugin(registry: Any, plugin: Any) -> None:
    """Stop one plugin: its background tasks, then itself.

    Not ``registry.unregister``, which records an unload in the audit trail: the
    deployment did not take the plugin out of service, a job ended.
    """
    name = plugin.metadata.name
    try:
        await registry.cancel_plugin_tasks(name)
        await plugin.shutdown()
    except (Exception, SystemExit) as exc:
        logger.warning("job_plugin_stop_failed", plugin=name, error=repr(exc))


@contextmanager
def job_process() -> Iterator[None]:
    """Open what this process records to; write it all out when the job ends.

    The job's outcome is never touched: a trail or a collector that cannot be
    reached is logged.
    """
    from baselith.core.observability.logging._forked import (
        flush_logging,
        resume_logging,
    )

    _quietly(resume_logging, "logging")
    _quietly(_open_audit_trail, "audit_trail")
    if _telemetry_enabled():
        # The worker is the instance that reports, not this short-lived process.
        instance = f"{socket.gethostname()}:{os.getppid()}"
        _quietly(lambda: start_telemetry(instance_id=instance), "telemetry")
    try:
        yield
    finally:
        _flush()
        _quietly(flush_logging, "logging")


def _flush() -> None:
    """Write out the audit trail and the telemetry, for as long as each may take.

    In a thread: both wait for a file lock or a collector, and neither can be
    interrupted. The process exits right after, whatever is left. Only the wait for
    the collector gets shorter while it is down (:mod:`._job_flush`): the audit
    records go first and always have the full time.
    """
    deadline = time.monotonic() + FLUSH_TIMEOUT_S
    audit_written = threading.Event()
    # In the job's context, so what it logs still names the job.
    context = contextvars.copy_context()
    closer = threading.Thread(
        target=context.run,
        args=(_write_out, audit_written),
        name="job-flush",
        daemon=True,
    )
    closer.start()
    if not audit_written.wait(FLUSH_TIMEOUT_S):
        logger.warning(
            "job_flush_incomplete", waiting_for="audit_trail", timeout_s=FLUSH_TIMEOUT_S
        )
        return
    memory = _flush_memory or FlushMemory()
    timeout = memory.timeout(FLUSH_TIMEOUT_S)
    left = max(deadline - time.monotonic(), 0.0)
    closer.join(min(timeout, left))
    finished = not closer.is_alive()
    # A wait the audit trail cut short says nothing about the collector.
    if finished or left >= timeout / 2:
        memory.record(finished=finished, waited=timeout)
    if not finished:
        logger.warning(
            "job_flush_incomplete",
            waiting_for="telemetry",
            timeout_s=timeout,
            spans_lost=_count_unsent_spans(),
        )


def _write_out(audit_written: threading.Event) -> None:
    _quietly(_close_audit_trail, "audit_trail")
    audit_written.set()
    otel = sys.modules.get("baselith.core.observability.otel")
    if otel is not None:
        _quietly(otel.shutdown_telemetry, "telemetry")


def _count_unsent_spans() -> int:
    # Looked up, not imported: with no exporter there is nothing to count.
    drops = sys.modules.get("baselith.core.observability._span_drops")
    try:
        return drops.count_unsent_spans() if drops is not None else 0
    except Exception as exc:  # the job is over: its outcome stands
        logger.warning("worker_step_failed", step="span_count", error=str(exc))
        return 0


# -- shared -----------------------------------------------------------------


def _open_audit_trail() -> None:
    from baselith.core.observability.audit_setup import configure_audit_logging

    configure_audit_logging()


def _close_audit_trail() -> None:
    """Commit and close the durable trail, and leave no logger pointing at it."""
    from baselith.core.observability.audit import reset_audit_logger
    from baselith.core.observability.audit_setup import get_durable_audit_sink

    sink = get_durable_audit_sink()
    if sink is not None:
        sink.close()
        reset_audit_logger()


def _quietly(step: Callable[[], Any], name: str) -> None:
    try:
        step()
    except Exception as exc:
        logger.warning("worker_step_failed", step=name, error=str(exc))
