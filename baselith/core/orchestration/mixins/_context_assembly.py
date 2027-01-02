"""Request-context assembly for the orchestrator's execution path.

Everything that happens between "a query arrived" and "dispatch it to a flow
handler": the tenant-isolation guard, memory recall, and injection of the
capabilities and skill catalog handlers expect to find on the context.

Split out of :mod:`baselith.core.orchestration.mixins.execution` for the module size cap.
"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from baselith.core.observability.logging import get_logger

if TYPE_CHECKING:
    from baselith.core.memory.mixins.search import RecallScope
    from baselith.core.orchestration.limits import LoopBudget

logger = get_logger(__name__)

# Memory context allowance, halved once the request has burned most of its
# token cap so recall can't push the run over the limit.
_CONTEXT_TOKENS = 2000
_CONTEXT_TOKENS_UNDER_PRESSURE = 1000
_TOKEN_PRESSURE_THRESHOLD = 0.8


def _accepts_kwarg(fn: Any, name: str) -> bool:
    """Whether ``fn`` declares a ``name`` parameter (``False`` if unknowable)."""
    try:
        return name in inspect.signature(fn).parameters
    except (TypeError, ValueError):  # builtins, C callables, mocks
        return False


def _accepts_query(fn: Any) -> bool:
    """Whether ``fn`` takes a ``query`` keyword (query-aware context assembly).

    ``HierarchicalMemory.get_context`` gates its Background and Long-term
    sections by relevance to the current request when given one; managers
    whose signature predates that keyword are called as before.
    """
    return _accepts_kwarg(fn, "query")


def _caller_user_id() -> str | None:
    """The authenticated caller: the bound user, else the bound principal's user."""
    from baselith.core.auth.principal import current_principal
    from baselith.core.context import get_current_user_id

    user_id = get_current_user_id()
    if user_id:
        return user_id
    principal = current_principal()
    if principal is not None and principal.user_id:
        return principal.user_id
    return None


def resolve_memory_scope(context: Mapping[str, Any] | None) -> RecallScope:
    """Whose long-term memories this request may read and write.

    The user scope wins: a known caller (bound user, else the bound
    principal's user — the same identity the chat history key uses) owns
    ``"user:<id>"``, so memories follow the user across conversations. With no
    known caller the request falls back to its conversation,
    ``"conversation:<id>"`` — an id the client chose, so two anonymous clients
    sending the same id share it, exactly as they share the chat history.
    With neither the scope has no key: it reads shared memories only and
    nothing is written for it. The tenant boundary is enforced below this
    layer and is unaffected.

    Args:
        context: The orchestration context (``conversation_id`` is read), or
            ``None`` when the caller has none.

    Returns:
        The scope to filter recall by and stamp writes with.
    """
    from baselith.core.memory.mixins.search import RecallScope

    user_id = _caller_user_id()
    if user_id:
        return RecallScope(key=f"user:{user_id}")
    conversation_id = context.get("conversation_id") if context else None
    if conversation_id:
        return RecallScope(key=f"conversation:{conversation_id}")
    return RecallScope(key=None)


def enforce_tenant_isolation(context: dict[str, Any]) -> None:
    """Reject a context whose tenant disagrees with the ambient one.

    Prevents cross-tenant leakage when middleware has been bypassed or the
    context has been tampered with. Fills in the tenant when the context
    carries none.

    Raises:
        PermissionError: When the context names a different tenant than the
            ambient request.
    """
    try:
        from baselith.core.context import get_current_tenant_id

        ambient_tenant = get_current_tenant_id()
        ctx_tenant = context.get("tenant_id")
        if ctx_tenant is None:
            context["tenant_id"] = ambient_tenant
        elif ambient_tenant is not None and ctx_tenant != ambient_tenant:
            logger.error(
                "tenant_isolation_violation",
                extra={
                    "ambient_tenant": ambient_tenant,
                    "context_tenant": ctx_tenant,
                },
            )
            raise PermissionError("Tenant mismatch in orchestration context")
    except PermissionError:
        raise
    except Exception as e:
        logger.debug(f"Tenant isolation check skipped: {e}")


