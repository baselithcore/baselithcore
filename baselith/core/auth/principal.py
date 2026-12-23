"""Who acts, through which client, and for which user.

An agent that acts for a user by RFC 8693 delegation is the user (``sub``) plus
an ``act`` naming the client, with scopes the exchange narrowed down. The request
that carries the token knows all of it; the places where work happens *without*
the request (a queued job, a resumed run, a tool call made deep in an agent loop,
a call from a peer agent) used to know the tenant and, by an ambient variable, the
user, and nothing about the client or about what it was granted.

:class:`AgentPrincipal` is the narrow, serialisable projection of that identity
that travels to those places. It is **evidence and a cap**, not a credential:
it carries identifiers and the granted scope names, never a token, and it is built
only from sources that authenticated something (a verified token, a verified A2A
peer, a job whose enqueuer was itself running under one), never from a header a
client chose.

It sits in ``auth`` and not in :mod:`baselith.core.context` for the same reason
``AuthUser`` does: the promise it makes is the one the auth package makes.
"""

from __future__ import annotations

import contextvars
import dataclasses
from collections.abc import AsyncIterator, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

if TYPE_CHECKING:
    from baselith.core.auth.types import AuthUser

__all__ = [
    "AgentPrincipal",
    "acting_as",
    "bind_principal",
    "bound_stream",
    "current_principal",
    "principal_from_user",
    "reset_principal",
]

#: Longest identifier or scope kept when a principal is read back from storage.
MAX_FIELD_CHARS: Final = 256
#: Most scopes kept when a principal is read back from storage.
MAX_SCOPES: Final = 256


@dataclass(frozen=True, slots=True)
class AgentPrincipal:
    """The identity a piece of work runs under.

    Attributes:
        user_id: Who the work is for (the token's ``sub``), or ``None``.
        tenant_id: The tenant that owns the data, or ``None``.
        agent_id: The in-process name of the agent doing the work, when the code
            that builds the principal knows it. Never taken from a token.
        client_id: The authenticated client the agent acts through: the ``act``
            of a delegation, or a verified A2A peer. ``None`` for a user acting
            as themselves.
        scopes: The concrete scopes a delegation was granted. ``None`` means the
            identity is not a delegation and is not narrowed; an empty set means
            a delegation that holds nothing.
        credential_id: Identifier of the credential (a token's ``jti``), so an
            audit row can be tied to it. Never the credential itself.
        person: Whether the credential was one human being's, used in person
            (:attr:`~baselith.core.auth.types.AuthUser.is_person`). ``False``
            when unknown, as in a record written before the field existed.
    """

    user_id: str | None = None
    tenant_id: str | None = None
    agent_id: str | None = None
    client_id: str | None = None
    scopes: frozenset[str] | None = None
    credential_id: str | None = None
    person: bool = False

    @property
    def delegated(self) -> bool:
        """Whether this identity acts under an agent delegation's granted scopes."""
        return self.scopes is not None

    def with_agent(self, agent_id: str | None) -> AgentPrincipal:
        """A copy that names the in-process agent doing the work."""
        return dataclasses.replace(self, agent_id=_text(agent_id))

    def to_dict(self) -> dict[str, Any]:
        """A JSON-safe record, stable (sorted scopes) so a stored copy is comparable."""
        return {
            "user_id": self.user_id,
            "tenant_id": self.tenant_id,
            "agent_id": self.agent_id,
            "client_id": self.client_id,
            "scopes": None if self.scopes is None else sorted(self.scopes),
            "credential_id": self.credential_id,
            "person": self.person,
        }

    @classmethod
    def from_dict(cls, data: object) -> AgentPrincipal:
        """Read a stored record back; what cannot be read **holds nothing**.

        Only a record that says it is not a delegation (no ``scopes``, or ``None``)
        is read as one that is not narrowed. A record that is not a mapping, or
        whose scopes are not a list, is a delegation that was granted nothing: a
        stored cap that has gone unreadable must not turn into full authority. An
        identifier of the wrong type is dropped, never guessed.
        """
        if not isinstance(data, Mapping):
            return cls(scopes=frozenset())
        raw = data.get("scopes")
        scopes: frozenset[str] | None = None
        if isinstance(raw, list | tuple | set | frozenset):
            kept = (s for s in (_text(item) for item in raw) if s is not None)
            scopes = frozenset(sorted(kept)[:MAX_SCOPES])
        elif raw is not None:
            scopes = frozenset()
        return cls(
            user_id=_text(data.get("user_id")),
            tenant_id=_text(data.get("tenant_id")),
            agent_id=_text(data.get("agent_id")),
            client_id=_text(data.get("client_id")),
            scopes=scopes,
            credential_id=_text(data.get("credential_id")),
            person=data.get("person") is True,
        )


