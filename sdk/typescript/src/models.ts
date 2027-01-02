/** Request/response types mirroring the server's public contract. */

export interface ChatRequest {
  query: string;
  conversation_id?: string;
  rag_only?: boolean;
  kb_label?: string;
  tenant_id?: string;
  max_response_tokens?: number;
}

/**
 * The agent's answer (`POST /chat`).
 *
 * A run paused for human approval is an outcome of its own, not an answer:
 * `awaiting_approval` is true, `run_id` names the run to decide and resume
 * (`decideApproval`, `resumeRun`), `pending_approval` carries the gated
 * `tool_name` and `category`, and `answer` is only the pause notice.
 *
 * A failed run is not an answer either: `error` is true, `error_code` says why
 * (`budget_exceeded`, `provider_unavailable`, `input_blocked`,
 * `invalid_request` or `run_failed`) and `answer` is only the failure notice.
 */
export interface ChatResponse {
  answer: string;
  metadata?: Record<string, unknown>;
  sources?: Array<Record<string, unknown>>;
  conversation_id?: string;
  run_id?: string | null;
  awaiting_approval?: boolean;
  pending_approval?: Record<string, unknown> | null;
  error?: boolean;
  error_code?: string | null;
}

export interface FeedbackRequest {
  query: string;
  answer: string;
  feedback: 'positive' | 'negative';
  conversation_id?: string;
  sources?: Array<Record<string, unknown>>;
  comment?: string;
}

export interface HealthStatus {
  status: string;
  [key: string]: unknown;
}

export interface ReadinessStatus {
  status: string;
  services?: Record<string, boolean>;
  cached?: boolean;
  [key: string]: unknown;
}

// --- Async agent runs (`/agent/async`, `/agent/status/{task_id}`) ---

/** Submission payload for an async agent run. */
export interface AgentRunRequest {
  query: string;
  conversation_id?: string;
}

/** `202 Accepted` for a queued run; `location` is the `Location` header. */
export interface AgentRunSubmission {
  task_id: string;
  status_url: string;
  location?: string;
  [key: string]: unknown;
}

/** Task states reported by `GET /agent/status/{task_id}`. */
export type AgentRunState = 'pending' | 'queued' | 'running' | 'completed' | 'failed' | 'cancelled';

/** The task tracker record for a queued run. */
export interface AgentRunStatus {
  status: AgentRunState | (string & {});
  progress?: number;
  message?: string;
  updated_at?: string;
  result?: unknown;
  error?: string;
  [key: string]: unknown;
}

// --- Runs (`/runs/{run_id}/...`) ---

/** One structured agent event from `GET /runs/{run_id}/events`. */
export interface RunEvent extends RunEventFields {
  [key: string]: unknown;
}

/** The declared fields of a {@link RunEvent}. */
export interface RunEventFields {
  /** `run_started`, `thought`, `tool_call`, `tool_result`, `memory`, `user_message`, `human`, `chunk`, `final`, `error`. */
  type: string;
  /** The SSE `id:` (the `AgentEvent` id). */
  id?: string;
  content?: string | null;
  data: Record<string, unknown>;
  agent_id?: string;
  timestamp?: string;
  /** Version of the event format; a server that does not send it speaks version 1. */
  schema_version?: number;
}

/**
 * Payload of each event the server emits, by `type`. The values are optional:
 * a field an older server does not send reads `undefined`.
 */
export type RunEventData = {
  run_started: { intent?: string | null };
  thought: { loop_attempt?: number };
  tool_call: { tool_name?: string; category?: string | null; cursor?: number };
  tool_result: {
    tool_name?: string;
    category?: string | null;
    cursor?: number;
    /** The result came from the checkpoint instead of a new call. */
    replayed?: boolean;
    /** How the call went, such as `success` or `failure`. */
    outcome?: string;
    /** Absent from a replayed result. */
    duration_ms?: number;
    /** Why the call did not succeed: a code, never the error's text. */
    error_code?: string;
  };
  /** The agent read a message sent with `messageRun`. The text is never sent. */
  user_message: { message_id?: string };
  human: { tool_name?: string | null; category?: string | null };
  final: { intent?: string | null; response?: string };
  /** `error` is `cancelled` for a run an operator stopped. */
  error: { error?: string };
};

/**
 * A {@link RunEvent} whose `type` this SDK knows, discriminated on `type`:
 * after `isKnownRunEvent(event)`, `event.type === 'tool_call'` narrows `data`.
 */
