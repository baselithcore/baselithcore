"""
Chat Models.

Pydantic models for chat requests, responses, and feedback.
"""

import json
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field

#: Upper bound on caller-supplied identifiers (conversation, tenant, KB label).
#: Real ids are UUIDs, slugs or short opaque tokens; the bound keeps a
#: megabyte "id" out of cache keys, log lines and storage rows. Same bound as
#: ``FeedbackRequest.conversation_id``.
MAX_ID_LENGTH = 128

#: Most source references one feedback record may cite. An answer cites a handful
#: of documents; each distinct ``document_id`` becomes a graph write, so the list
#: is the fan-out of one request.
MAX_FEEDBACK_SOURCES = 50
#: Longest ``document_id`` / ``origin`` of a source reference.
MAX_SOURCE_ID_CHARS = 256
#: Longest ``title`` of a source reference.
MAX_SOURCE_TITLE_CHARS = 512
#: Longest ``path`` / ``url`` (and any other free-form text field) of a source.
MAX_SOURCE_LOCATOR_CHARS = 2048
#: Most keys, and longest key, of a free-form source object.
MAX_SOURCE_KEYS = 32
MAX_SOURCE_KEY_CHARS = 128

#: Per-field text limit by name; any other field gets the locator limit.
_SOURCE_FIELD_LIMITS: dict[str, int] = {
    "document_id": MAX_SOURCE_ID_CHARS,
    "origin": MAX_SOURCE_ID_CHARS,
    "title": MAX_SOURCE_TITLE_CHARS,
}


def bound_source_item(item: dict[str, Any]) -> dict[str, Any]:
    """Check a free-form source reference against the per-field limits.

    The typed :class:`FeedbackDocumentReference` carries its limits as
    ``max_length``; a source sent as a plain object (what the RAG path returns,
    with keys such as ``source``) is held to the same limits here, or the
    free-form variant of the union would be the way around them.

    Args:
        item: One source reference.

    Returns:
        ``item`` unchanged.

    Raises:
        ValueError: Too many keys, a key or text value over its limit, or a
            nested value that serialises past the locator limit. The message
            names the field, never its content.
    """
    if len(item) > MAX_SOURCE_KEYS:
        raise ValueError(f"a source accepts at most {MAX_SOURCE_KEYS} fields")
    for key, value in item.items():
        if not isinstance(key, str) or len(key) > MAX_SOURCE_KEY_CHARS:
            raise ValueError(
                f"a source field name is limited to {MAX_SOURCE_KEY_CHARS} characters"
            )
        limit = _SOURCE_FIELD_LIMITS.get(key, MAX_SOURCE_LOCATOR_CHARS)
        if isinstance(value, str):
            size = len(value)
        elif isinstance(value, dict | list | tuple):
            size = len(json.dumps(value, default=str))
        else:
            continue
        if size > limit:
            raise ValueError(f"source field {key!r} is limited to {limit} characters")
    return item


class ChatRequest(BaseModel):
    """
    Request model for the agent.
    Contains the user query and, optionally, the conversation_id.
    The `stream` flag is accepted for compatibility, but the dedicated
    streaming endpoint is `/chat/stream`.
    """

    query: str = Field(..., min_length=1, max_length=8000)
    conversation_id: str | None = Field(default=None, max_length=MAX_ID_LENGTH)
    stream: bool | None = False
    rag_only: bool = False
    kb_label: str | None = Field(default=None, max_length=MAX_ID_LENGTH)
    tenant_id: str | None = Field(default=None, max_length=MAX_ID_LENGTH)
    max_response_tokens: int | None = Field(
        default=None,
        ge=1,
        le=16000,
        description="Upper bound on response tokens. Hard-capped at 16000 to prevent unbounded streams.",
    )

    model_config = ConfigDict(extra="forbid")  # reject unexpected fields


class FeedbackDocumentReference(BaseModel):
    """
    Reference to a source (local file or URL) used in the response.
    - document_id: internal identifier of the indexed document
    - path/url: location of the source (filesystem or external)
    - title: human-readable description for the admin
    - source_type: category of the source (path/url)
    - score: maximum score assigned by the reranker (if available)
    """

    document_id: str | None = Field(default=None, max_length=MAX_SOURCE_ID_CHARS)
    title: str | None = Field(default=None, max_length=MAX_SOURCE_TITLE_CHARS)
    path: str | None = Field(default=None, max_length=MAX_SOURCE_LOCATOR_CHARS)
    url: str | None = Field(default=None, max_length=MAX_SOURCE_LOCATOR_CHARS)
    origin: str | None = Field(default=None, max_length=MAX_SOURCE_ID_CHARS)
    source_type: Literal["path", "url"] | None = None
    score: float | None = None

    model_config = ConfigDict(extra="forbid")


class FeedbackRequest(BaseModel):
    """
    Model for recording feedback on a generated response.
    - query: the question asked
    - answer: the answer provided by the bot
    - feedback: positive or negative rating
    - conversation_id: widget session (if present)
    - sources: references to the documents used in the response, at most
      ``MAX_FEEDBACK_SOURCES`` of them, each within the per-field limits
    """

    query: str = Field(..., min_length=1, max_length=8000)
    answer: str = Field(..., min_length=1, max_length=32000)
    feedback: Literal["positive", "negative"]
    conversation_id: str | None = Field(default=None, max_length=MAX_ID_LENGTH)
    sources: (
        Annotated[
            list[
                FeedbackDocumentReference
                | Annotated[dict[str, Any], AfterValidator(bound_source_item)]
            ],
            Field(max_length=MAX_FEEDBACK_SOURCES),
        ]
        | None
    ) = None
    comment: str | None = Field(default=None, max_length=4000)

    # Ignore (do not persist) unexpected fields rather than allowing arbitrary
    # attacker-supplied keys onto the model / into storage.
    model_config = ConfigDict(extra="ignore")


class ChatResponse(BaseModel):
    """
    Agent response model.
    Contains the answer, metadata, and optional sources.

    ``run_id`` names the run that produced it; a refused request has none.

    A run paused for human approval is an outcome of its own, not an answer:
    ``awaiting_approval`` is true, ``run_id`` names the run to decide and
    resume (``/approvals/{run_id}``), ``pending_approval`` carries the gated
    ``tool_name`` and ``category``, and ``answer`` is only the pause notice.

    A failed run is not an answer either: ``error`` is true, ``error_code``
    says why (``budget_exceeded``, ``provider_unavailable``, ``input_blocked``,
    ``invalid_request`` or ``run_failed``) and ``answer`` is only the failure notice.
    """

    answer: str
    metadata: dict[str, Any] | None = None
    sources: list[dict[str, Any]] | None = None
    conversation_id: str | None = None
    awaiting_approval: bool = False
    run_id: str | None = None
    pending_approval: dict[str, Any] | None = None
    error: bool = False
    error_code: str | None = None

    model_config = ConfigDict(extra="allow")
