/**
 * Typed client for the BaselithCore API.
 *
 * Built on the platform `fetch` (Node >=18, browsers, edge runtimes) with no
 * runtime dependencies. Features: API-key/bearer/Basic auth, retry with
 * backoff + jitter on 429/5xx (honouring `Retry-After`; a non-idempotent call
 * — approval decision, run resume, delivery replay — is re-sent only when it
 * provably never left the client or got a 429), idempotency keys,
 * streaming, cursor pagination, and a typed error hierarchy parsed from the
 * API's error envelope. Covers chat, feedback, probes, async agent runs, run
 * event streams, history and cancellation, approvals, and webhooks. The
 * transport (auth, retries, timeouts) is in `transport.ts`.
 *
 * Routes are written as their OpenAPI templates (`/agent/status/{task_id}`)
 * with `pathParams` filled in by `request()`, so the `sdk-contract` gate can
 * read them from this file.
 *
 * @example
 * ```ts
 * const client = new BaselithClient({ baseUrl: "https://api.example.com", apiKey: "sk-..." });
 * const res = await client.chat("hello");
 * console.log(res.answer);
 * for await (const chunk of client.chatStream("tell me a story")) process.stdout.write(chunk);
 * ```
 */

import { errorFromResponse } from './errors.js';
import type {
  AgentRunRequest,
  AgentRunStatus,
  AgentRunSubmission,
  ApprovalDecisionRequest,
  ApprovalDecisionResult,
  ApprovalPage,
  ChatRequest,
  ChatResponse,
  FeedbackRequest,
  HealthStatus,
  Page,
  ReadinessStatus,
  RunCancelResult,
  RunEvent,
  RunHistoryPage,
  RunMessageResult,
  RunResumeResult,
  WebhookCreated,
  WebhookCreateRequest,
  WebhookDeleted,
  WebhookDeliveryPage,
  WebhookPage,
  WebhookReplay,
} from './models.js';
import { decodeBody } from './http.js';
import { iterPages, pollUntilTerminal, type PageOptions } from './pagination.js';
import { decodeRunEvents, decodeSseStream, readTextChunks } from './sse.js';
import { Transport, type BaselithClientOptions } from './transport.js';

export { ChatStreamError } from './sse.js';
export type { BaselithClientOptions } from './transport.js';

/** Default `resumeRun` timeout: the server runs the resumed loop in-request (~600 s). */
const DEFAULT_RESUME_TIMEOUT_MS = 660_000;
const VERSION = '1.11.0';
const USER_AGENT = `baselith-sdk-ts/${VERSION}`;

/** The run events an open SSE response carries. */
async function* runEvents(res: Response): AsyncGenerator<RunEvent> {
  if (!res.body) {
    const text = await res.text();
    yield* decodeRunEvents(text ? [text] : []);
    return;
  }
  yield* decodeRunEvents(readTextChunks(res.body.getReader()));
}

export class BaselithClient extends Transport {
  constructor(opts: BaselithClientOptions) {
    super(opts, USER_AGENT);
  }

  /** Send a query to the agent and return the typed response. */
  async chat(query: string, opts: Partial<ChatRequest> = {}): Promise<ChatResponse> {
    const body: ChatRequest = { query, ...opts };
    const res = await this.request('POST', '/chat', { body });
    return (await res.json()) as ChatResponse;
  }