export type KnownRunEvent = {
  [K in keyof RunEventData]: Omit<RunEventFields, 'type' | 'data'> & {
    type: K;
    data: RunEventData[K] & {
      run_id?: string;
      replayed_from_checkpoint?: boolean;
      /** Events of the run the server lost just before this one. */
      missed_events?: number;
    };
  };
}[keyof RunEventData];

/** Common shape of every cursor-paginated list response. */
export interface Page {
  count: number;
  next_cursor: string | null;
  has_more: boolean;
}

/** What `POST /agent/runs/{run_id}/cancel` did to the run. */
export interface RunCancelResult {
  run_id: string;
  /** `cancelled`: over now. `cancel_requested`: told to stop, the feed ends the run. */
  status: 'cancelled' | 'cancel_requested' | 'already_finished';
  delivered?: 'local' | 'broadcast' | null;
}

/**
 * What `POST /agent/runs/{run_id}/messages` stored with the run.
 *
 * `message_id` comes back in a `user_message` event when the agent reads the
 * message; a run that ends without it did not.
 */
export interface RunMessageResult {
  run_id: string;
  message_id: string;
  /** `awaiting_approval`: read once the run is resumed. */
  run_status: 'running' | 'awaiting_approval';
}

/** Version-ascending snapshot summaries (`GET /runs/{run_id}/history`). */
export interface RunHistoryPage extends Page {
  run_id: string;
  history: Array<Record<string, unknown>>;
}

// --- Approvals (`/approvals`) ---

/** A run durably paused awaiting a reviewer decision. */
export interface PendingApproval {
  run_id: string;
  tenant_id?: string | null;
  query?: string | null;
  intent?: string | null;
  pending_approval: Record<string, unknown>;
  updated_at?: number | null;
}

/** A page of pending approvals (`GET /approvals`), newest first. */
export interface ApprovalPage extends Page {
  pending: PendingApproval[];
}

/**
 * Reviewer decision; `approver` is a display label only (the server records the authenticated principal).
 *
 * `tool_name` and `args_digest` bind the decision to the request the reviewer read: echo the values
 * `GET /approvals` returned under `pending_approval`. When either is sent the server records the decision
 * only if the run still waits on that request, and answers 409 (`approval_mismatch`) otherwise. Omitting
 * both is deprecated: the decision then applies to whatever the run holds pending when it arrives.
 */
export interface ApprovalDecisionRequest {
  approved: boolean;
  approver?: string;
  reason?: string;
  /** `pending_approval.tool_name` of the listing (at most 200 characters). */
  tool_name?: string;
  /** `pending_approval.args_digest` of the listing (at most 128 characters). */
  args_digest?: string;
}

export interface ApprovalDecisionResult {
  run_id: string;
  recorded: boolean;
  approved: boolean;
  /**
   * `true` when the server checked the decision against the `tool_name` and/or `args_digest` sent,
   * `false` when it named neither and so applied to whatever the run held pending (deprecated);
   * absent from a server that predates the field.
   */
  bound?: boolean;
}

export interface RunResumeResult {
  run_id: string;
  result: unknown;
}

// --- Webhooks (`/webhooks`) ---

/** Subscription payload; `event_types` defaults to `["*"]` (all events). */
export interface WebhookCreateRequest {
  url: string;
  event_types?: string[];
  description?: string;
  headers?: Record<string, string>;
}

/** A webhook subscription as the API returns it (signing secret redacted). */
export interface WebhookEndpoint {
  id: string;
  url: string;
  tenant_id?: string;
  event_types: string[];
  enabled: boolean;
  description?: string | null;
  headers?: Record<string, string>;
  created_at?: number;
  has_secret?: boolean;
  [key: string]: unknown;
}

/** A registered endpoint plus its signing `secret` — returned only once. */
export interface WebhookCreated {
  endpoint: WebhookEndpoint;
  secret: string;
}

export interface WebhookPage extends Page {
  endpoints: WebhookEndpoint[];
}

/** The record of attempting to deliver one event to one endpoint. */
export interface WebhookDelivery {
  id: string;
  endpoint_id: string;
  event_id: string;
  event_type: string;
  url?: string;
  tenant_id?: string;
  status: 'pending' | 'success' | 'failed' | (string & {});
  attempts: number;
  last_status_code?: number | null;
  last_error?: string | null;
  created_at?: number;
  completed_at?: number | null;
  payload?: Record<string, unknown>;
  [key: string]: unknown;
}

export interface WebhookDeliveryPage extends Page {
  deliveries: WebhookDelivery[];
}

export interface WebhookReplay {
  status: string;
  delivery: WebhookDelivery;
}

export interface WebhookDeleted {
  status: string;
  endpoint_id: string;
}
