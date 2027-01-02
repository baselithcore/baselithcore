"""Agent-attributed spans — who ran, under whom, with which tool.

Every other span in the framework says *what* happened (a chat completion, an
HTTP call, a skill activation) but never *which agent* was running when it
happened. That gap is why the trace waterfall can show a slow multi-agent answer
without being able to say which agent owned the slow part, and why a topology
view of "who calls whom" cannot be built from the span stream at all.

This module closes it with two context managers that wrap a unit of agent work
and stamp it with the OpenTelemetry GenAI semantic conventions, so semconv-aware
backends (Langfuse, Phoenix, Datadog LLM Observability, plain OTel collectors)
light up on the same data the in-house dashboard reads:

``gen_ai.operation.name``
    ``invoke_agent`` for :func:`agent_span`, ``execute_tool`` for :func:`tool_span`.
``gen_ai.agent.name`` / ``gen_ai.agent.id``
    Display name and stable id. The id is ``<plugin>:<name>`` when an owning
    plugin is known, so two plugins may ship an agent of the same name.
``gen_ai.tool.name``
    Tool name, on tool spans only.
``baselith.agent.kind``
    Which seam produced it — ``handler``, ``swarm``, ``crew``, ``workflow``,
    ``tool``. Extension namespace, not semconv.
``baselith.agent.parent``
    The enclosing agent's id, read from a context variable rather than from span
    nesting. Span parentage records whichever span happens to enclose this one;
    the context variable records the enclosing *agent*, which is the edge a
    topology view actually needs and which survives unrelated spans in between.
``baselith.plugin``
    The owning plugin, which is also the primary key the trace store's plugin
    attribution reads.
``baselith.step.scope`` / ``baselith.step.category``
    Where in the run a checkpoint step was made (:func:`step_span`). The scope
    hashes the question, so it is an attribute and never part of a span's name.
``baselith.run.error_code``
    Why an agent failed, from the closed set of
    :mod:`baselith.core.orchestration.run_failure`. It is also the span's status
    text: an exception may quote a provider, a prompt or a credential, and its
    message stays in the log. A pause for approval and a stop are not failures.

Nothing here is domain-specific and nothing imports a plugin: it is span
plumbing over :mod:`baselith.core.observability.tracing`. Attribution is best-effort by
construction — a failure to record telemetry must never fail the work being
recorded, so the context managers always yield and always restore the context
variable.
"""

from __future__ import annotations

import contextlib
import contextvars
from collections.abc import Callable, Iterator
from typing import Any, NamedTuple

from baselith.core.observability.logging import current_trace_context, get_logger
from baselith.core.observability.tracing import (
    RUN_ID_KEY,
    Span,
    SpanStatus,
    get_tracer,
)

logger = get_logger(__name__)

__all__ = [
    "AGENT_ID_KEY",
    "AGENT_KIND_KEY",
    "AGENT_NAME_KEY",
    "AGENT_PARENT_KEY",
    "OPERATION_KEY",
    "PLUGIN_KEY",
    "RUN_ERROR_CODE_KEY",
    "RUN_ID_KEY",
    "STEP_CATEGORY_KEY",
    "STEP_SCOPE_KEY",
    "TOOL_NAME_KEY",
    "RunningAgent",
    "agent_id_for",
    "agent_span",
    "current_agent_id",
    "current_agent_name",
    "current_traceparent",
    "link_trace",
    "open_agent_span",
    "classify_failures_with",
    "running_agent",
    "step_span",
    "tool_span",
]

# OTel GenAI semantic conventions.
OPERATION_KEY = "gen_ai.operation.name"
AGENT_NAME_KEY = "gen_ai.agent.name"
AGENT_ID_KEY = "gen_ai.agent.id"
TOOL_NAME_KEY = "gen_ai.tool.name"

# Baselith extension namespace (not semconv; prefixed to stay out of its way).
AGENT_KIND_KEY = "baselith.agent.kind"
AGENT_PARENT_KEY = "baselith.agent.parent"
PLUGIN_KEY = "baselith.plugin"
RUN_ERROR_CODE_KEY = "baselith.run.error_code"
STEP_CATEGORY_KEY = "baselith.step.category"
STEP_SCOPE_KEY = "baselith.step.scope"

_INVOKE_AGENT = "invoke_agent"
_EXECUTE_TOOL = "execute_tool"

# Tracer name doubles as the span's ``service.name`` attribute downstream, so it
# is deliberately generic: these spans are framework plumbing, not a service.
_TRACER = "agent"


class RunningAgent(NamedTuple):
    """An agent whose span is open. ``span`` is ``None`` without telemetry."""

    id: str
    name: str
    span: Span | None

    def fail(self, code: str) -> None:
        """Mark the span failed, for a failure that was returned and not raised.

        Args:
            code: A code of :mod:`baselith.core.orchestration.run_failure`.
        """
        if self.span is not None:
            self.span.set_attribute(RUN_ERROR_CODE_KEY, code)
            self.span.set_status(SpanStatus.ERROR, code)