def _text(value: object) -> str | None:
    """``value`` as a bounded non-empty string, or ``None``."""
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    return cleaned[:MAX_FIELD_CHARS] if cleaned else None


def principal_from_user(
    user: AuthUser, *, agent_id: str | None = None
) -> AgentPrincipal:
    """The principal of an authenticated identity.

    A delegation (an ``act`` that names a client) carries its client and the
    scopes it was granted. An admin impersonation also has an ``act``, without a
    client, and is not a delegation: the administrator sees what the target sees.

    Args:
        user: The identity a verified credential produced.
        agent_id: The in-process agent doing the work, when the caller knows it.

    Returns:
        The principal. The anonymous caller names nobody.
    """
    authenticated = bool(getattr(user, "is_authenticated", False))
    delegated = getattr(user, "is_agent_delegated", False) is True
    client_id: str | None = None
    scopes: frozenset[str] | None = None
    if delegated:
        act = user.metadata.get("act")
        client_id = _text(act.get("client_id")) if isinstance(act, dict) else None
        scopes = frozenset(user.effective_scopes())
    return AgentPrincipal(
        user_id=_text(user.user_id) if authenticated else None,
        tenant_id=_text(getattr(user, "tenant_id", None)),
        agent_id=_text(agent_id),
        client_id=client_id,
        scopes=scopes,
        credential_id=_text(getattr(user, "token_id", None)),
        person=getattr(user, "is_person", False) is True,
    )


_PRINCIPAL: contextvars.ContextVar[AgentPrincipal | None] = contextvars.ContextVar(
    "agent_principal", default=None
)


def current_principal() -> AgentPrincipal | None:
    """The principal the current task runs under, or ``None`` when none is bound."""
    return _PRINCIPAL.get()


def bind_principal(
    principal: AgentPrincipal,
) -> contextvars.Token[AgentPrincipal | None]:
    """Bind ``principal`` to the current context; undo with :func:`reset_principal`."""
    return _PRINCIPAL.set(principal)


def reset_principal(token: contextvars.Token[AgentPrincipal | None]) -> None:
    """Restore what was bound before the matching :func:`bind_principal`."""
    _PRINCIPAL.reset(token)


@contextmanager
def acting_as(principal: AgentPrincipal | None) -> Iterator[None]:
    """Run the body under ``principal``; a no-op when there is none.

    Binds and releases inside one call, so it is safe around an ``await`` in the
    same task. It is *not* safe around a ``yield`` of a generator: use
    :func:`bound_stream` there.
    """
    if principal is None:
        yield
        return
    token = bind_principal(principal)
    try:
        yield
    finally:
        reset_principal(token)


def bound_stream[T](
    principal: AgentPrincipal | None, stream: AsyncIterator[T]
) -> AsyncIterator[T]:
    """``stream`` with each step awaited under ``principal``.

    A stream is consumed after the code that opened it returned, often by another
    task, and a variable bound across a ``yield`` is reset from the wrong context
    when the consumer closes the generator. The principal is therefore bound
    around each ``__anext__`` and released before the item is handed on, so it
    never outlives a step and never leaks to the consumer. With no principal the
    very same stream is returned: a wrapper that only iterated it would leave its
    ``finally`` blocks to the garbage collector, after the checkpoint attempt has
    ended and the tenant is unbound.
    """
    if principal is None:
        return stream
    return _bound_stream(principal, stream)


async def _bound_stream[T](
    principal: AgentPrincipal, stream: AsyncIterator[T]
) -> AsyncIterator[T]:
    """The wrapper :func:`bound_stream` returns when there is a principal."""
    iterator = stream.__aiter__()
    try:
        while True:
            with acting_as(principal):
                try:
                    item = await iterator.__anext__()
                except StopAsyncIteration:
                    return
            yield item
    finally:
        aclose = getattr(iterator, "aclose", None)
        if aclose is not None:
            await aclose()
