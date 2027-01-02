"""Who and where a tool call belongs to, for the tool-hook events.

A hook that correlates calls (the result of one with the arguments of the
next) needs the same agent, run and tenant on both phases of every call. Each
call site used to work these out on its own, and got different answers; this
module is the one place they are derived.

A host that drives its own tool loop (a chat assistant built on the core
``Agent``) has no checkpoint and passing a ``run_id`` would turn on the
idempotency ledger, so it can name its calls for the hooks with
:func:`hook_run_scope` instead. The ambient values are read only when an event
is built (:func:`resolve_hook_identity`) and, for the run id, when the audit
record of a call is: they never reach a ledger key, a checkpoint or an approval
request, which decide whether a call may run.

A run nobody named (no checkpoint, no explicit run id, no host scope) is named
by its entry point: :func:`run_identity_scope` binds a generated run id, and
the agent's ``name`` as agent id when nothing else names it, around the whole
run, so every call of that run, both phases, carries the same ids. A streamed
run binds it per step with :func:`identified_stream` instead, because a
``ContextVar`` set inside an async generator leaks into the consumer between
items and cannot be reset safely when the stream is closed elsewhere.
"""

from __future__ import annotations

import unicodedata
import uuid
from collections.abc import AsyncGenerator, Iterator
from contextlib import aclosing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Final, TypeVar

__all__ = [
    "MAX_HOOK_SCOPE_CHARS",
    "HookScope",
    "agent_id_of",
    "ambient_tenant",
    "current_hook_scope",
    "declared_agent_name",
    "generated_run_scope",
    "hook_run_scope",
    "identified_stream",
    "resolve_hook_identity",
    "run_id_of",
    "principal_identity",
    "requester",
    "run_identity_scope",
]

_T = TypeVar("_T")

#: Longest ``run_id`` / ``agent_id`` an ambient scope keeps (characters).
MAX_HOOK_SCOPE_CHARS: Final = 256


@dataclass(frozen=True)
class HookScope:
    """The ambient identity bound by :func:`hook_run_scope`.

    Attributes:
        run_id: The run the host's calls belong to, for hook events only.
        agent_id: The agent making them, for hook events only.
    """

    run_id: str | None = None
    agent_id: str | None = None


_EMPTY_SCOPE: Final = HookScope()
_SCOPE: ContextVar[HookScope] = ContextVar("baselith_hook_scope", default=_EMPTY_SCOPE)


