"""Whose memories a request may read and write: a person, or nobody.

A memory is a fact about one human being, so the identity has to stand for one:

* an anonymous caller has none;
* an API key or a machine token belongs to an application. Everybody behind it
  shares its identity, and one customer's facts would be told to the next;
* an agent acting by delegation, or an administrator impersonating the user,
  writes messages the user did not.

For all of them the feature does not exist: nothing is learned, recalled or listed.
"""

from __future__ import annotations

from baselith.core.auth.principal import current_principal

__all__ = ["current_owner"]


def current_owner() -> str | None:
    """The person the current request or job runs for, or ``None``.

    Read from the principal, which only a verified credential produces, and never
    from the ambient user id, which does not say what kind of identity it names.
    With no principal bound there is nobody.
    """
    principal = current_principal()
    if principal is None or principal.delegated or not principal.person:
        return None
    return principal.user_id
