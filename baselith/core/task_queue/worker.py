"""
Task Queue Worker.

Provides the background worker implementations that process enqueued tasks.
Includes multi-tenant context restoration to ensure correct isolated execution.

Four properties of this module are load-bearing and easy to lose:

* **The scheduler must be on.** ``TaskScheduler.enqueue_in``/``enqueue_at``
  park jobs in RQ's ``ScheduledJobRegistry``; a plain ``worker.work()`` never
  looks at that registry, so *delayed* jobs are accepted and then silently
  never run. Any producer that reschedules itself (a simulation tick chain,
  a retry-with-backoff) would execute exactly once and then stop. Every
  worker started here runs with ``with_scheduler=True``.
* **Failures must be durable.** A job that raised, or whose process or worker
  was killed, lands in the dead-letter queue, not only in RQ's failed registry.
* **A job keeps the identity it was enqueued with.** Tenant, user, owning
  plugin and the plugin's pinned LLM policy are restored from the job's
  metadata before it runs. Without this a plugin pinned to one provider had its
  HTTP calls served by that provider and its background work by the deployment
  default — the same plugin answering from two different models, with nothing on
  screen to say so.
* **What a job bills is handed off.** Most jobs run with no plugin started, so a
  plugin's usage sink does not run with them: the usage a job billed (and so the
  per-plugin cost a dashboard attributes) was lost. The work horse collects the
  turns the job billed and pushes them to Redis before it exits; see
  :mod:`baselith.core.services.llm.usage_outbox` for the other half.

What a worker sets up before it takes a job, and what each job's process opens
and writes out, is in :mod:`baselith.core.bootstrap.worker`.
"""

import logging
import os
import signal
import sys
from contextlib import AbstractContextManager, nullcontext
from multiprocessing import Process
from typing import Any

from redis import Redis
from rq import Queue, Worker

from baselith.core.auth.principal import (
    AgentPrincipal,
    bind_principal,
    reset_principal,
)
from baselith.core.config import get_task_queue_config
from baselith.core.context import (
    get_current_tenant_id,
    reset_tenant_context,
    reset_user_context,
    set_tenant_context,
    set_user_context,
)
from baselith.core.observability.logging import get_logger, redact_url_credentials
from baselith.core.services.llm.usage_outbox import collect_job_usage
from baselith.core.task_queue.supervisor import (
    DEFAULT_STOP_TIMEOUT_S,
    WorkerSupervisor,
)
from baselith.core.task_queue.trace_context import consumer_span, job_log_context

logger = get_logger(__name__)


def _rls_enabled() -> bool:
    """Whether row-level security is switched on for this deployment."""
    try:
        from baselith.core.db.connection import DB_RLS_ENABLED
    except ImportError:  # pragma: no cover - depends on the installed core
        return False
    return bool(DB_RLS_ENABLED)


def _system_tenant_scope() -> AbstractContextManager[Any] | None:
    """``baselith.core.db.connection.system_tenant_scope()``, when this core has it.

    Imported lazily and guarded: the helper is a newer addition, and a worker
    must keep draining its queue on a core that predates it.
    """
    try:
        from baselith.core.db.connection import system_tenant_scope
    except ImportError:  # pragma: no cover - depends on the installed core
        return None
    return system_tenant_scope()


def _bind_job_principal(meta: dict[str, Any]) -> Any:
    """Bind the principal a job was enqueued under, or ``None`` when it carried none.

    Only the absence of the record means "no cap". A record that is present and
    cannot be understood is a principal that holds nothing, never a guess: a cap
    that has gone unreadable must not turn into the owner's whole authority.
    """
    if "principal" not in meta:
        return None
    return bind_principal(AgentPrincipal.from_dict(meta["principal"]))


def _tenant_for(
    meta: dict[str, Any],
) -> tuple[str | None, AbstractContextManager | None]:
    """Resolve how to bind identity for a job, from its metadata.

    Returns ``(tenant_id, system_scope)`` — exactly one is set.

    A job that names a tenant simply gets it. A job that names none is
    out-of-request work, and what that should mean depends on RLS:

    * **RLS off** — nothing reads ``app.tenant_id`` for access control, so the
      historical ``"default"`` fallback is kept. Switching such a job to a new
      tenant id would silently move its cache and memory namespaces.
    * **RLS on** — ``"default"`` is another tenant's rows, and
      ``_current_tenant_for_session`` refuses to invent a tenant at all, so the
      job needs an explicit identity: ``system_tenant_scope()``.
    """
    tenant_id = meta.get("tenant_id")
    if tenant_id:
        return str(tenant_id), None
    scope = _system_tenant_scope() if _rls_enabled() else None
    return (None, scope) if scope is not None else ("default", None)


