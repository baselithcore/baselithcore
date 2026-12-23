"""Facts users state about themselves, remembered across conversations.

Off until two switches are on: ``USER_MEMORY_ENABLED`` for the deployment, then
the tenant's own, set by an administrator. After that, each message a signed-in
person sends is read once, after its answer, for lasting facts about its author
(:mod:`.extraction`); private topics are refused by the prompt and again by code
(:mod:`.sensitive`). The user can list and delete what is stored, or pause the
whole thing for themselves, and every fact is deleted
``USER_MEMORY_RETENTION_DAYS`` after it was last stated.

Import from the submodules: the request path loads two of them, and only while
the feature is on.
"""

__all__: list[str] = []