  /**
   * Stream the agent's answer as text chunks.
   *
   * The wire format is Server-Sent Events (see {@link ChatStreamError} for
   * the mid-stream failure case); this decodes the frames and yields just
   * the text. `onRunId` is called once, before the first chunk, with the id
   * `cancelRun` and `attachRun` take, when the server names one.
   */
  async *chatStream(
    query: string,
    opts: Partial<ChatRequest> & { onRunId?: (runId: string) => void } = {}
  ): AsyncGenerator<string> {
    const { onRunId, ...rest } = opts;
    const body: ChatRequest = { query, ...rest };
    const res = await this.rawFetch(this.url('/chat/stream'), {
      method: 'POST',
      headers: this.headers({ 'Content-Type': 'application/json' }),
      body: JSON.stringify(body),
    });
    if (res.status >= 400) {
      throw errorFromResponse(
        res.status,
        await decodeBody(res),
        res.headers.get('X-Request-ID') ?? undefined
      );
    }
    const runId = res.headers.get('X-Baselith-Run-Id');
    if (runId) onRunId?.(runId);
    if (!res.body) {
      const text = await res.text();
      yield* decodeSseStream(text ? [text] : []);
      return;
    }
    yield* decodeSseStream(readTextChunks(res.body.getReader()));
  }

  /** Record feedback on a generated answer (idempotency key auto-generated). */
  async submitFeedback(
    feedback: FeedbackRequest,
    idempotencyKey?: string
  ): Promise<Record<string, unknown>> {
    const res = await this.request('POST', '/feedback', {
      body: feedback,
      idempotencyKey: idempotencyKey ?? crypto.randomUUID(),
    });
    return (await res.json()) as Record<string, unknown>;
  }

  /** Liveness probe (unauthenticated, unversioned). */
  async health(): Promise<HealthStatus> {
    const res = await this.request('GET', '/health', { versioned: false });
    return (await res.json()) as HealthStatus;
  }

  /** Readiness probe (unauthenticated, unversioned). */
  async readiness(): Promise<ReadinessStatus> {
    const res = await this.request('GET', '/health/ready', { versioned: false });
    return (await res.json()) as ReadinessStatus;
  }

  // --- Async agent runs ---

  /** Queue an agent run; returns its `task_id` and poll URL (`202 Accepted`). */
  async submitAgentRun(
    query: string,
    opts: Omit<AgentRunRequest, 'query'> & { idempotencyKey?: string } = {}
  ): Promise<AgentRunSubmission> {
    const { idempotencyKey, ...rest } = opts;
    const body: AgentRunRequest = { query, ...rest };
    const res = await this.request('POST', '/agent/async', {
      body,
      idempotencyKey: idempotencyKey ?? crypto.randomUUID(),
    });
    const sub = (await res.json()) as AgentRunSubmission;
    const location = res.headers.get('Location');
    return location ? { ...sub, location } : sub;
  }

  /** Current status of a queued run (404 for unknown or other-tenant ids). */
  async getAgentRun(taskId: string): Promise<AgentRunStatus> {
    const res = await this.request('GET', '/agent/status/{task_id}', {
      pathParams: { task_id: taskId },
    });
    return (await res.json()) as AgentRunStatus;
  }

  /**
   * Poll until the run is completed, failed or cancelled.
   * Throws {@link RunTimeoutError} once `timeoutMs` (default 300000) elapses.
   */
  async waitForRun(
    taskId: string,
    opts: { timeoutMs?: number; pollIntervalMs?: number } = {}
  ): Promise<AgentRunStatus> {
    return pollUntilTerminal(
      (id) => this.getAgentRun(id),
      taskId,
      opts.timeoutMs ?? 300_000,
      opts.pollIntervalMs ?? 2_000
    );
  }

  // --- Runs: events and history ---

  /**
   * Stream a run's structured events (SSE) until its terminal event.
   *
   * The run must exist (an unknown run id is a 404). After a dropped
   * connection pass the `id` of the last event you hold as `lastEventId`: a
   * server with the Redis run-events bridge first sends what followed it (or
   * all it keeps, without one), possibly repeating an event under the same
   * `id`; any other server starts at the moment of attachment. A finished or
   * paused run ends the feed with its outcome.
   */
  async *streamRunEvents(
    runId: string,
    opts: { lastEventId?: string } = {}
  ): AsyncGenerator<RunEvent> {
    const res = await this.request('GET', '/runs/{run_id}/events', {
      pathParams: { run_id: runId },
      headers: {
        Accept: 'text/event-stream',
        ...(opts.lastEventId ? { 'Last-Event-ID': opts.lastEventId } : {}),
      },
    });
    yield* runEvents(res);
  }

