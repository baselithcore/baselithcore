"""User memories for data-subject requests: access, erasure, restriction, retention.

The user has their own routes; this is the administrator's path, for a person
who writes instead of signing in. A restriction is a switch of its own: the user's
pause stays theirs, and neither lifts the other.
"""

from __future__ import annotations

from typing import Any

from baselith.core.services.user_memory.service import (
    UserMemoryService,
    get_user_memory_service,
)

__all__ = ["UserMemoryDataProvider"]


class UserMemoryDataProvider:
    """DSR provider over the stored facts, in the bound tenant.

    Satisfies :class:`~baselith.core.privacy.provider.DataProvider`,
    ``RestrictionProvider`` (the facts stay and nothing reads or adds to them)
    and ``RetentionProvider``.

    Args:
        service: The service to act through; the shared one when omitted.
    """

    name = "user_memories"

    def __init__(self, service: UserMemoryService | None = None) -> None:
        self._service = service

    @property
    def service(self) -> UserMemoryService:
        """The service, resolved on first use so registering opens nothing."""
        return self._service or get_user_memory_service()

    async def export(self, subject_id: str) -> dict[str, Any]:
        """Every stored fact, expired ones that the sweep has not reached included."""
        status = await self.service.status(subject_id)
        memories = await self.service.store.list_for(subject_id, since=0.0)
        return {
            "paused": status.paused,
            "restricted": status.restricted,
            "memories": [
                {
                    "id": memory.id,
                    "topic": memory.topic,
                    "content": memory.content,
                    "created_at": memory.created_at,
                    "updated_at": memory.updated_at,
                    "expires_at": self.service.expires_at(memory),
                    "conversation_id": memory.conversation_id,
                }
                for memory in memories
            ],
        }

    async def erase(self, subject_id: str) -> int:
        """Delete every fact and lift a restriction. The user's pause stays.

        Dropping the pause would start learning again about somebody who had
        said no, at the moment they ask to be forgotten.
        """
        # The sweep that clears the moment of an erasure runs with the feature.
        return await self.service.store.erase(
            subject_id, cutoff=self.service.config.enabled
        )

    async def restrict(self, subject_id: str, restricted: bool) -> int:
        """Stop (or resume) using the facts; returns how many are concerned."""
        await self.service.store.set_restricted(subject_id, restricted)
        return len(await self.service.store.list_for(subject_id, since=0.0))

    async def purge_expired(self, older_than_seconds: int) -> int:
        """Apply the deployment's personal-data horizon to the facts as well."""
        return await self.service.purge_expired(older_than_seconds)