def _unclassified(_exc: BaseException) -> str | None:
    """The code of any failure until :func:`classify_failures_with` was called."""
    return "run_failed"


_classify: Callable[[BaseException], str | None] = _unclassified


def classify_failures_with(classify: Callable[[BaseException], str | None]) -> None:
    """Set what names the failures recorded on agent and step spans.

    The layer that runs agents knows its errors, and this one must not import it.

    Args:
        classify: The closed code of an exception, or ``None`` when it pauses or
            stops the run and is not a failure.
    """
    global _classify
    _classify = classify


# A context variable rather than a thread local: agent work is async, and a
# contextvar is the only carrier that follows an ``await`` into a task without
# leaking across concurrent sibling tasks.
_CURRENT: contextvars.ContextVar[RunningAgent | None] = contextvars.ContextVar(
    "baselith_current_agent", default=None
)


def agent_id_for(name: str, plugin: str | None = None) -> str:
    """Return the stable id for an agent named *name* owned by *plugin*.

    Two plugins may each ship an agent called ``researcher``; qualifying the id
    with the owner keeps them distinct nodes in a topology view while leaving
    the display name short. Core-owned agents get the ``core:`` prefix so every
    id has the same shape and can be split on the first colon.

    Args:
        name: Agent display name.
        plugin: Owning plugin, or ``None`` for a core-owned agent.

    Returns:
        ``"<plugin>:<name>"``, with ``core`` standing in for an unowned agent.
    """
    return f"{plugin or 'core'}:{name}"


def current_agent_id() -> str | None:
    """Return the executing agent's id, or ``None`` outside any agent."""
    current = _CURRENT.get()
    return current.id if current else None


def current_agent_name() -> str | None:
    """Return the executing agent's display name, or ``None`` outside any."""
    current = _CURRENT.get()
    return current.name if current else None


def _attributes(
    *,
    operation: str,
    name: str,
    agent_id: str,
    kind: str,
    plugin: str | None,
    parent: str | None,
    extra: dict[str, Any] | None,
) -> dict[str, Any]:
    """Assemble the attribute bag for one agent or tool span."""
    attributes: dict[str, Any] = {
        OPERATION_KEY: operation,
        AGENT_NAME_KEY: name,
        AGENT_ID_KEY: agent_id,
        AGENT_KIND_KEY: kind,
    }
    if plugin:
        attributes[PLUGIN_KEY] = plugin
    if parent:
        attributes[AGENT_PARENT_KEY] = parent
    if extra:
        attributes.update(extra)
    return attributes


@contextlib.contextmanager
def agent_span(
    name: str,
    *,
    plugin: str | None = None,
    kind: str = "handler",
    agent_id: str | None = None,
    attributes: dict[str, Any] | None = None,
    label: str | None = None,
) -> Iterator[Span | None]:
    """Record one agent invocation, and make it the current agent while it runs.

    The span is named ``invoke_agent <name>`` to match the GenAI convention of
    prefixing the span name with the operation. An exception propagates
    untouched after the span is marked failed with its closed code.

    Args:
        name: Agent display name (an intent, a sub-agent role, a crew member).
        plugin: Owning plugin, when known.
        kind: Producing seam — ``handler``, ``swarm``, ``crew``, ``workflow``.
        agent_id: Explicit id; derived from *name* and *plugin* when omitted.
        attributes: Extra span attributes to merge in.
        label: Used in the span's name instead of *name*, for an agent whose
            name a model made up: span names must stay few.

    Yields:
        The span, or ``None`` when telemetry could not be started. Callers must
        tolerate ``None``: recording must never be load-bearing.
    """
    with (
        open_agent_span(
            name,
            plugin=plugin,
            kind=kind,
            agent_id=agent_id,
            attributes=attributes,
            label=label,
        ) as agent,
        running_agent(agent),
    ):
        yield agent.span


@contextlib.contextmanager
def open_agent_span(
    name: str,
    *,
    plugin: str | None = None,
    kind: str = "handler",
    agent_id: str | None = None,
    attributes: dict[str, Any] | None = None,
    label: str | None = None,
) -> Iterator[RunningAgent]:
    """Open an agent's span without making it the current agent.

    For a caller whose work outlasts the agent's own: the orchestrator guards and
    saves the answer after the handler returned, and can still fail the run there.
    Arguments as for :func:`agent_span`.
    """
    resolved_id = agent_id or agent_id_for(name, plugin)
    bag = _attributes(
        operation=_INVOKE_AGENT,
        name=name,
        agent_id=resolved_id,
        kind=kind,
        plugin=plugin,
        parent=current_agent_id(),
        extra=attributes,
    )
    with _span(f"{_INVOKE_AGENT} {label or name}", bag, coded=True) as span:
        yield RunningAgent(resolved_id, name, span)


@contextlib.contextmanager
def running_agent(agent: RunningAgent) -> Iterator[None]:
    """Make *agent* the current one for the block."""
    token = _CURRENT.set(agent)
    try:
        yield
    finally:
        _CURRENT.reset(token)


