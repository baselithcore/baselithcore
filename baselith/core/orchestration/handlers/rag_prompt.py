"""Prompt and citation building blocks of the standard RAG handlers.

Pure functions: they turn retrieved chunks, the conversation history and the
question into the enveloped context block, the user prompt and the citation
descriptors. :mod:`baselith.core.orchestration.handlers.rag` re-exports every
name, so ``from ...handlers.rag import build_rag_user_prompt`` keeps working.
"""

import re
from typing import Any

from baselith.core.orchestration.tool_output import UNTRUSTED_CLOSE_TAG
from baselith.core.services.llm.prompt_parts import SegmentedPrompt

#: Envelope ``tool`` attribute for retrieved chunks.
RAG_CONTEXT_SOURCE = "document_retrieval"

#: Control characters and brackets are not allowed in a ``Source [id]`` label.
_LABEL_UNSAFE = re.compile(r"[\x00-\x1f\x7f\[\]]")


def render_rag_document(doc_id: Any, content: str) -> str:
    """Render one retrieved chunk as a citable, enveloped context entry.

    The chunk is scanned for indirect prompt injection with
    :func:`~baselith.core.guardrails.indirect.scan_external_content` (findings logged
    with the document id; flagged content sanitized under the
    ``BASELITH_SANITIZE_EXTERNAL_CONTENT`` policy, on by default), then sealed
    in the untrusted envelope by
    :func:`~baselith.core.orchestration.tool_output.wrap_untrusted`, which escapes any
    envelope marker inside the text so a document cannot close its envelope
    and write outside it. The ``Source [id]`` label stays outside the envelope
    so the model can still cite it; it is scrubbed of markers too, because a
    document id is not guaranteed to be ours.

    Args:
        doc_id: The document id the model cites.
        content: The chunk text.

    Returns:
        ``Source [id]:`` followed by the enveloped chunk on the next line.
    """
    from baselith.core.guardrails.indirect import scan_external_content
    from baselith.core.orchestration.tool_output import (
        escape_untrusted_markers,
        wrap_untrusted,
    )

    # The label sits outside the envelope: a newline or a closing bracket in
    # an id derived from a path or URL could otherwise forge prompt lines.
    label = _LABEL_UNSAFE.sub(" ", escape_untrusted_markers(str(doc_id)))
    scanned = scan_external_content(content or "", source=f"rag_document:{label}")
    return f"Source [{label}]:\n{wrap_untrusted(scanned, source=RAG_CONTEXT_SOURCE)}"


def render_rag_context(results: list[Any]) -> str:
    """Join retrieved results into the context block, one envelope per chunk.

    Args:
        results: Vector-store hits carrying ``document.id`` and
            ``document.content``.

    Returns:
        The context block for :func:`build_rag_user_prompt`.
    """
    return "\n\n".join(
        render_rag_document(r.document.id, r.document.content) for r in results
    )


def _first_page(metadata: dict[str, Any]) -> Any | None:
    """The chunk's page: ``page`` when set, else the first of ``pages``."""
    page = metadata.get("page")
    if page is not None:
        return page
    pages = metadata.get("pages")
    if isinstance(pages, list | tuple) and pages:
        return pages[0]
    return None


def build_rag_sources(results: list[Any]) -> list[dict[str, Any]]:
    """One citation descriptor per retrieved document, best-first.

    Several chunks of one document collapse into a single entry that keeps the
    best-scoring chunk's score, ``chunk_index`` and ``page``. Every entry has
    ``source`` (the document's locator: the indexed ``source`` path, else its
    id), ``document_id`` and ``score``; ``title``, ``chunk_index`` and
    ``page`` are added when the chunk's metadata has them. This is the shape
    ``ChatResponse.sources`` declares and the one the RAG workflow returns
    (``chat.rag_workflow._source_entry``), so both answer paths agree.

    Args:
        results: Vector-store hits carrying ``document`` and ``score``.

    Returns:
        The deduplicated descriptors, in the order the documents first appear.
    """
    entries: dict[str, dict[str, Any]] = {}
    for result in results:
        document = result.document
        metadata = document.metadata or {}
        document_id = str(metadata.get("document_id") or document.id or "")
        raw_score = getattr(result, "score", None)
        score = float(raw_score) if raw_score is not None else None
        entry = entries.get(document_id)
        if entry is not None:
            best = entry.get("score")
            if score is None or (best is not None and score <= best):
                continue
            entry.pop("chunk_index", None)
            entry.pop("page", None)
        else:
            entry = {
                "source": str(metadata.get("source") or document_id),
                "document_id": document_id,
            }
            title = metadata.get("title")
            if title:
                entry["title"] = str(title)
            entries[document_id] = entry
        entry["score"] = score
        if metadata.get("chunk_index") is not None:
            entry["chunk_index"] = metadata["chunk_index"]
        page = _first_page(metadata)
        if page is not None:
            entry["page"] = page
    return list(entries.values())