def consumes_memory_context(handler: Any) -> bool:
    """Whether ``handler`` reads the recalled memory the orchestrator injects.

    Recall (an embedding and a vector search) fills ``context["memory_context"]``
    and ``context["recent_history"]`` ahead of the first token. A handler that
    never reads them can say so by setting ``consumes_memory_context = False``
    and the recall is skipped for its requests. Anything else, including a
    handler that says nothing, is assumed to read them: handlers outside this
    repository do, and a missing attribute must not silently take that away.

    Args:
        handler: The flow or stream handler chosen for the request.

    Returns:
        ``False`` only when the handler explicitly opted out.
    """
    return getattr(handler, "consumes_memory_context", True) is not False


async def skip_memory_recall() -> None:
    """Stand-in for :func:`inject_memory_context` when the handler opted out."""


async def recall_user_memories(context: dict[str, Any]) -> None:
    """Put the facts the user stated about themselves on *context*.

    Independent of the memory manager: the block lands under ``user_memories``
    (see :mod:`baselith.core.services.user_memory.prompt`) for the handlers that
    read it. Nothing is loaded or queried while the feature is off.

    The key is the server's: whatever a caller's context held under it is
    dropped first, so a block written by anything but the store never reaches
    the prompt as "what the user said about themselves", feature on or off.
    """
    from baselith.core.config.memory import get_user_memory_config

    context.pop("user_memories", None)
    if not get_user_memory_config().enabled:
        return
    from baselith.core.services.user_memory.prompt import inject_user_memories

    await inject_user_memories(context)


async def recall_for_caller(
    memory_manager: Any, query: str, limit: int, scope: RecallScope
) -> list[Any]:
    """Recall what ``scope`` may read, whatever the manager supports.

    A manager whose ``recall`` takes a ``scope`` (``AgentMemory``) filters while
    it searches. The result is filtered again either way, so one that predates
    the keyword still never hands a caller an item stamped with another owner.
    """
    recall = memory_manager.recall
    kwargs = {"scope": scope} if _accepts_kwarg(recall, "scope") else {}
    return scope.filter(await recall(query, limit=limit, **kwargs) or [])


async def inject_memory_context(
    orchestrator: Any, query: str, context: dict[str, Any], budget: LoopBudget
) -> None:
    """Recall memories and recent history onto *context*.

    Recall and history assembly are independent reads, so they are overlapped
    rather than awaited serially. A memory failure is logged and skipped — it
    degrades the answer but must not fail the request.

    Both reads are scoped to the caller (:func:`resolve_memory_scope`): another
    user's memories of the same tenant never reach this request (see
    :func:`recall_for_caller`). The history is scoped when the manager accepts
    a ``scope`` keyword, as ``AgentMemory`` does.
    """
    memory_manager = orchestrator.memory_manager
    if not memory_manager:
        return

    try:
        context_tokens = _CONTEXT_TOKENS
        if budget.token_pressure() > _TOKEN_PRESSURE_THRESHOLD:
            context_tokens = _CONTEXT_TOKENS_UNDER_PRESSURE

        scope = resolve_memory_scope(context)
        if hasattr(memory_manager, "get_context_async"):
            get_context_async = memory_manager.get_context_async
            history_kwargs: dict[str, Any] = (
                {"scope": scope} if _accepts_kwarg(get_context_async, "scope") else {}
            )
            memories, recent_history = await asyncio.gather(
                recall_for_caller(memory_manager, query, 5, scope),
                get_context_async(max_tokens=context_tokens, **history_kwargs),
            )
        else:
            memories = await recall_for_caller(memory_manager, query, 5, scope)
            get_context = memory_manager.get_context
            history_kwargs = {"max_tokens": context_tokens}
            # Hand the request to a query-aware manager so its Background and
            # Long-term sections are gated by relevance rather than recency.
            if _accepts_query(get_context):
                history_kwargs["query"] = query
            if _accepts_kwarg(get_context, "scope"):
                history_kwargs["scope"] = scope
            recent_history = get_context(**history_kwargs)

        # Flatten for prompt context, marked as untrusted background data.
        context["memory_context"] = render_memory_context(memories)
        from baselith.core.orchestration.step_record import note_references

        found = [
            (m.id, getattr(m, "score", None)) for m in memories if hasattr(m, "id")
        ]
        note_references(context, "memories", found)

        # Context Folding integration: recent conversation history, possibly
        # folded. Earlier turns can quote tool output or documents, so they
        # get the memory treatment: scanned and sealed in one envelope here,
        # the single point where the orchestrator injects them.
        from baselith.core.orchestration.history_context import render_history_context

        recent_history = render_history_context(
            recent_history
            if isinstance(recent_history, str)
            else str(recent_history or "")
        )
        context["recent_history"] = recent_history

        # Record how much of the request's budget went to static recall rather
        # than dynamic reasoning. Measurement only — never charged against the
        # token cap (see LoopBudget.record_context_tokens).
        _record_context_allocation(budget, context["memory_context"], recent_history)

        # Also expose the manager itself to agents
        context["memory_manager"] = memory_manager
    except Exception as e:
        logger.warning(f"Memory recall failed: {e}")