  /** One page of a run's version-ascending snapshot summaries. */
  async getRunHistory(runId: string, opts: PageOptions = {}): Promise<RunHistoryPage> {
    const res = await this.request('GET', '/runs/{run_id}/history', {
      pathParams: { run_id: runId },
      query: { limit: opts.limit, cursor: opts.cursor },
    });
    return (await res.json()) as RunHistoryPage;
  }

  // --- Runs the calling user started ---

  /**
   * Follow a run you started (SSE) until its terminal event.
   *
   * The feed of {@link streamRunEvents} behind the credentials `chat` takes. A
   * run you did not start is a 404, as an unknown one is. Leaving the loop does
   * not stop the run; {@link cancelRun} does.
   */
  async *attachRun(runId: string, opts: { lastEventId?: string } = {}): AsyncGenerator<RunEvent> {
    const res = await this.request('GET', '/agent/runs/{run_id}/events', {
      pathParams: { run_id: runId },
      headers: {
        Accept: 'text/event-stream',
        ...(opts.lastEventId ? { 'Last-Event-ID': opts.lastEventId } : {}),
      },
    });
    yield* runEvents(res);
  }

  /**
   * Stop a run you started. Idempotent, so it is retried like a read.
   *
   * `cancel_requested` means the executing task was told to stop: the run's
   * feed then ends on `error` with `cancelled`.
   */
  async cancelRun(runId: string, opts: { reason?: string } = {}): Promise<RunCancelResult> {
    const res = await this.request('POST', '/agent/runs/{run_id}/cancel', {
      pathParams: { run_id: runId },
      body: { reason: opts.reason ?? null },
    });
    return (await res.json()) as RunCancelResult;
  }

  /**
   * Tell a run you started something while it works.
   *
   * The agent reads it before its next model call, or before it answers. The
   * feed of {@link attachRun} then carries a `user_message` event with the
   * returned `message_id`; a run that ends without it did not read it.
   */
  async messageRun(
    runId: string,
    message: string,
    opts: { idempotencyKey?: string } = {}
  ): Promise<RunMessageResult> {
    const res = await this.request('POST', '/agent/runs/{run_id}/messages', {
      pathParams: { run_id: runId },
      body: { message },
      idempotencyKey: opts.idempotencyKey ?? crypto.randomUUID(),
      unsafe: true,
    });
    return (await res.json()) as RunMessageResult;
  }

  // --- Approvals ---

  /** One page of runs paused awaiting a decision (newest first). */
  async listApprovals(opts: PageOptions & { tenantId?: string } = {}): Promise<ApprovalPage> {
    const res = await this.request('GET', '/approvals', {
      query: { tenant_id: opts.tenantId, limit: opts.limit, cursor: opts.cursor },
    });
    return (await res.json()) as ApprovalPage;
  }

  /**
   * Record an approve/deny decision; `approver` is a display label only.
   *
   * Pass the `tool_name` and `args_digest` that `listApprovals` returned under
   * `pending_approval` so the decision binds to the request the reviewer read:
   * the server answers 409 and records nothing when it does not match (the
   * error's `code` is `approval_mismatch` when the run moved on,
   * `approval_already_decided` when the request holds a decision,
   * `approval_conflict` when the checkpoint kept changing). Omitting both still
   * works but is deprecated; `result.bound` says whether the check ran.
   *
   * Sent with an `Idempotency-Key` (auto-generated unless given) and never
   * re-sent after a timeout or 5xx — retry with the same key instead.
   */
  async decideApproval(
    runId: string,
    decision: ApprovalDecisionRequest,
    opts: { idempotencyKey?: string } = {}
  ): Promise<ApprovalDecisionResult> {
    const res = await this.request('POST', '/approvals/{run_id}/decision', {
      pathParams: { run_id: runId },
      body: decision,
      idempotencyKey: opts.idempotencyKey ?? crypto.randomUUID(),
      unsafe: true,
    });
    return (await res.json()) as ApprovalDecisionResult;
  }