class TenantAwareWorker(Worker):
    """
    Context-sensitive background processor.

    An RQ-based worker that automatically restores multi-tenant
    context (tenant_id) before executing background jobs. Ensures
    data isolation and correct configuration loading for asynchronous
    tasks.
    """

    def execute_job(self, job: Any, queue: Any, *rest: Any) -> None:
        """Run the job in its own process, then fold the metric files it left.

        After it, however it ended: a killed process leaves its counts too.
        """
        try:
            super().execute_job(job, queue, *rest)
        finally:
            from baselith.core.observability._multiproc_compact import (
                compact_finished_jobs,
            )

            compact_finished_jobs()

    def perform_job(self, job: Any, queue: Any, *execution: Any) -> bool:
        """Wraps job execution with the context it was enqueued under.

        Six things happen around ``super().perform_job`` (rq 3 adds ``execution``):

        1. **Identity** — tenant, user, plugin and the plugin's pinned LLM
           policy are restored from the job's metadata; see :func:`_tenant_for`
           for what a job that names no tenant resolves to. So is the run
           policy, which can only narrow this process's own.
        2. **Trace** — a ``CONSUMER`` span parented on the ``traceparent`` the
           enqueuer left in the metadata, so the job appears inside the trace
           that asked for it instead of starting an orphan.
        3. **Log context** — tenant, job and run id are on every line logged
           until the job ends, and on none after it.
        4. **Usage** — every turn the job bills is collected and handed off to
           the outbox when it ends, whether it succeeded or raised; see
           :mod:`baselith.core.services.llm.usage_outbox`.
        5. **Records** — the audit trail, the trace exporter and the log of this
           process are opened before the job and written out after it: a work
           horse leaves by ``os._exit``, which flushes nothing. See
           :func:`baselith.core.bootstrap.worker.job_process`.
        6. **Teardown** — every context token is released in ``finally``, in
           reverse order, even when the job raises.
        """
        from baselith.core.bootstrap.worker import job_process
        from baselith.core.context import reset_plugin_context, set_plugin_context
        from baselith.core.orchestration.run_policy_scope import (
            RunPolicyScope,
        )
        from baselith.core.orchestration.run_policy_scope import (
            policy_from_meta as run_policy_from_meta,
        )
        from baselith.core.services.llm.policy import (
            bind_llm_policy,
            policy_from_meta,
            reset_llm_policy,
        )

        meta = job.meta or {}
        tenant_id, system_scope = _tenant_for(meta)
        user_id = meta.get("user_id")
        plugin = meta.get("plugin")
        policy = policy_from_meta(meta.get("llm_policy"))

        token = set_tenant_context(tenant_id) if tenant_id else None
        user_token = set_user_context(user_id) if user_id else None
        principal_token = _bind_job_principal(meta)
        plugin_token = set_plugin_context(plugin) if plugin else None
        # Bound, not resolved: this process has no policy resolver installed.
        policy_token = bind_llm_policy(policy) if policy is not None else None
        queue_name = str(
            getattr(queue, "name", None) or getattr(job, "origin", None) or "default"
        )
        try:
            with system_scope or nullcontext():
                # After the tenant: this process's own policy for it, narrowed by
                # the one the job was enqueued under.
                with (
                    job_log_context(job, get_current_tenant_id()),
                    RunPolicyScope(run_policy_from_meta(meta), lock=True),
                    job_process()
                    if getattr(self, "is_horse", False)
                    else nullcontext(),
                    consumer_span(job, queue_name),
                    collect_job_usage(getattr(self, "connection", None)),
                ):
                    # RQ ships no py.typed, so the base method is `Any`.
                    performed: bool = super().perform_job(job, queue, *execution)
                    return performed
        finally:
            if token is not None:
                reset_tenant_context(token)
            if user_token is not None:
                reset_user_context(user_token)
            if principal_token is not None:
                reset_principal(principal_token)
            if plugin_token is not None:
                reset_plugin_context(plugin_token)
            if policy_token is not None:
                reset_llm_policy(policy_token)


def _drop_job_arguments(record: logging.LogRecord) -> bool:
    """Take a failed job's arguments off RQ's log record; the line itself stays.

    RQ attaches them as extra fields, which a structured sink (the OpenTelemetry
    log exporter) sends out with the line.
    """
    for name in ("arguments", "kwargs"):
        record.__dict__.pop(name, None)
    return True


def build_worker(queue_names: list[str], connection: Redis) -> TenantAwareWorker:
    """Create a tenant-aware worker wired to the dead-letter handler.

    ``RQ_WORKER_NAME`` names the worker in Redis instead of RQ's random hex.
    Without it a worker's registration cannot be tied back to the process that
    owns it, so nothing outside the process can answer "is *my* worker still
    alive?" — which is exactly what a container liveness check has to ask. Set
    it to the pod name and the check becomes an equality test.

    Args:
        queue_names: Queues to listen on, in priority order.
        connection: Redis connection to the task-queue database.

    Returns:
        A worker ready to ``work()``.
    """
    from baselith.core.task_queue import dead_letter

    logging.getLogger("rq.worker").addFilter(_drop_job_arguments)
    queues = [Queue(name, connection=connection) for name in queue_names]
    return TenantAwareWorker(
        queues,
        connection=connection,
        name=os.getenv("RQ_WORKER_NAME") or None,
        exception_handlers=[dead_letter.dead_letter_handler],
        work_horse_killed_handler=dead_letter.job_killed_handler,
        # The description of a job enqueued through RQ itself, or before an
        # upgrade, quotes its arguments: the log names the job by its id.
        log_job_description=False,
    )