def _nonempty(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _clean(value: str | None, name: str) -> str | None:
    """``value`` stripped of control and format characters, bounded, or None."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError(f"hook_run_scope {name} must be a string or None")
    text = "".join(ch for ch in value if unicodedata.category(ch) not in ("Cc", "Cf"))
    text = text.strip()[:MAX_HOOK_SCOPE_CHARS]
    return text or None


@contextmanager
def hook_run_scope(
    run_id: str | None = None, agent_id: str | None = None
) -> Iterator[HookScope]:
    """Name the run and agent of every tool call made inside the block.

    For hosts that own their tool loop and cannot label their calls
    otherwise. Backed by a ``ContextVar``: the scope survives awaits, reaches
    tasks created inside the block, and is restored on exit even when the body
    raises. Nested scopes merge: an inner non-``None`` value wins, ``None``
    inherits the outer one. An explicit id on the gate context or the agent
    always wins over the scope.

    The values reach the tool-hook events, and the run id the audit record of a
    call that names no run of its own. Never an idempotency ledger, a checkpoint
    or an approval request.

    Args:
        run_id: The run the calls belong to. Control and format characters
            are dropped and the value is cut to :data:`MAX_HOOK_SCOPE_CHARS`;
            one that ends up empty counts as ``None``.
        agent_id: The calling agent, cleaned the same way.

    Yields:
        The effective scope inside the block.

    Raises:
        TypeError: A value is neither a string nor ``None``.
    """
    outer = _SCOPE.get()
    clean_run = _clean(run_id, "run_id")
    clean_agent = _clean(agent_id, "agent_id")
    scope = HookScope(
        run_id=clean_run if clean_run is not None else outer.run_id,
        agent_id=clean_agent if clean_agent is not None else outer.agent_id,
    )
    token = _SCOPE.set(scope)
    try:
        yield scope
    finally:
        _SCOPE.reset(token)


def current_hook_scope() -> HookScope:
    """The ambient scope bound by :func:`hook_run_scope` (empty outside one)."""
    return _SCOPE.get()


def resolve_hook_identity(
    agent_id: str | None, run_id: str | None
) -> tuple[str | None, str | None]:
    """The ``(agent_id, run_id)`` a tool-hook event carries.

    The one resolver every event site uses: the explicit value (a gate
    context key or an agent attribute) first, then the ambient
    :func:`hook_run_scope`, then ``None``. An empty string counts as absent.

    Args:
        agent_id: The explicit agent id the site derived, or None.
        run_id: The explicit run id the site derived, or None.

    Returns:
        The resolved pair.
    """
    scope = _SCOPE.get()
    return (
        _nonempty(agent_id) or scope.agent_id,
        _nonempty(run_id) or scope.run_id,
    )


def ambient_tenant() -> str | None:
    """The bound tenant, or None outside a request or under strict isolation."""
    try:
        from baselith.core.context import get_current_tenant_id

        return get_current_tenant_id()
    except Exception:  # silent-ok: an unbound tenant is a normal CLI/eval case
        return None


def declared_agent_name(validator: Any) -> str | None:
    """The ``AgentContract.name`` behind a contract validator, if any."""
    return _nonempty(getattr(validator, "agent_name", None))


def principal_identity() -> tuple[str | None, str | None]:
    """``(user_id, client_id)`` the current task acts under, for a hook event.

    The user is who the work is for and the client is the one an agent delegation
    acts through; both are ``None`` where no principal is bound (a CLI, an
    evaluation harness), exactly as before the principal existed.
    """
    from baselith.core.auth.principal import current_principal

    principal = current_principal()
    if principal is None:
        return None, None
    return principal.user_id, principal.client_id


#: Longest identifier carried in an approval request's ``requested_by``.
MAX_REQUESTER_FIELD_CHARS = 256


def requester(agent_id: str | None = None) -> dict[str, str]:
    """Who is asking, for the human who is asked to approve.

    Args:
        agent_id: The in-process agent when the caller knows it; otherwise the
            ambient hook scope's, then the principal's.

    Returns:
        The user, the client and the agent that are known, by name; empty when
        nobody is bound.
    """
    from baselith.core.auth.principal import current_principal

    principal = current_principal()
    scope_agent = _nonempty(agent_id) or current_hook_scope().agent_id
    who: dict[str, str] = {}
    if principal is not None and principal.user_id:
        who["user_id"] = principal.user_id
    if principal is not None and principal.client_id:
        who["client_id"] = principal.client_id
    agent = scope_agent or (principal.agent_id if principal is not None else None)
    if agent:
        # Declared by the code that named the agent, and bounded like the
        # authenticated fields beside it.
        who["agent_id"] = agent[:MAX_REQUESTER_FIELD_CHARS]
    return who


def agent_id_of(agent: Any) -> str | None:
    """A stable identifier of ``agent``, or None when it has none.

    An explicit ``agent_id`` attribute (set by a host, the way ``_tool_hooks``
    is) wins; otherwise the name the agent's contract declares. Never an
    object id or a class repr: those name an instance, not an agent.

    Args:
        agent: A ReAct agent, a typed agent or anything with the same
            optional attributes.

    Returns:
        The identifier, or None.
    """
    explicit = _nonempty(getattr(agent, "agent_id", None))
    if explicit is not None:
        return explicit
    return declared_agent_name(getattr(agent, "_contract_validator", None))


def run_id_of(checkpoint: Any) -> str | None:
    """The run-level id of a checkpoint (a scope's ``run_id`` is its root's).

    Never the per-scope ledger id: approvals, resume and hook correlation all
    address the run.
    """
    return _nonempty(getattr(checkpoint, "run_id", None))


def generated_run_scope(agent: Any, *, run_id: str | None) -> HookScope | None:
    """The scope a run's entry point binds when nothing names the run.

    Args:
        agent: The agent starting the run (its ``agent_id``, contract name
            and ``name`` attributes are read).
        run_id: The run id the run already has from an explicit source (a
            caller's ``run_id``, the checkpoint's), or None.

    Returns:
        ``HookScope(run_id=<fresh uuid4 hex>, agent_id=<name or None>)`` when
        neither ``run_id`` nor an ambient :func:`hook_run_scope` gives a run
        id; None otherwise. The agent id is the agent's non-empty string
        ``name`` only when :func:`agent_id_of` and the ambient scope give
        none: an id a host bound is never overridden.
    """
    outer = _SCOPE.get()
    if _nonempty(run_id) is not None or outer.run_id is not None:
        return None
    agent_id = None
    if outer.agent_id is None and agent_id_of(agent) is None:
        agent_id = _clean(_nonempty(getattr(agent, "name", None)), "agent_id")
    return HookScope(run_id=uuid.uuid4().hex, agent_id=agent_id)


@contextmanager
def _bound(scope: HookScope | None) -> Iterator[None]:
    if scope is None:
        yield
        return
    with hook_run_scope(run_id=scope.run_id, agent_id=scope.agent_id):
        yield


@contextmanager
def run_identity_scope(agent: Any, *, run_id: str | None) -> Iterator[None]:
    """Bind :func:`generated_run_scope` around a run (a coroutine's body).

    Nothing is bound when the run already has an id. The generated id names
    the run in hook events and audit records; it never reaches a ledger key,
    a checkpoint or an approval request (they read their ids explicitly,
    never from the ambient scope). Use :func:`identified_stream` for a run that
    yields.

    Args:
        agent: The agent starting the run.
        run_id: The run's id from an explicit source, or None.

    Yields:
        Nothing; the scope is restored on exit, even when the run raises.
    """
    with _bound(generated_run_scope(agent, run_id=run_id)):
        yield


async def identified_stream(
    agent: Any, stream: AsyncGenerator[_T, None], *, run_id: str | None
) -> AsyncGenerator[_T, None]:
    """Yield ``stream``'s items, each step run under one generated scope.

    The scope is decided once, when the first item is asked for (so a host
    scope bound around the iteration wins), and bound only while the next
    item is being produced: it is never left set in the consumer's context
    between items, and closing the stream early (``break``, ``aclose``,
    garbage collection) has no token to reset. ``stream`` is closed with it.

    Args:
        agent: The agent starting the run.
        stream: The run's event stream (an async generator).
        run_id: The run's id from an explicit source, or None.

    Yields:
        The items of ``stream``, unchanged.
    """
    scope = generated_run_scope(agent, run_id=run_id)
    async with aclosing(stream):
        while True:
            with _bound(scope):
                try:
                    item = await anext(stream)
                except StopAsyncIteration:
                    return
            yield item
