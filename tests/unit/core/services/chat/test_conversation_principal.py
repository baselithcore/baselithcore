"""Conversation history keyed by who the work runs as, in a queued job too.

A queued agent run executes on a worker with the principal its enqueuer carried
(``AgentPrincipal`` in the job's metadata) but **without** the user context: the
job metadata deliberately carries no ``user_id`` key, because that key would
rebind where a ``personal`` plugin keeps its data. The history key used to read
the user context alone, so every queued run keyed its conversation as
``anonymous:<conversation_id>``, and two users posting the same
``conversation_id`` shared (read and appended to) one history.
"""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Awaitable, Callable
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

sys.modules.setdefault("sentence_transformers", MagicMock())
sys.modules.setdefault("torch", MagicMock())

import pytest  # noqa: E402

from baselith.core.auth.principal import (  # noqa: E402
    AgentPrincipal,
    bind_principal,
    reset_principal,
)
from baselith.core.context import reset_user_context, set_user_context  # noqa: E402
from baselith.core.models.chat import ChatRequest  # noqa: E402
from baselith.core.services.chat.service import (  # noqa: E402
    ChatService,
    ChatServiceConfig,
)
from baselith.core.services.chat.utils.conversation import (  # noqa: E402
    conversation_key,
)
from baselith.core.services.chat.utils.history import ChatHistoryManager  # noqa: E402
from baselith.core.task_queue.scheduler import ambient_job_meta  # noqa: E402
from baselith.core.task_queue.worker import _bind_job_principal  # noqa: E402


class _DictCache:
    def __init__(self) -> None:
        self.store: dict[str, Any] = {}

    async def get(self, key: str) -> Any:
        return self.store.get(key)

    async def set(self, key: str, value: Any, *args: Any, **kwargs: Any) -> None:
        self.store[key] = value


def _service(cache: _DictCache) -> ChatService:
    return ChatService(
        config=ChatServiceConfig(history_enabled=True),
        plugin_registry=MagicMock(),
        history_manager=ChatHistoryManager(cache, max_turns=6),
    )


def _agent(*answers: dict[str, Any]) -> MagicMock:
    agent = MagicMock()
    agent.process = AsyncMock(side_effect=list(answers))
    return agent


def _job_meta_for(user_id: str | None) -> dict[str, Any]:
    """What the enqueue side puts in a job's metadata for an authenticated caller."""
    if user_id is None:
        return ambient_job_meta()
    user_token = set_user_context(user_id)
    principal_token = bind_principal(AgentPrincipal(user_id=user_id, tenant_id="t1"))
    try:
        return ambient_job_meta()
    finally:
        reset_principal(principal_token)
        reset_user_context(user_token)


async def _in_worker(meta: dict[str, Any], work: Callable[[], Awaitable[Any]]) -> Any:
    """Run ``work`` the way the worker does: the principal bound, no user context.

    ``TenantAwareWorker.perform_job`` binds the job's principal and only sets the
    user context from a ``user_id`` key in the metadata, which nothing writes.
    A task copies the context at creation, so the binding cannot leak out.
    """

    async def _run() -> Any:
        _bind_job_principal(meta)
        return await work()

    return await asyncio.create_task(_run())


def test_the_job_metadata_carries_no_user_id_key() -> None:
    """The premise of the fix: the worker has no user context to read."""
    meta = _job_meta_for("alice")
    assert "user_id" not in meta
    assert meta["principal"]["user_id"] == "alice"


@pytest.mark.asyncio
async def test_key_inside_a_job_uses_the_principal_user() -> None:
    meta = _job_meta_for("alice")

    key = await _in_worker(meta, lambda: _async(conversation_key("conv-1")))

    assert key == "alice:conv-1"


async def _async(value: Any) -> Any:
    return value


def test_key_prefers_the_user_context_over_the_principal() -> None:
    token = set_user_context("alice")
    principal_token = bind_principal(AgentPrincipal(user_id="alice"))
    try:
        assert conversation_key("c") == "alice:c"
    finally:
        reset_principal(principal_token)
        reset_user_context(token)


def test_key_without_any_identity_stays_anonymous() -> None:
    assert conversation_key("c") == "anonymous:c"
    token = bind_principal(AgentPrincipal(user_id=None, tenant_id="t1"))
    try:
        assert conversation_key("c") == "anonymous:c"
    finally:
        reset_principal(token)


@pytest.mark.asyncio
async def test_two_users_queued_with_one_conversation_id_do_not_share_history() -> None:
    cache = _DictCache()
    service = _service(cache)
    agent = _agent({"response": "noted"}, {"response": "other"})
    alice, mallory = _job_meta_for("alice"), _job_meta_for("mallory")

    async def turn(query: str) -> None:
        await service.handle_chat_async(ChatRequest(query=query, conversation_id="1"))

    with patch.object(ChatService, "agent", new=agent):
        await _in_worker(alice, lambda: turn("private note"))
        await _in_worker(mallory, lambda: turn("what did the other user say?"))

    assert agent.process.await_args_list[1].args[1]["history_text"] == ""
    assert set(cache.store) == {"alice:1", "mallory:1"}


@pytest.mark.asyncio
async def test_a_queued_run_continues_the_users_own_request_history() -> None:
    """The same user's HTTP turn and queued turn share one conversation."""
    cache = _DictCache()
    service = _service(cache)
    agent = _agent({"response": "Paris."}, {"response": "About 2 million."})

    async def http_turn() -> None:
        token = set_user_context("alice")
        try:
            await service.handle_chat_async(
                ChatRequest(query="Capital of France?", conversation_id="c1")
            )
        finally:
            reset_user_context(token)

    async def queued_turn() -> None:
        await service.handle_chat_async(
            ChatRequest(query="Its population?", conversation_id="c1")
        )

    with patch.object(ChatService, "agent", new=agent):
        await http_turn()
        await _in_worker(_job_meta_for("alice"), queued_turn)

    second = agent.process.await_args_list[1].args[1]["history_text"]
    assert "User: Capital of France?\nAssistant: Paris." in second