  /**
   * Resume a checkpointed run so the approval gate consumes the decision.
   *
   * The server runs the resumed agent loop inside this request, so the call
   * waits up to `timeoutMs` (default 660000). It carries an `Idempotency-Key`
   * and is never re-sent after a timeout or 5xx — the loop may still be
   * running; retry with the same `idempotencyKey`.
   */
  async resumeRun(
    runId: string,
    opts: { timeoutMs?: number; idempotencyKey?: string } = {}
  ): Promise<RunResumeResult> {
    const res = await this.request('POST', '/approvals/{run_id}/resume', {
      pathParams: { run_id: runId },
      idempotencyKey: opts.idempotencyKey ?? crypto.randomUUID(),
      unsafe: true,
      timeoutMs: opts.timeoutMs ?? DEFAULT_RESUME_TIMEOUT_MS,
    });
    return (await res.json()) as RunResumeResult;
  }

  // --- Webhooks ---

  /** Register an endpoint (`webhooks:write`); the signing secret is returned once. */
  async createWebhook(
    webhook: WebhookCreateRequest,
    idempotencyKey?: string
  ): Promise<WebhookCreated> {
    const res = await this.request('POST', '/webhooks', {
      body: { event_types: ['*'], ...webhook },
      idempotencyKey: idempotencyKey ?? crypto.randomUUID(),
    });
    return (await res.json()) as WebhookCreated;
  }

  /** One page of the tenant's endpoints (`webhooks:read`). */
  async listWebhooks(opts: PageOptions = {}): Promise<WebhookPage> {
    const res = await this.request('GET', '/webhooks', {
      query: { limit: opts.limit, cursor: opts.cursor },
    });
    return (await res.json()) as WebhookPage;
  }

  /** Delete an endpoint (`webhooks:write`). */
  async deleteWebhook(endpointId: string): Promise<WebhookDeleted> {
    const res = await this.request('DELETE', '/webhooks/{endpoint_id}', {
      pathParams: { endpoint_id: endpointId },
    });
    return (await res.json()) as WebhookDeleted;
  }

  /** One page of the tenant's delivery records (`webhooks:read`). */
  async listWebhookDeliveries(opts: PageOptions = {}): Promise<WebhookDeliveryPage> {
    const res = await this.request('GET', '/webhooks/deliveries', {
      query: { limit: opts.limit, cursor: opts.cursor },
    });
    return (await res.json()) as WebhookDeliveryPage;
  }

  /** Re-attempt a delivery (`webhooks:write`); keyed, never re-sent on timeout/5xx. */
  async replayWebhookDelivery(
    deliveryId: string,
    opts: { idempotencyKey?: string } = {}
  ): Promise<WebhookReplay> {
    const res = await this.request('POST', '/webhooks/deliveries/{delivery_id}/replay', {
      pathParams: { delivery_id: deliveryId },
      idempotencyKey: opts.idempotencyKey ?? crypto.randomUUID(),
      unsafe: true,
    });
    return (await res.json()) as WebhookReplay;
  }

  // --- Pagination ---

  /**
   * Yield every page of a list method, following `next_cursor`.
   *
   * @example
   * ```ts
   * for await (const page of client.iterPages((o) => client.listWebhooks(o), { limit: 50 }))
   *   for (const ep of page.endpoints) console.log(ep.id);
   * ```
   */
  iterPages<O extends PageOptions, P extends Page>(
    fetch: (opts: O) => Promise<P>,
    opts?: O
  ): AsyncGenerator<P> {
    return iterPages(fetch, opts);
  }
}