@contextlib.contextmanager
def tool_span(
    tool_name: str,
    *,
    plugin: str | None = None,
    attributes: dict[str, Any] | None = None,
) -> Iterator[Span | None]:
    """Record one tool call, attributed to the agent that made it.

    Unlike :func:`agent_span` this does **not** become the current agent: a tool
    is a leaf, and treating it as an agent would make every tool a node in the
    topology and every subsequent call appear to descend from it.

    Args:
        tool_name: Tool being called.
        plugin: Owning plugin, when known.
        attributes: Extra span attributes to merge in.

    Yields:
        The span, or ``None`` when telemetry could not be started.
    """
    agent_id = current_agent_id() or "core:unattributed"
    bag = _attributes(
        operation=_EXECUTE_TOOL,
        name=current_agent_name() or "unattributed",
        agent_id=agent_id,
        kind="tool",
        plugin=plugin,
        parent=agent_id,
        extra={TOOL_NAME_KEY: tool_name, **(attributes or {})},
    )
    with _span(f"{_EXECUTE_TOOL} {tool_name}", bag) as span:
        yield span


@contextlib.contextmanager
def step_span(
    name: str, *, scope: str, category: str, is_tool: bool, cursor: int, run_id: str
) -> Iterator[Span | None]:
    """Record one executed checkpoint step: a tool call, or a step of the run.

    What is not a tool (a model turn, a thought, a crew task) is a ``step``: shown
    as a tool it would be counted as one.

    Args:
        name: The step's name, without its scope.
        scope: The path of the unit of work it belongs to, empty outside one.
        category: The category the step was recorded under.
        is_tool: Whether it is a tool call.
        cursor: Its position in this pass of the run.
        run_id: The run, also for a checkpoint used outside the orchestrator.

    Yields:
        The span, or ``None`` when telemetry could not be started.
    """
    details: dict[str, Any] = {
        RUN_ID_KEY: run_id,
        "baselith.step.cursor": cursor,
        STEP_CATEGORY_KEY: category,
    }
    if scope:
        details[STEP_SCOPE_KEY] = scope
    if is_tool:
        with tool_span(name, attributes=details) as span:
            yield span
        return
    details[AGENT_KIND_KEY] = "step"
    agent = _CURRENT.get()
    if agent is not None:
        details |= {AGENT_ID_KEY: agent.id, AGENT_NAME_KEY: agent.name}
    with _span(f"step {name}", details, coded=True) as span:
        yield span


def current_traceparent() -> str | None:
    """The W3C ``traceparent`` of the active span, or ``None`` outside one."""
    active = current_trace_context()
    if active is None:
        return None
    trace_id, span_id, sampled = active
    return f"00-{trace_id}-{span_id}-{'01' if sampled else '00'}"


def link_trace(previous: str | None) -> None:
    """Link the active span to the trace *previous* names, unless it is its own.

    Args:
        previous: A ``traceparent``; one that cannot be read links nothing.
    """
    if not previous:
        return
    try:
        from opentelemetry import trace
        from opentelemetry.trace.propagation.tracecontext import (
            TraceContextTextMapPropagator,
        )

        carried = TraceContextTextMapPropagator().extract({"traceparent": previous})
        target = trace.get_current_span(carried).get_span_context()
        active = trace.get_current_span()
        if target.is_valid and target.trace_id != active.get_span_context().trace_id:
            active.add_link(target)
    except Exception:  # telemetry must not stop the run from resuming
        logger.debug("trace_link_not_recorded", exc_info=True)


def _record_failure(span: Span, exc: Exception, code: str) -> None:
    """Put the closed *code* of *exc* on *span*, and never its message."""
    span.set_attributes({"error.type": type(exc).__name__, RUN_ERROR_CODE_KEY: code})
    span.set_status(SpanStatus.ERROR, code)


@contextlib.contextmanager
def _span(
    span_name: str, attributes: dict[str, Any], *, coded: bool = False
) -> Iterator[Span | None]:
    """Open a tracer span, degrading to a no-op yield when tracing is unusable.

    Two failure modes are swallowed here, and only here: the tracer refusing to
    start (telemetry disabled mid-process, a misconfigured exporter) and the
    span failing to close. Either would otherwise turn an observability concern
    into a request failure.

    Errors raised by the *body* are not swallowed. They propagate, and the
    tracer's own ``start_span`` marks the span failed and records the exception
    event on the way past. It is not shown two kinds of them: an interruption of
    the run, which is not an error, and with *coded* (an agent or a step) any
    other, which is recorded here by its code.
    """
    try:
        manager = get_tracer(_TRACER).start_span(span_name, attributes=attributes)
        span = manager.__enter__()
    except Exception:
        yield None
        return

    failure: BaseException | None = None
    try:
        yield span
    except Exception as exc:
        code = _classify(exc)
        if code is not None:
            if coded:
                _record_failure(span, exc, code)
            else:
                failure = exc
        raise
    finally:
        # Closing is best-effort: an exporter that throws on flush must not
        # replace the body's exception (or invent one where there was none).
        with contextlib.suppress(Exception):
            manager.__exit__(
                type(failure) if failure else None,
                failure,
                failure.__traceback__ if failure else None,
            )