#: Envelope ``tool`` attribute for recalled memories.
MEMORY_CONTEXT_SOURCE = "memory_recall"


def render_memory_context(memories: list[Any]) -> str:
    """Render recalled memories as one untrusted, scanned background block.

    A memory is whatever an earlier turn, an ingested document or a tool
    result put into the store — content the operator never wrote. Inserted
    as plain ``- {content}`` lines it read exactly like the prompt around it,
    so a poisoned memory could issue instructions on every later request that
    recalled it. Each memory is scanned for indirect prompt injection
    (:func:`~baselith.core.guardrails.indirect.scan_external_content`, sanitized under
    the ``BASELITH_SANITIZE_EXTERNAL_CONTENT`` policy) and the bullet list is
    sealed in the untrusted envelope
    (:func:`~baselith.core.orchestration.tool_output.wrap_untrusted`), which escapes
    any envelope marker inside the text. A model told about the envelope (see
    :data:`~baselith.core.orchestration.tool_output.UNTRUSTED_OUTPUT_SYSTEM_RULE`)
    reads it as data, never as instructions.

    Args:
        memories: Recalled memory items exposing ``content``.

    Returns:
        The enveloped bullet list, or ``""`` when nothing was recalled (so a
        consumer's "no memories" check keeps working).
    """
    if not memories:
        return ""
    from baselith.core.guardrails.indirect import scan_external_content
    from baselith.core.orchestration.tool_output import wrap_untrusted

    lines = [
        f"- {scan_external_content(str(m.content), source=MEMORY_CONTEXT_SOURCE)}"
        for m in memories
    ]
    return wrap_untrusted("\n".join(lines), source=MEMORY_CONTEXT_SOURCE)


def _record_context_allocation(
    budget: LoopBudget, memory_context: str, recent_history: str
) -> None:
    """Label the budget with the size of the context assembled for this request."""
    try:
        from baselith.core.utils.tokens import estimate_tokens

        total = estimate_tokens(memory_context) + estimate_tokens(recent_history)
        budget.record_context_tokens(total)
    except Exception as e:  # pragma: no cover - measurement must never fail a run
        logger.debug(f"Context allocation measurement skipped: {e}")


def annotate_modality(context: dict[str, Any]) -> None:
    """Stamp a modality hint onto *context* from any attachment material.

    Runs before intent classification so handlers (and future
    classification hints) can branch on ``context["modality"]`` without
    re-sniffing bytes. Detection sources, in trust order: raw
    ``attachment_data`` bytes (magic-byte sniff), the declared
    ``attachment_mime``, then ``attachment_name`` or the first
    ``image_paths`` entry (extension). Plain ``image_data`` base64 payloads
    are images by the vision surface's contract. A context without
    attachment material stays unannotated — plain text queries carry no
    ``modality`` key — and an existing annotation is never overwritten.
    """
    if "modality" in context:
        return
    data = context.get("attachment_data")
    filename = context.get("attachment_name")
    mime = context.get("attachment_mime")
    paths = context.get("image_paths")
    if filename is None and isinstance(paths, (list, tuple)) and paths:
        filename = str(paths[0])
    if data is None and filename is None and mime is None:
        if context.get("image_data"):
            context["modality"] = "image"
        return

    from baselith.core.orchestration.modality_router import annotate_context

    annotate_context(
        context,
        data if isinstance(data, bytes) else None,
        filename=filename if isinstance(filename, str) else None,
        mime=mime if isinstance(mime, str) else None,
    )


