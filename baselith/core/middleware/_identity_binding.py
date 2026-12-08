"""Bind who a request acts as, for the work the request starts.

Split from :mod:`baselith.core.middleware.security` (module size cap). The user id
decides where a ``tenancy: personal`` plugin keeps its data; the principal says
which client a delegation acts through and which scopes it was granted, which the
user id alone does not. Both are bound for the request, as the tenant is.
"""

from __future__ import annotations

from typing import Any

from baselith.core.auth.principal import bind_principal, principal_from_user
from baselith.core.context import set_user_context

__all__ = ["bind_user_identity"]


def bind_user_identity(user: Any) -> None:
    """Bind the user context and the agent principal of an authenticated user."""
    set_user_context(user.user_id)
    bind_principal(principal_from_user(user))
