"""The identity a durable run started under, kept with its checkpoint.

A run started by a delegated agent holds the scopes the agent was granted and
nothing more. A resume re-enters the loop with the tenant and nothing else, so
without this the same run would finish with its owner's whole authority: the
cap would last until the first restart.

:func:`record_run_principal` writes the bound
:class:`~baselith.core.auth.AgentPrincipal` into the checkpoint's inputs when
the run starts; :class:`RunPrincipalScope` binds it again for the duration of a
resumed attempt and releases exactly what it bound. Only evidence is stored
(identifiers and granted scope names), never a token.

The stored identity is the *run's*: whoever resumes it (the recovery sweep, an
approver, an operator) is not the actor, so a stored principal replaces what the
resuming caller had bound, for this attempt only. A record that cannot be read,
or that names another tenant than the checkpoint's, is a delegation that holds
nothing: a stored cap that has gone bad must not turn into full authority.

The same record answers *whose run is it*: :func:`run_started_by` is the rule
behind the routes that let an end user stop or re-attach to a run.
"""

from __future__ import annotations

import contextvars
import dataclasses
from typing import Any

from baselith.core.auth.principal import (
    AgentPrincipal,
    bind_principal,
    current_principal,
    reset_principal,
)
from baselith.core.observability.logging import get_logger

logger = get_logger(__name__)

#: Key under which the principal rides in ``Checkpoint.inputs``. The leading
#: underscore keeps it out of the generic capture and restore of request inputs.
PRINCIPAL_KEY = "_principal"

#: The tenant of an identity or a run that names none.
_DEFAULT_TENANT = "default"


def record_run_principal(inputs: dict[str, Any]) -> None:
    """Write the principal bound right now into a new run's ``inputs``.

    Nothing is written when no principal is bound, so a run nobody
    authenticated for carries no record and resumes as it always did.
    """
    principal = current_principal()
    if principal is not None:
        inputs[PRINCIPAL_KEY] = principal.to_dict()


def stored_principal(
    inputs: dict[str, Any] | None, tenant_id: str | None = None
) -> AgentPrincipal | None:
    """The principal a checkpoint recorded, or ``None`` when it recorded none.

    Only the absence of the record means "no cap". A record that is present and
    unreadable, or that names a tenant other than ``tenant_id``, is a principal
    that holds nothing (see :meth:`AgentPrincipal.from_dict`).
    """
    if not inputs or PRINCIPAL_KEY not in inputs:
        return None
    principal = AgentPrincipal.from_dict(inputs[PRINCIPAL_KEY])
    if tenant_id and principal.tenant_id and principal.tenant_id != tenant_id:
        logger.warning(
            "run_principal_tenant_mismatch stored=%s checkpoint=%s: bound as holding nothing",
            principal.tenant_id,
            tenant_id,
        )
        return AgentPrincipal(tenant_id=tenant_id, scopes=frozenset())
    return principal


def resumed_principal(
    inputs: dict[str, Any] | None, tenant_id: str | None = None
) -> AgentPrincipal | None:
    """The principal a resumed attempt runs under, or ``None`` to leave things as they are.

    The run's own, as :func:`stored_principal` reads it, except that a resume is
    never a way to widen it: when the caller that resumes is itself a delegation
    (an agent re-sending a request whose run id it shares with its owner's), the
    attempt runs under the scopes **both** hold, a ``None`` (not narrowed) side
    counting as all of them. A caller that is not a delegation (the sweep, an
    approver, an operator) narrows nothing.
    """
    stored = stored_principal(inputs, tenant_id)
    caller = current_principal()
    if stored is None or caller is None or not caller.delegated:
        return stored
    if stored.scopes is None:
        return dataclasses.replace(stored, scopes=caller.scopes)
    return dataclasses.replace(
        stored, scopes=stored.scopes & (caller.scopes or frozenset())
    )


def run_started_by(checkpoint: Any, caller: AgentPrincipal | None) -> bool:
    """Whether ``caller`` is the identity that started ``checkpoint``'s run.

    Reads only the principal the server recorded when the run started, never
    ``inputs.user_id``, which the caller's own context supplies. The rule is
    :func:`started_by`.

    Args:
        checkpoint: The run's stored checkpoint.
        caller: The principal of the authenticated request.
    """
    record = (checkpoint.inputs or {}).get(PRINCIPAL_KEY)
    return started_by(record, checkpoint.tenant_id, caller)


def started_by(
    record: object, tenant_id: str | None, caller: AgentPrincipal | None
) -> bool:
    """Whether ``caller`` is the identity ``record`` names as who started the work.

    Both the user and the tenant must match. A delegation (an agent acting for the
    user) owns only what was started through its own client, while the user it
    acts for owns that too. Anything that cannot be proven (an anonymous caller,
    work that recorded nobody, an unreadable record) is not ownership.

    Args:
        record: The principal stored with a run or a queued job, or ``None``.
        tenant_id: The tenant the run or the job itself is stored under.
        caller: The principal of the authenticated request.
    """
    if caller is None or caller.user_id is None or record is None:
        return False
    starter = AgentPrincipal.from_dict(record)
    if starter.user_id != caller.user_id:
        return False
    tenant = caller.tenant_id or _DEFAULT_TENANT
    if (starter.tenant_id or _DEFAULT_TENANT) != tenant:
        return False
    if tenant_id and tenant_id != tenant:
        return False
    if caller.delegated:
        return caller.client_id is not None and starter.client_id == caller.client_id
    return True


class RunPrincipalScope:
    """Binds a resumed run's principal and releases exactly that, once.

    One per attempt, held in a local by the code that owns the attempt, so a
    nested attempt (a ``process`` called from inside a handler) can neither release
    the outer one's binding nor be made to reset a value a caller planted.
    """

    __slots__ = ("_token",)

    def __init__(self) -> None:
        self._token: contextvars.Token[AgentPrincipal | None] | None = None

    def rebind(self, inputs: dict[str, Any] | None, tenant_id: str | None) -> None:
        """Bind the principal ``inputs`` recorded, when it recorded one."""
        principal = resumed_principal(inputs, tenant_id)
        if principal is not None and self._token is None:
            self._token = bind_principal(principal)

    def release(self) -> None:
        """Restore what was bound before :meth:`rebind`; a no-op when nothing was."""
        token, self._token = self._token, None
        if token is not None:
            reset_principal(token)


__all__ = [
    "PRINCIPAL_KEY",
    "RunPrincipalScope",
    "record_run_principal",
    "resumed_principal",
    "run_started_by",
    "started_by",
    "stored_principal",
]
