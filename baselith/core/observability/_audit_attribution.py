"""Who and whose an audit event is, when its call site did not say.

Split from :mod:`baselith.core.observability.audit` (module size cap).
"""

from __future__ import annotations

__all__ = ["attributed"]


def attributed(
    user_id: str | None, tenant_id: str | None
) -> tuple[str | None, str | None]:
    """Fill an unstated actor and tenant from the request's bound identity.

    Most call sites sit several layers below the route and never see the
    principal, so their records answered neither "who" nor "whose". The context
    is read raw, with no ``"default"`` fallback: an event raised outside any
    request stays unattributed rather than misattributed.
    """
    from baselith.core.context import (
        get_current_user_id,
        get_tenant_or_default,
        tenant_is_bound,
    )

    if user_id is None:
        user_id = get_current_user_id()
    if user_id is None:
        # Work that runs without the request that started it (a queued job, a
        # resumed run) carries the principal it was started under, not the user
        # context: the user context decides where a ``personale`` plugin keeps
        # its data, and a job must not start landing it elsewhere. The audit
        # trail can still say who the work was for.
        from baselith.core.auth.principal import current_principal

        principal = current_principal()
        if principal is not None:
            user_id = principal.user_id
    if tenant_id is None and tenant_is_bound():
        tenant_id = get_tenant_or_default()
    return user_id, tenant_id