#: Opens the section with what the user said about themselves.
_USER_MEMORY_LABEL = (
    "About the user (what they said about themselves in earlier conversations):\n"
)
#: Opens the history section of the user prompt.
_HISTORY_LABEL = "Conversation so far:\n"
#: Where one turn ends and the next begins in the formatted history
#: (``ChatHistoryManager.load``): a blank line, then the user's label.
_TURN_SEPARATOR = "\n\nUser: "


def _history_cache_boundaries(rendered: str) -> list[int]:
    """Offsets, inside the enveloped history, where a reusable prefix ends.

    History is the only part of this prompt that repeats from one turn of a
    conversation to the next (the retrieved chunks and the question change
    every time), and it only ever grows at the end. Two boundaries therefore
    make consecutive requests share a cacheable prefix: the end of the history
    (just before the closing tag, which the next request moves) is what this
    request lets the provider cache, and the start of the newest turn is the
    point the *previous* request cached, so this one reads it back.

    A turn separator that appears inside an answer only moves a boundary; the
    text sent is the same wherever the boundaries fall, so the worst outcome
    is a prefix that does not repeat.

    Args:
        rendered: The history as :func:`render_history_context` returned it.

    Returns:
        Offsets into ``rendered`` (the caller shifts them to the prompt).
    """
    marks: list[int] = []
    newest = rendered.rfind(_TURN_SEPARATOR)
    if newest > 0:
        marks.append(newest)
    if rendered.endswith(UNTRUSTED_CLOSE_TAG):
        marks.append(len(rendered) - len(UNTRUSTED_CLOSE_TAG))
    return marks


def build_rag_user_prompt(
    context_text: str, query: str, history: str = "", user_memories: str = ""
) -> SegmentedPrompt:
    """Compose the user prompt from the context block, prior turns and the query.

    The result is the prompt string, character for character, plus the offsets
    where its history prefix ends (see :func:`_history_cache_boundaries`) so a
    provider with prompt caching can reuse that prefix across a conversation.

    Args:
        context_text: The retrieved document fragments, already enveloped by
            :func:`render_rag_context`.
        query: The user's current question.
        history: Prior turns of this conversation, oldest first (the chat
            service puts them in the context under ``history_text``). They
            let a follow-up ("and the second one?") resolve against what was
            already said; the retrieved context stays the only source of
            facts. Earlier turns can quote tool output or documents, so they
            are scanned and sealed in one untrusted envelope by
            :func:`~baselith.core.orchestration.history_context.render_history_context`
            — pass the raw turns, never an already-enveloped block.
        user_memories: What the user stated about themselves, already enveloped
            by :func:`~baselith.core.services.user_memory.prompt.render_user_memories`.
            It opens the prompt: it changes less often than the history, so the
            cacheable prefix keeps growing behind it.
    """
    from baselith.core.orchestration.history_context import render_history_context

    rendered = render_history_context(history)
    history_block = f"{_HISTORY_LABEL}{rendered}\n\n" if rendered else ""
    about = f"{_USER_MEMORY_LABEL}{user_memories}\n\n" if user_memories else ""
    offset = len(about) + len(_HISTORY_LABEL)
    boundaries = [offset + m for m in _history_cache_boundaries(rendered)]
    return SegmentedPrompt(
        f"{about}{history_block}Context:\n{context_text}\n\nQuestion: {query}\n\nAnswer:",
        boundaries,
    )