def _connect(redis_url: str) -> Redis:
    """Open the worker's Redis connection with bounded connects.

    ``socket_connect_timeout`` bounds a connect to a Redis that is down or
    unroutable. ``socket_timeout`` is deliberately left for RQ to set: its
    ``Worker`` raises it to ``dequeue_timeout + 10`` so the blocking BLPOP
    dequeue is never cut short, which a shorter enqueue-side deadline would do.
    """
    config = get_task_queue_config()
    connection: Redis = Redis.from_url(
        redis_url,
        socket_connect_timeout=config.socket_connect_timeout,
        health_check_interval=config.health_check_interval,
    )
    return connection


def run_worker(
    redis_url: str, queue_names: list[str], with_scheduler: bool = True
) -> None:
    """Run one worker in the current process until it is stopped.

    Module-level (not a closure) so it can be used as a
    :class:`multiprocessing.Process` target under both fork and spawn.

    Args:
        redis_url: Task-queue Redis URL.
        queue_names: Queues to listen on.
        with_scheduler: Also run RQ's scheduler, which is what promotes
            delayed/scheduled jobs into the queue. Leave on unless a
            dedicated scheduler process owns that job.
    """
    # A forked child inherits the supervisor's forwarding handlers until RQ
    # installs its own inside work(); a stop signal in that window must act
    # on this process, not re-forward to the parent's other children.
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, signal.SIG_DFL)
    # Own process group: a terminal Ctrl-C reaches only the supervisor, which
    # forwards it once. Sharing the group, the child would get SIGINT twice
    # (terminal + forward) and RQ would read the second as a cold shutdown.
    if hasattr(os, "setpgrp"):
        os.setpgrp()
    from baselith.core.bootstrap.worker import prepare_worker

    prepare_worker()
    build_worker(queue_names, _connect(redis_url)).work(with_scheduler=with_scheduler)


def start_worker(
    queue_names: list[str] | None = None,
    concurrency: int = 1,
    with_scheduler: bool = True,
    stop_timeout: float = DEFAULT_STOP_TIMEOUT_S,
) -> None:
    """Start ``concurrency`` workers listening on the configured queues.

    With one worker it runs in the calling process. With more, the calling
    process becomes a :class:`WorkerSupervisor` over ``concurrency`` child
    workers: it forwards SIGTERM/SIGINT to them (the orchestrator signals
    PID 1 only), restarts one that dies unexpectedly, and on shutdown waits
    ``stop_timeout`` for their warm shutdown before terminating them. Every
    worker runs the scheduler — RQ guards it with a Redis lock, so only one
    instance polls at a time.

    Before it takes a job the worker sets up what the API sets up at boot; see
    :mod:`baselith.core.bootstrap.worker`.

    Args:
        queue_names: Queues to listen on. Defaults to the configured set.
        concurrency: Number of worker processes (minimum 1).
        with_scheduler: Whether workers also run RQ's scheduler.
        stop_timeout: Seconds the supervisor waits for children to finish
            their job in flight after a stop signal. Keep it below the pod's
            ``terminationGracePeriodSeconds``.

    Raises:
        AuditChainKeyError: The audit trail must be keyed and there is no key.
        ComplianceProfileError: The compliance profile is strict and not met.
    """
    config = get_task_queue_config()
    redis_url = config.get_redis_url()
    names = list(queue_names or config.queues)
    workers = max(1, concurrency)

    logger.info(f"Starting {workers} RQ worker(s) listening on: {names}")
    logger.info(f"Redis URL: {redact_url_credentials(redis_url)}")

    from baselith.core.bootstrap.worker import check_worker_start, prepare_worker
    from baselith.core.task_queue.metrics_endpoint import serve_worker_metrics

    if workers == 1:
        prepare_worker()
        serve_worker_metrics()
        build_worker(names, _connect(redis_url)).work(with_scheduler=with_scheduler)
        return

    # Here as well as in each child: a refused child would only be restarted.
    check_worker_start()
    serve_worker_metrics()

    def _spawn() -> Process:
        return Process(
            target=run_worker, args=(redis_url, names, with_scheduler), daemon=False
        )

    WorkerSupervisor(_spawn, workers, stop_timeout=stop_timeout).run()


if __name__ == "__main__":
    try:
        start_worker()
    except KeyboardInterrupt:
        print("\nExiting worker...")
        sys.exit(0)
