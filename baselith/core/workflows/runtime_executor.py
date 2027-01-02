"""The executor a catalog run gets by default, and the budget it runs under.

Split out of :mod:`baselith.core.workflows.runtime` for the module size cap;
``from baselith.core.workflows.runtime import default_executor_factory`` keeps
working.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

from baselith.core.config.workflows import WorkflowsConfig, get_workflows_config
from baselith.core.observability.logging import get_logger

from .executor import WorkflowExecutor

logger = get_logger(__name__)

__all__ = ["ExecutorFactory", "default_executor_factory", "run_budget"]

ExecutorFactory = Callable[[], WorkflowExecutor]


@contextmanager
def run_budget() -> Iterator[tuple[Any, bool]]:
    """Bind a per-run :class:`~baselith.core.orchestration.limits.LoopBudget`.

    A catalog run started through the API, a trigger, the scheduler or an MCP
    tool happens outside any orchestrated request, so without this its LLM and
    AGENT nodes ran with no dollar, token or wall-clock cap. The budget is
    bound as the ambient one for the run, so every LLM call inside it is
    charged through ``charge_llm_cost`` exactly as in ``Orchestrator.process``.

    The caps are the orchestrator's defaults for cost (``budget_usd``,
    ``ORCHESTRATOR_LOOP_MAX_TOKENS``, ``ORCHESTRATOR_LOOP_MAX_SECONDS``); the
    iteration and tool-call counters are lifted, as for a group chat or a swarm
    batch (``shared_loop_limits``): they would be summed across every AGENT
    node of the graph, each of which keeps its own ``max_iterations`` while the
    graph keeps ``max_steps`` and the run timeout.

    A run that already has an ambient budget (a workflow started from inside an
    orchestrated request or another standalone run) reuses it untouched, so the
    spend is charged once, to the run it belongs to.

    Yields:
        ``(budget, owned)``: the budget in force, and whether this run bound it
        (``False`` when an enclosing run's budget was reused).
    """
    from baselith.core.agent._safety import shared_loop_limits
    from baselith.core.orchestration.budget_context import (
        get_active_budget,
        standalone_budget,
    )

    owned = get_active_budget() is None
    with standalone_budget(shared_loop_limits()) as budget:
        yield budget, owned


def http_credentials(config: WorkflowsConfig) -> dict[str, dict[str, Any]]:
    """Parse ``WORKFLOWS_HTTP_CREDENTIALS``; an entry that is not valid is dropped.

    Each entry is ``{"hosts": [...], "headers": {...}}``. One without hosts is
    not repaired into "any host": it is left out and named in the log, so a node
    that uses it fails instead of sending the secret somewhere unintended.
    """
    if config.http_credentials is None:
        return {}
    try:
        data = json.loads(config.http_credentials.get_secret_value())
    except ValueError:
        logger.error("workflows_http_credentials_invalid: not valid JSON")
        return {}
    if not isinstance(data, dict):
        logger.error(
            "workflows_http_credentials_invalid: expected "
            '{name: {"hosts": [...], "headers": {...}}}'
        )
        return {}
    valid: dict[str, dict[str, Any]] = {}
    for name, entry in data.items():
        hosts = entry.get("hosts") if isinstance(entry, dict) else None
        headers = entry.get("headers") if isinstance(entry, dict) else None
        if (
            isinstance(hosts, list)
            and hosts
            and all(isinstance(h, str) and h.strip() for h in hosts)
            and isinstance(headers, dict)
            and headers
            and all(
                isinstance(k, str) and isinstance(v, str) for k, v in headers.items()
            )
        ):
            valid[str(name)] = {"hosts": hosts, "headers": headers}
        else:
            # `name` is the operator-chosen label of the entry (the key in
            # WORKFLOWS_HTTP_CREDENTIALS), never a header value or a secret; the
            # rule matches on the word "credential" in the event name. The
            # `hosts` and `headers` contents are deliberately not logged.
            # nosemgrep: python.lang.security.audit.logging.logger-credential-leak.python-logger-credential-disclosure
            logger.error(
                "workflows_http_credential_dropped name=%s: it needs a non-empty "
                "'hosts' list and a non-empty 'headers' mapping of strings",
                name,
            )
    return valid


def default_executor_factory(config: WorkflowsConfig | None = None) -> ExecutorFactory:
    """Executor factory for catalog runs.

    Plugin tools are exposed to TOOL nodes only when they declare
    ``category: read_only``. Anything that can change state needs an explicit
    registry from the embedder (``WorkflowRuntime(executor_factory=...)``): a
    definition uploaded through the API must not gain the reach of every
    installed plugin.
    """
    cfg = config or get_workflows_config()

    def _factory() -> WorkflowExecutor:
        return WorkflowExecutor(
            tools=_read_only_plugin_tools(),
            services={"http_credentials": http_credentials(cfg)},
        )

    return _factory


def _read_only_plugin_tools() -> dict[str, Callable[..., Any]]:
    try:
        from baselith.core.di import ServiceRegistry
        from baselith.core.mcp.plugin_tools import bind_plugin_tool
        from baselith.core.plugins import PluginRegistry

        if not ServiceRegistry.has(PluginRegistry):
            return {}
        plugins = ServiceRegistry.get(PluginRegistry).get_all()
    except Exception as exc:
        logger.debug("workflow_plugin_tools_unavailable: %s", exc)
        return {}
    tools: dict[str, Callable[..., Any]] = {}
    for plugin in plugins:
        if not plugin.is_initialized():
            continue
        try:
            definitions = plugin.get_mcp_tools()
        except Exception as exc:
            logger.warning("workflow_plugin_tools_failed: %s", exc)
            continue
        for tool in definitions:
            if (
                tool.get("category") == "read_only"
                and tool.get("handler")
                and tool.get("name")
            ):
                name = tool["name"]
                tools[name] = bind_plugin_tool(plugin, name, tool["handler"])
                # Read by the TOOL node's gate, which only has the callable.
                setattr(tools[name], "required_scope", tool.get("required_scope"))  # noqa: B010
    return tools
