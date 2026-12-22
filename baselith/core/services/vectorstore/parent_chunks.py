"""Hierarchical chunks: small pieces are searched, the passage around them is served.

A document is cut into passages of up to :data:`DEFAULT_PARENT_CHUNK_SIZE`
characters (whole sections, when its format has them) and each passage into small
chunks. Only the small chunks get a vector, so a question matches one precise
statement; the answer is then written from the whole passage.

The passage text is stored once, in the payload of its first chunk, and the others
point at it. It is therefore written, deleted and isolated by tenant together with
the chunks, on any vector store, with no table of its own.
"""

from __future__ import annotations

import hashlib
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from baselith.core.models.domain import Document, SearchResult
from baselith.core.observability.logging import get_logger
from baselith.core.services.vectorstore.chunking import (
    PARENT_FIRST,
    PARENT_ID,
    PARENT_PAYLOAD_KEYS,
    PARENT_TEXT,
    chunk_point_id,
    chunk_text,
)
from baselith.core.services.vectorstore.chunking_hierarchical import (
    DEFAULT_CHILD_CHUNK_OVERLAP,
    DEFAULT_CHILD_CHUNK_SIZE,
    DEFAULT_PARENT_CHUNK_SIZE,
)
from baselith.core.services.vectorstore.splitters import (
    MarkdownHeaderSplitter,
    PythonCodeSplitter,
    TextChunk,
    select_splitter,
)

logger = get_logger(__name__)


def _passages(content: str, source_name: str | None) -> list[TextChunk]:
    """Cut ``content`` into passages, keeping neighbouring sections together."""
    size = DEFAULT_PARENT_CHUNK_SIZE
    chosen = select_splitter(source_name)
    if isinstance(chosen, MarkdownHeaderSplitter):
        sections = MarkdownHeaderSplitter(size, 0).split(content)
    elif isinstance(chosen, PythonCodeSplitter):
        sections = PythonCodeSplitter(size, 0).split(content)
    else:
        return [TextChunk(text=part) for part in chunk_text(content, size, 0)]

    passages: list[TextChunk] = []
    for section in sections:
        headings = list(section.metadata.get("headings") or [])
        last = passages[-1] if passages else None
        if last is None or len(last.text) + len(section.text) + 2 > size:
            passages.append(TextChunk(section.text, {"headings": headings}))
            continue
        # The heading path of a passage is what all of its sections share.
        shared: list[str] = []
        for ours, theirs in zip(last.metadata["headings"], headings, strict=False):
            if ours != theirs:
                break
            shared.append(ours)
        passages[-1] = TextChunk(f"{last.text}\n\n{section.text}", {"headings": shared})
    return passages


def hierarchical_chunks(
    document_id: str, content: str, source_name: str | None = None
) -> list[dict[str, Any]]:
    """The document's small chunks, as ``metadata["ingestion_chunks"]`` takes them.

    Args:
        document_id: Id the document is indexed under.
        content: The document text.
        source_name: File name; markdown and python are cut along their structure.
    """
    chunks: list[dict[str, Any]] = []
    for passage in _passages(content, source_name):
        first = len(chunks)
        seed = f"{document_id}\x1f{first}\x1f{passage.text}"
        shared = {
            PARENT_ID: hashlib.sha256(seed.encode()).hexdigest()[:32],
            PARENT_FIRST: first,
            "headings": passage.metadata.get("headings") or [],
        }
        for text in chunk_text(
            passage.text, DEFAULT_CHILD_CHUNK_SIZE, DEFAULT_CHILD_CHUNK_OVERLAP
        ):
            chunks.append({"text": text, **shared})
        if len(chunks) > first:
            chunks[first][PARENT_TEXT] = passage.text
    return chunks


def distinct_passages(results: Sequence[SearchResult]) -> int:
    """How many entries ``results`` make once chunks of one passage are merged."""
    return len(_best_per_passage(results))


def _best_per_passage(results: Sequence[SearchResult]) -> list[SearchResult]:
    """Keep the best-ranked chunk of each passage; other results all stay."""
    seen: set[str] = set()
    kept: list[SearchResult] = []
    for result in results:
        parent = (result.document.metadata or {}).get(PARENT_ID)
        if parent is not None:
            if parent in seen:
                continue
            seen.add(parent)
        kept.append(result)
    return kept


async def expand_results(
    results: Sequence[SearchResult],
    limit: int,
    *,
    tenant_id: str | None,
    fetch: Callable[[list[int | str]], Awaitable[Sequence[Any]]],
) -> tuple[list[SearchResult], bool]:
    """Replace each small chunk with its passage, one entry per passage.

    An entry keeps the rank, the score and the metadata of its best chunk, whose
    own text stays readable as ``metadata["text"]``. A passage that cannot be read
    (the store failed, or the document changed in between) leaves the chunk as
    found: less context, never an error and never another version's text.

    Args:
        results: Hits, best first.
        limit: Entries to return.
        tenant_id: Tenant the search ran for.
        fetch: Reads points by id within that tenant.

    Returns:
        The entries, and whether every passage could be read.
    """
    kept = _best_per_passage(results)[:limit]
    texts: dict[str, str] = {}
    for result in results:
        _collect(result.document.metadata or {}, texts)

    wanted: dict[int | str, None] = {}
    for result in kept:
        meta = result.document.metadata or {}
        first = meta.get(PARENT_FIRST)
        if meta.get(PARENT_ID, "") in texts or not isinstance(first, int):
            continue
        if PARENT_ID in meta:
            wanted[chunk_point_id(result.document.id, first, tenant_id)] = None
    if wanted:
        try:
            for point in await fetch(list(wanted)):
                _collect(getattr(point, "payload", None) or {}, texts)
        except Exception as exc:
            logger.warning(f"Passages not read, serving the matching chunks: {exc}")

    complete = True
    expanded: list[SearchResult] = []
    for result in kept:
        meta = result.document.metadata or {}
        if PARENT_ID not in meta:
            expanded.append(result)
            continue
        text = texts.get(meta[PARENT_ID])
        complete = complete and text is not None
        expanded.append(
            SearchResult(
                document=Document(
                    id=result.document.id,
                    content=result.document.content if text is None else text,
                    metadata={
                        k: v for k, v in meta.items() if k not in PARENT_PAYLOAD_KEYS
                    },
                    vector=result.document.vector,
                ),
                score=result.score,
            )
        )
    return expanded, complete


def _collect(payload: dict[str, Any], texts: dict[str, str]) -> None:
    """Add the passage ``payload`` holds, if it holds one."""
    parent, text = payload.get(PARENT_ID), payload.get(PARENT_TEXT)
    if isinstance(parent, str) and isinstance(text, str) and text:
        texts[parent] = text


__all__ = [
    "distinct_passages",
    "expand_results",
    "hierarchical_chunks",
]
