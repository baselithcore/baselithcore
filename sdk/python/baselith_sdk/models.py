"""Typed request/response models for the BaselithCore SDK.

Mirrors the server's public contract (``baselith.core.models.chat``). Kept as a small,
self-contained set of Pydantic v2 models so the SDK has no dependency on the
server package.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class ChatRequest(BaseModel):
    """A query to the agent (`POST /chat`)."""

    query: str = Field(..., min_length=1, max_length=8000)
    conversation_id: str | None = None
    rag_only: bool = False
    kb_label: str | None = None
    tenant_id: str | None = None
    max_response_tokens: int | None = Field(default=None, ge=1, le=16000)

    model_config = ConfigDict(extra="forbid")


class ChatResponse(BaseModel):
    """The agent's answer (`POST /chat`).

    A run paused for human approval is an outcome of its own, not an answer:
    ``awaiting_approval`` is true, ``run_id`` names the run to decide and
    resume (``decide_approval``, ``resume_run``), ``pending_approval`` carries
    the gated ``tool_name`` and ``category``, and ``answer`` is only the pause
    notice.

    A failed run is not an answer either: ``error`` is true, ``error_code``
    says why (``budget_exceeded``, ``provider_unavailable``, ``input_blocked``,
    ``invalid_request`` or ``run_failed``) and ``answer`` is only the failure notice.
    """

    answer: str
    metadata: dict[str, Any] | None = None
    sources: list[dict[str, Any]] | None = None
    conversation_id: str | None = None
    run_id: str | None = None
    awaiting_approval: bool = False
    pending_approval: dict[str, Any] | None = None
    error: bool = False
    error_code: str | None = None

    model_config = ConfigDict(extra="allow")


class FeedbackRequest(BaseModel):
    """Feedback on a generated answer (`POST /feedback`)."""

    query: str = Field(..., min_length=1, max_length=8000)
    answer: str = Field(..., min_length=1, max_length=32000)
    feedback: Literal["positive", "negative"]
    conversation_id: str | None = None
    sources: list[dict[str, Any]] | None = None
    comment: str | None = None

    model_config = ConfigDict(extra="allow")


class HealthStatus(BaseModel):
    """Liveness response (`GET /health`)."""

    status: str

    model_config = ConfigDict(extra="allow")


class ReadinessStatus(BaseModel):
    """Readiness response (`GET /health/ready`)."""

    status: str
    services: dict[str, bool] = Field(default_factory=dict)
    cached: bool = False

    model_config = ConfigDict(extra="allow")


# --- Async agent runs (`/agent/async`, `/agent/status/{task_id}`) ---

#: Task states after which a queued run's status no longer changes.
TERMINAL_RUN_STATUSES = frozenset({"completed", "failed", "cancelled"})

#: ``AgentEvent`` types after which the server closes a run's event stream.
TERMINAL_EVENT_TYPES = frozenset({"final", "error", "human"})


class AgentRunRequest(BaseModel):
    """Submission payload for an async agent run (`POST /agent/async`)."""

    query: str = Field(..., min_length=1, max_length=8000)
    conversation_id: str | None = None

    model_config = ConfigDict(extra="forbid")


class AgentRunSubmission(BaseModel):
    """`202 Accepted` for a queued run: the id to poll and where to poll it.

    ``location`` is the response's ``Location`` header (the same URL as
    ``status_url``).
    """

    task_id: str
    status_url: str
    location: str | None = None

    model_config = ConfigDict(extra="allow")


class AgentRunStatus(BaseModel):
    """The task tracker record for a queued run (`GET /agent/status/{task_id}`).

    ``status`` is one of ``pending``, ``queued``, ``running``, ``completed``,
    ``failed`` or ``cancelled``; ``result`` is set once completed and
    ``error`` once failed.
    """

    status: str
    progress: float | None = None
    message: str | None = None
    updated_at: str | None = None
    result: Any = None
    error: str | None = None

    model_config = ConfigDict(extra="allow")

    @property
    def is_terminal(self) -> bool:
        """Whether the run has stopped changing (completed, failed, cancelled)."""
        return self.status in TERMINAL_RUN_STATUSES


# --- Run events and history (`/runs/...`) ---


class RunEvent(BaseModel):
    """One structured agent event from `GET /runs/{run_id}/events`.

    ``id`` is the SSE ``id:`` (the ``AgentEvent`` id); ``type`` is the SSE
    ``event:`` name (``run_started``, ``thought``, ``tool_call``,
    ``tool_result``, ``memory``, ``human``, ``chunk``, ``final``, ``error``).
    ``schema_version`` is the version of the event format; a server that does not
    send it speaks version 1.
    """

    type: str
    id: str | None = None
    content: str | None = None
    data: dict[str, Any] = Field(default_factory=dict)
    agent_id: str | None = None
    timestamp: str | None = None
    schema_version: int = 1

    model_config = ConfigDict(extra="allow")

    @property
    def missed_events(self) -> int:
        """Events of the run the server lost just before this one (usually 0).

        They cannot be asked for again; the run's history has its steps.
        """
        return self.data.get("missed_events") or 0

    @property
    def is_terminal(self) -> bool:
        """Whether the server closes the stream after this event."""
        return self.type in TERMINAL_EVENT_TYPES


class Page(BaseModel):
    """Common shape of every cursor-paginated list response.

    Pass ``next_cursor`` back as ``cursor`` to fetch the following page, or
    let ``iter_pages`` do it. ``items`` is the page's list, whatever key the
    endpoint names it under.
    """

    count: int = 0
    next_cursor: str | None = None
    has_more: bool = False

    model_config = ConfigDict(extra="allow")

    @property
    def items(self) -> list[Any]:
        """The entries on this page."""
        return []


class RunHistoryPage(Page):
    """Version-ascending snapshot summaries (`GET /runs/{run_id}/history`)."""

    run_id: str
    history: list[dict[str, Any]] = Field(default_factory=list)

    @property
    def items(self) -> list[Any]:
        return list(self.history)


class RunCancelResult(BaseModel):
    """What `POST /agent/runs/{run_id}/cancel` did to the run.

    ``status`` is ``cancelled`` (the run is over), ``cancel_requested`` (the
    executing task was told to stop) or ``already_finished``.
    """

    run_id: str
    status: str
    delivered: str | None = None

    model_config = ConfigDict(extra="allow")


class RunMessageResult(BaseModel):
    """What `POST /agent/runs/{run_id}/messages` stored with the run.

    ``message_id`` comes back in a ``user_message`` event when the agent reads
    the message; a run that ends without it did not. ``run_status`` is
    ``running``, or ``awaiting_approval`` for a run that reads it once resumed.
    """

    run_id: str
    message_id: str
    run_status: str

    model_config = ConfigDict(extra="allow")


# --- Approvals (`/approvals`) ---


class PendingApproval(BaseModel):
    """A run durably paused awaiting a reviewer decision."""

    run_id: str
    tenant_id: str | None = None
    query: str | None = None
    intent: str | None = None
    pending_approval: dict[str, Any] = Field(default_factory=dict)
    updated_at: float | None = None

    model_config = ConfigDict(extra="allow")


class ApprovalPage(Page):
    """A page of pending approvals (`GET /approvals`), newest first."""

    pending: list[PendingApproval] = Field(default_factory=list)

    @property
    def items(self) -> list[Any]:
        return list(self.pending)


class ApprovalDecisionResult(BaseModel):
    """Acknowledgement of a recorded decision (`POST /approvals/{run_id}/decision`).

    ``bound`` is ``True`` when the server checked the decision against the
    ``tool_name`` and/or ``args_digest`` the request named, ``False`` when it
    named neither and so applied to whatever the run held pending (deprecated),
    and ``None`` when the server predates the field.
    """

    run_id: str
    recorded: bool
    approved: bool
    bound: bool | None = None

    model_config = ConfigDict(extra="allow")


class RunResumeResult(BaseModel):
    """Outcome of resuming a checkpointed run (`POST /approvals/{run_id}/resume`)."""

    run_id: str
    result: Any = None

    model_config = ConfigDict(extra="allow")


# --- Webhooks (`/webhooks`) ---


class WebhookEndpoint(BaseModel):
    """A webhook subscription as the API returns it (signing secret redacted)."""

    id: str
    url: str
    tenant_id: str | None = None
    event_types: list[str] = Field(default_factory=list)
    enabled: bool = True
    description: str | None = None
    headers: dict[str, str] = Field(default_factory=dict)
    created_at: float | None = None
    has_secret: bool = True

    model_config = ConfigDict(extra="allow")


class WebhookCreated(BaseModel):
    """A registered endpoint plus its signing ``secret`` — returned only once."""

    endpoint: WebhookEndpoint
    secret: str

    model_config = ConfigDict(extra="allow")


class WebhookPage(Page):
    """A page of webhook endpoints (`GET /webhooks`)."""

    endpoints: list[WebhookEndpoint] = Field(default_factory=list)

    @property
    def items(self) -> list[Any]:
        return list(self.endpoints)


class WebhookDelivery(BaseModel):
    """The record of attempting to deliver one event to one endpoint."""

    id: str
    endpoint_id: str
    event_id: str
    event_type: str
    url: str | None = None
    tenant_id: str | None = None
    status: str = "pending"
    attempts: int = 0
    last_status_code: int | None = None
    last_error: str | None = None
    created_at: float | None = None
    completed_at: float | None = None
    payload: dict[str, Any] = Field(default_factory=dict)

    model_config = ConfigDict(extra="allow")


class WebhookDeliveryPage(Page):
    """A page of delivery records (`GET /webhooks/deliveries`)."""

    deliveries: list[WebhookDelivery] = Field(default_factory=list)

    @property
    def items(self) -> list[Any]:
        return list(self.deliveries)


class WebhookReplay(BaseModel):
    """Result of re-attempting a delivery (`POST /webhooks/deliveries/{id}/replay`)."""

    status: str
    delivery: WebhookDelivery

    model_config = ConfigDict(extra="allow")


class ApprovalDecisionRequest(BaseModel):
    """Reviewer decision (`POST /approvals/{run_id}/decision`).

    ``approver`` is only a display label: the server records the
    authenticated principal as the reviewer.

    ``tool_name`` and ``args_digest`` bind the decision to the request the
    reviewer read: echo the values ``GET /approvals`` returned under
    ``pending_approval``. When either is sent the server records the decision
    only if the run still waits on that request, and answers ``409``
    (``approval_mismatch``) otherwise. Omitting both is deprecated: the decision
    then applies to whatever the run holds pending when it arrives.
    """

    approved: bool
    approver: str | None = Field(default=None, max_length=200)
    reason: str | None = Field(default=None, max_length=2000)
    tool_name: str | None = Field(default=None, max_length=200)
    args_digest: str | None = Field(default=None, max_length=128)

    model_config = ConfigDict(extra="forbid")


def _decision_request(
    approved: bool,
    reason: str | None,
    approver: str | None,
    tool_name: str | None,
    args_digest: str | None,
) -> ApprovalDecisionRequest:
    """The decision a client sends; fields left ``None`` stay out of the body."""
    return ApprovalDecisionRequest(
        approved=approved,
        reason=reason,
        approver=approver,
        tool_name=tool_name,
        args_digest=args_digest,
    )


class WebhookCreateRequest(BaseModel):
    """Subscription payload (`POST /webhooks`); ``["*"]`` subscribes to all."""

    url: str = Field(..., min_length=1, max_length=2048)
    event_types: list[str] = Field(default_factory=lambda: ["*"])
    description: str | None = None
    headers: dict[str, str] | None = None

    model_config = ConfigDict(extra="forbid")