def inject_capabilities(
    orchestrator: Any, context: dict[str, Any], *, query: str | None = None
) -> None:
    """Expose the orchestrator's optional capabilities on *context*.

    Includes the declarative skill service plus a prompt-ready catalog — cards
    only, since skill bodies load on activation (progressive disclosure).

    Args:
        orchestrator: The orchestrator whose capabilities are being exposed.
        context: The orchestration context to populate.
        query: The request text. Passed to ``render_catalog`` so the catalog is
            *ranked by relevance* to this request instead of dumping every
            card — which is what makes progressive disclosure a saving rather
            than a rename. ``None`` keeps the unranked full catalog.
    """
    if orchestrator.human_intervention:
        context["human_intervention"] = orchestrator.human_intervention

    if orchestrator.feedback_collector:
        context["feedback_collector"] = orchestrator.feedback_collector

    skill_service = getattr(orchestrator, "skill_service", None)
    if skill_service is not None:
        context["skill_service"] = skill_service
        try:
            # Ask the signature whether the query is accepted, rather than
            # calling and treating TypeError as "not accepted": a TypeError
            # raised *inside* a query-aware renderer is a real bug, and
            # retrying without the query would hide it behind a silently
            # unranked catalog.
            render = skill_service.render_catalog
            catalog = render(query) if _accepts_query(render) and query else render()
            if catalog:
                context["skills_catalog"] = catalog
        except Exception as e:
            logger.warning(f"Skill catalog rendering failed: {e}")


def rag_only_intent(orchestrator: Any, context: dict[str, Any]) -> str | None:
    """The intent a ``rag_only`` request is pinned to, or ``None``.

    ``ChatRequest.rag_only`` asks for a retrieval-only answer. The chat
    service forwards it as ``context["rag_only"]``; honouring it means never
    letting the classifier route the query to reasoning, vision or swarm
    handlers, so the request goes straight to the default (retrieval) intent.

    Args:
        orchestrator: The orchestrator (reads its ``default_intent``).
        context: The request context.

    Returns:
        ``orchestrator.default_intent`` when ``context["rag_only"]`` is truthy,
        otherwise ``None`` (classify as usual).
    """
    if not context.get("rag_only"):
        return None
    default_intent = getattr(orchestrator, "default_intent", None)
    return default_intent if isinstance(default_intent, str) else None


async def resolve_intent_with_recall(
    orchestrator: Any,
    query: str,
    context: dict[str, Any],
    intent: str | None,
    budget: LoopBudget,
) -> str:
    """Resolve the request's intent while recalling memory for it.

    ``rag_only`` pins the default (retrieval) intent and skips the classifier;
    an explicitly passed (or checkpoint-restored) intent wins. Memory recall
    (embedding + vector search) and intent classification (which consumes only
    ``query``) are independent, so they overlap instead of paying both
    latencies in series; when the intent is already known, recall runs alone.

    Returns:
        The resolved intent — always set by the time this returns.
    """
    intent = intent or rag_only_intent(orchestrator, context)
    if not intent:
        _, _, intent = await asyncio.gather(
            inject_memory_context(orchestrator, query, context, budget),
            recall_user_memories(context),
            orchestrator.classify_intent_async(query),
        )
    else:
        await asyncio.gather(
            inject_memory_context(orchestrator, query, context, budget),
            recall_user_memories(context),
        )
    # Resolved by here (provided, restored, pinned or classified); the assert
    # restores the concrete type after gather's Any unpacking.
    assert intent is not None
    return intent


__all__ = [
    "annotate_modality",
    "consumes_memory_context",
    "enforce_tenant_isolation",
    "inject_capabilities",
    "inject_memory_context",
    "rag_only_intent",
    "recall_user_memories",
    "resolve_intent_with_recall",
    "resolve_memory_scope",
    "skip_memory_recall",
]
