"""Learning, recalling, listing and deleting what users said about themselves.

:class:`UserMemoryService` is the only door to the store: the chat service calls
:meth:`~UserMemoryService.learn` after an answer, the orchestrator calls
:meth:`~UserMemoryService.recall` before one, and the routes call the rest.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Sequence
from typing import Any

from baselith.core.config.memory import UserMemoryConfig, get_user_memory_config
from baselith.core.observability import telemetry
from baselith.core.observability.logging import get_logger
from baselith.core.privacy.holds import active_holds
from baselith.core.services.user_memory.store import (
    UserMemoryStore,
    build_store,
    new_memory,
)
from baselith.core.services.user_memory.types import (
    MAX_MESSAGE_AGE_SECONDS,
    MemoryStatus,
    UserMemory,
)

logger = get_logger(__name__)

__all__ = [
    "MemoryHeldError",
    "UserMemoryService",
    "get_user_memory_service",
    "reset_user_memory_service",
]

_DAY = 86_400.0


class MemoryHeldError(Exception):
    """The user's data may not be destroyed now (a destruction hold is open)."""


class UserMemoryService:
    """The facts users stated about themselves, for the bound tenant.

    Args:
        store: Where they are kept; ``None`` builds the configured one.
        config: Settings; ``None`` reads them at each call.
        llm_service: Model service; ``None`` uses the shared one, resolved on
            first use.
    """

    def __init__(
        self,
        store: UserMemoryStore | None = None,
        config: UserMemoryConfig | None = None,
        llm_service: Any | None = None,
    ) -> None:
        self._config = config
        self._llm_service = llm_service
        self.store = store or build_store(self.config.backend)

    @property
    def config(self) -> UserMemoryConfig:
        """The settings in force."""
        return self._config or get_user_memory_config()

    def _since(self) -> float:
        return time.time() - self.config.retention_days * _DAY

    def expires_at(self, memory: UserMemory) -> float:
        """When ``memory`` stops being used and is deleted (epoch seconds)."""
        return memory.updated_at + self.config.retention_days * _DAY

    # -- the conversation --------------------------------------------------

    async def recall(self, user_id: str) -> list[UserMemory]:
        """What to tell the model about ``user_id``; empty while switched off."""
        return await self.store.recall(
            user_id, since=self._since(), limit=self.config.recall_limit
        )

    async def learn(
        self,
        user_id: str,
        message: str,
        *,
        conversation_id: str | None = None,
        said_at: float | None = None,
    ) -> int:
        """Read one message of ``user_id`` and store the facts it states.

        Args:
            user_id: The person who wrote it (see
                :func:`~baselith.core.services.user_memory.owner.current_owner`).
            message: What they wrote.
            conversation_id: The conversation it belongs to.
            said_at: When it was sent (epoch seconds); now when omitted. A
                "delete all" later than this wins over the message, and one
                older than a day is not read.

        Returns:
            How many facts were stored or refreshed.

        Raises:
            TimeoutError: The model took longer than the configured limit.
            LLMProviderError: The model produced no valid answer.
        """
        from baselith.core.services.user_memory.extraction import (
            extract,
            worth_reading,
        )

        now = time.time()
        said_at = now if said_at is None else said_at
        if said_at < now - MAX_MESSAGE_AGE_SECONDS:
            return 0
        # The free checks first: most deployments have tenants that never opted
        # in, and their messages must not reach another model call.
        if not worth_reading(message) or not (await self.store.status(user_id)).active:
            return 0
        known = await self.store.list_for(user_id, since=self._since())
        learned = await asyncio.wait_for(
            extract(self._llm(), message, known, model=self.config.model),
            timeout=self.config.timeout_seconds,
        )
        for reason in learned.dropped:
            telemetry.increment("user_memory.dropped")
            logger.debug("user_memory_candidate_dropped", extra={"reason": reason})
        if not learned.facts and not learned.forget:
            return 0
        remove = {*learned.forget, *(f.replaces for f in learned.facts if f.replaces)}
        held = await self._held(user_id)
        saved = await self.store.save(
            user_id,
            [new_memory(fact, conversation_id, said_at) for fact in learned.facts],
            # Under a hold nothing is destroyed: an outdated fact stays beside
            # the new one, and the limit is enforced once the hold is lifted.
            remove=() if held else remove,
            keep=None if held else self.config.max_per_user,
        )
        if saved:
            telemetry.increment("user_memory.saved", value=saved)
        return saved

    def _llm(self) -> Any:
        if self._llm_service is None:
            from baselith.core.services.llm import get_llm_service

            self._llm_service = get_llm_service()
        return self._llm_service

    # -- the user's own controls -------------------------------------------

    async def status(self, user_id: str) -> MemoryStatus:
        """Every switch, as it is for ``user_id``."""
        return await self.store.status(user_id)

    async def list_for(self, user_id: str) -> Sequence[UserMemory]:
        """Everything remembered about ``user_id``, whatever the switches say."""
        return await self.store.list_for(user_id, since=self._since())

    async def delete(self, user_id: str, memory_id: str) -> bool:
        """Delete one memory; ``False`` when the user has none with that id.

        Raises:
            MemoryHeldError: A destruction hold covers the user.
        """
        await self._refuse_if_held(user_id)
        return await self.store.delete(user_id, memory_id)

    async def clear(self, user_id: str) -> int:
        """Delete every memory of the user; returns how many there were.

        Raises:
            MemoryHeldError: A destruction hold covers the user.
        """
        await self._refuse_if_held(user_id)
        return await self.store.clear(user_id)

    async def set_paused(self, user_id: str, paused: bool) -> MemoryStatus:
        """Stop, or resume, learning about and recalling ``user_id``."""
        await self.store.set_paused(user_id, paused)
        return await self.store.status(user_id)

    # -- the tenant --------------------------------------------------------

    async def set_tenant_enabled(self, enabled: bool, *, by: str) -> None:
        """Switch the feature for the bound tenant; what is stored stays stored."""
        await self.store.set_tenant_enabled(enabled, by=by)

    async def purge_expired(self, older_than_seconds: float | None = None) -> int:
        """Delete expired memories in every tenant, except those on hold.

        Args:
            older_than_seconds: The horizon; ``None`` uses the configured one.

        Raises:
            RuntimeError: The holds could not be read, so nothing was deleted.
        """
        report = await active_holds()
        if report.unavailable:
            raise RuntimeError("destruction holds could not be read; nothing purged")
        if older_than_seconds is None:
            older_than_seconds = self.config.retention_days * _DAY
        held = {(hold.tenant_id, hold.subject_id) for hold in report.holds}
        return await self.store.purge(older_than_seconds, held=held)

    # -- holds -------------------------------------------------------------

    async def _held(self, user_id: str) -> bool:
        from baselith.core.context import get_current_tenant_id

        tenant = get_current_tenant_id()
        report = await active_holds(tenant_id=tenant, subject_id=user_id)
        return report.blocks(user_id, tenant)

    async def _refuse_if_held(self, user_id: str) -> None:
        if await self._held(user_id):
            raise MemoryHeldError


_service: UserMemoryService | None = None


def get_user_memory_service() -> UserMemoryService:
    """The process-wide service."""
    global _service
    if _service is None:
        _service = UserMemoryService()
    return _service


def reset_user_memory_service() -> None:
    """Drop the shared service (tests, and reconfiguration)."""
    global _service
    _service = None
