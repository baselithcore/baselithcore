# Chat & RAG Workflow

The `baselith/core/chat/` module implements the production-ready conversational pipeline, including retrieval-augmented generation (RAG), streaming, conversation history, and plugin-extensible flow handlers.

!!! note "Two RAG paths — only one runs by default"
    The `qa_docs` intent the running app answers is served by
    `StandardRagHandler` (`baselith/core/orchestration/handlers/rag.py`) and its
    streaming twin — see
    [Orchestration › Streaming pipeline](orchestration.md#streaming-pipeline).
    The step pipeline described under [RAG Workflow](#rag-workflow)
    (`RagWorkflowHandler`, the `workflow_*` modules, the `mixins/retrieval_*`
    layers, `precheck.py`, `reranking.py` and the two answer-cache layers) is a
    **library API**: no route, startup hook or handler registration reaches it
    in the default app.

## Module Structure

```yaml
baselith/core/chat/
├── service.py              # ChatService — main entry point (DI-aware)
├── rag_workflow.py         # Native RAG pipeline (FlowHandler + step collection)
├── workflow_planner.py     # Dynamic workflow planning
├── workflow_retrieval.py   # Retrieval logic (Mixin-based)
├── workflow_response.py    # Response assembly
├── workflow_validation.py  # Guard-rail validation
├── workflows.py            # Workflow Protocols — abstract component contracts
├── guardrails.py           # Input validation and safety checks for queries
├── context.py              # Context building: sources, docs, history
├── prompt.py               # Prompt templates
├── prompt_engine.py        # PromptEngine — 4-layer prompt architecture
├── prompts/                # Prompt assets (conversation_system.md)
├── response.py             # LLM response processing/formatting helpers
├── feedback.py             # apply_feedback_boost — feedback-based score adjustment
├── reranking.py            # Cross-encoder document reranking
├── streaming.py            # Streaming response support
├── history.py              # Conversation history management
├── factory.py              # ChatService factory
├── dependencies.py         # DI container for chat
├── agent_state.py          # Typed shared loop state (AgentState)
├── precheck.py             # Pre-retrieval answer cache keys (opt-in)
└── mixins/                 # Modular retrieval behaviour (Mixin pattern)
    ├── _doc_match_index.py # Inverted index for explicit document mentions
    ├── retrieval_search.py
    ├── retrieval_scoring.py
    ├── retrieval_precheck.py
    └── retrieval_context.py
```

!!! note "Query-side embeddings"
    Retrieval embeds the user question through
    `baselith.core.nlp.roles.aencode_query`, which uses the embedder's query prompt
    (`BASELITH_EMBEDDING_QUERY_PREFIX`) when it has one. Indexed documents
    use the document prefix, and both roles get separate cache keys, so
    instruction-tuned embedding models (e5, Qwen3) are queried the way they
    were trained. See [NLP](nlp.md).

---

## ChatService

The main conversational interface. Extends `baselith.core.services.chat.ChatService` with full dependency injection.

### Basic Usage

```python
from baselith.core.chat.service import ChatService
from baselith.core.chat.dependencies import ChatDependencyConfig

# Configure and instantiate
config = ChatDependencyConfig(
    embedder_model="BAAI/bge-m3",
    reranker_model="cross-encoder/ms-marco-MiniLM-L-6-v2",
    history_max_turns=10,
)
chat = ChatService(dependency_config=config)

# Ask a question — the request is a ChatRequest, the result a ChatResponse
from baselith.core.models.chat import ChatRequest

req = ChatRequest(
    query="What is the Plugin-First architecture?",
    conversation_id="conv-123",
    tenant_id="tenant-abc",
)
response = await chat.handle_chat_async(req)
print(response.answer)
print(response.sources)  # Optional[list[dict]] of source documents
```

`response.sources` holds one dict per cited document — `source`,
`document_id`, `score`, and `title` / `chunk_index` / `page` when known (see
[Orchestration › Streaming pipeline](orchestration.md#streaming-pipeline)). A
plugin handler that still returns plain strings has each wrapped as
`{"source": s}` by the service.

A run that paused for human approval is not an answer: `response.awaiting_approval`
is `True`, `response.run_id` names the run to decide and resume, and
`response.pending_approval` carries the gated `tool_name` and `category`
(`baselith/core/services/chat/utils/pause.py`); `response.answer` is only the
pause notice. For an answer `awaiting_approval` is `False` and
`pending_approval` `None`; `run_id` is set only when the orchestrator result
names its run (a pause, or the replay of a completed stable run). See
[Orchestration › Durable approvals](orchestration.md#durable-human-in-the-loop-approvals-pause-decide-resume)
for deciding and resuming.

### Entry points

`ChatService` (in `baselith/core/services/chat/service.py`, subclassed by
`baselith/core/chat/service.py`) exposes four request-shaped entry points — all
take a single `ChatRequest`:

| Method | Returns | Use |
|--------|---------|-----|
| `handle_chat(req)` | `ChatResponse` | Synchronous, blocking |
| `handle_chat_async(req)` | `ChatResponse` (awaitable) | Async, blocking |
| `handle_chat_stream(req)` | `Iterator[str]` | Synchronous token stream |
| `handle_chat_stream_async(req)` | `AsyncIterator[str]` | Async token stream |

!!! warning "The two synchronous methods drive their own event loop"
    `handle_chat` and `handle_chat_stream` exist for scripts, notebooks and
    CLI tools — callers with no event loop of their own. Both raise
    `RuntimeError` when called from a thread that already runs one, naming the
    async method to use instead. From FastAPI, a worker, or anything else
    already inside a loop, always use the `_async` variants: the synchronous
    ones would block that loop for the whole request, and cannot run at all.

The non-streaming methods run the regex input guard before orchestration and
raise `ChatServiceError("Blocked by InputGuard: …")` on a block. They use the
same compiled `InputGuard` instance the orchestrator's guard pipeline caches
(`baselith.core.orchestration.guard_pipeline.get_input_guard`) instead of building one
per request; the orchestrator still runs its own `guard_input_async` (regex,
then the opt-in moderation and taxonomy layers), which is the only input
guard on the streaming path.

`handle_chat_async` also takes two keyword-only arguments. `run_id` names the
durable run the request is an attempt at: the orchestrator is called through
`process_with_stable_run_id`, so a retry under the same id resumes the run's
checkpoint, or returns the recorded answer of a run that already completed,
through the same output guard as the first response
(see [stable run ids](orchestration.md#stable-run-ids-for-chat-requests-and-queued-jobs)).
`POST /chat` derives it from the `Idempotency-Key` header of an authenticated
caller (anything else runs fresh under a random id), and the RQ agent-run job
from its job id. `extra_context` adds entries to
the orchestration context — the queued job uses it to register its completion
notifier. Both default to `None`: no stable id, nothing added.

`handle_chat_stream_async(req, *, run_id=None)` takes the same stable id
(`POST /chat/stream` derives it from an authenticated caller's
`Idempotency-Key`). With one, the stream is opened through
`open_stream_run` (`baselith/core/services/chat/stream_session.py`): a completed
run replays its recorded chunks, an interrupted one resumes (recorded steps
replay, the answer is regenerated), a run still streaming elsewhere raises
`CheckpointLeaseHeldError` before any chunk exists, and the returned
`ChatStream` carries the attempt's `run_id` and `mode` so the SSE layer can
honour `Last-Event-ID` (see
[durable streams](orchestration.md#durable-streams-process_stream-with-a-run-id)).
Without one the stream is still a checkpointed run when a store is configured,
under a generated `chat-…` id. No request can resume it by key, but the route
returns the id (`X-Baselith-Run-Id`), so the user who started it can
[stop it, follow it](../api/rest.md#stop-or-follow-your-own-run) or
[correct it](../api/rest.md#correct-a-run-while-it-works). It is a
`ChatStream` too (`mode="fresh"`, `run_id=None` without a store), so `sources` is
available either way. `POST /chat` names its run as well, in `run_id` and in the same
header.

`handle_chat_stream` delegates to `handle_chat_stream_async` and drains it
through `baselith.core.utils.concurrency.drain_async_iterator`, so the guardrails, the
metrics, the streaming-disabled fallback and the error stream have one
implementation rather than two that can drift.

### With Plugin Registry

```python
from baselith.core.plugins import PluginRegistry

registry = PluginRegistry()
chat = ChatService(plugin_registry=registry)
```

### Long-term memory (`CHAT_LONG_TERM_MEMORY_ENABLED`, default `false`)

The `Orchestrator` that `ChatService` builds takes an optional
`memory_manager`. It is `None` unless `CHAT_LONG_TERM_MEMORY_ENABLED=true`, in
which case the service constructs an `AgentMemory` (`baselith/core/memory/manager.py`)
with the persistent provider and the LLM summarizer the lazy `memory` resource
uses, plus the default embedder wrapped in a `LazyEmbedder` (nothing loads
until the first recall). The provider is given the same embedder instance when
it has none, so a recall encodes its query once for both tiers.

What the loop does with it:

- **Before answering** it recalls up to 5 memories relevant to the query and
  renders the working buffer as `recent_history`, both **scoped to the
  caller** (see below). Recalled memories are scanned for indirect prompt
  injection and sealed in the untrusted envelope before they reach the prompt.
- **After answering** it writes the exchange in the background as **one**
  `EPISODIC` item, `User Query: …` followed by `Agent Response: …` (the
  output-guarded answer). With a persistent provider (`MEMORY_PERSISTENCE_ENABLED`,
  the default) that is one embedding and one vector upsert into the
  `agent_memory` collection, so it outlives the process; without one it lands
  in the in-process working buffer (10 items per tenant). The item carries
  `memory_scope`, `intent` and, when the orchestration context has one,
  `conversation_id`.

**Scope.** The collection and the buffer are shared by every user of a tenant
(tenant isolation is enforced underneath and is unchanged), so each item is
owned:

| Caller | Scope key | Reads |
|---|---|---|
| Authenticated user (bound user, else the bound principal's user) | `user:<id>` | that user's items, across conversations, plus shared ones |
| No known user, request has a `conversation_id` | `conversation:<id>` | that conversation's items plus shared ones |
| Neither | none | shared items only; **nothing is written** |

"Shared" means an item with no `memory_scope`, i.e. one some other writer
stored for the whole tenant. Like the conversation history, a conversation
scope trusts the client-chosen id: two anonymous clients sending the same id
share it. The provider has no metadata filter yet, so a scoped recall asks it
for `4 × limit` candidates and drops the ones the scope does not admit; a user
whose items are all ranked below other owners' can still miss recall.

!!! note "Conversation id on the write path"
    The scope for an anonymous caller and the `conversation_id` stamped on an
    item both come from the orchestration context, which the write is handed
    as `schedule_memory_write(..., context=...)`. Where the call site passes no
    context, an authenticated caller's exchange is still written under its
    user scope (without `conversation_id`) and an anonymous caller's is not
    written.

!!! note "Subject access and erasure"
    The persisted exchanges are personal data. With `PRIVACY_ENABLED` the
    `agent_memory` collection is part of the data-subject export and erasure of
    a `user:<id>` scope (the `agent_memory` provider); a `conversation:<id>`
    scope names no person and is reached only by a tenant purge. See
    [Privacy › Built-in providers](privacy.md#built-in-providers).

Without an embedder, working-buffer recall is a whole-query substring match;
the chat memory always has one, but if the model cannot load (no `[rag]` extra
and no remote embedder) each encode fails with a warning and recall degrades
to that match. The write and the recall each cost an embedding and a store
round-trip per request, which is why the feature is opt-in. Conversation history (the last turns
replayed into the prompt) is a separate mechanism, governed by
`CHAT_MEMORY_ENABLED` and described under
[Conversation History](#conversation-history). If `AgentMemory` cannot be
constructed the service logs a warning and continues without memory rather than
failing the request.

```env
CHAT_LONG_TERM_MEMORY_ENABLED=true
```

!!! warning "Renamed from `CHAT_MEMORY_ENABLED`"
    Both settings used to be bound to `CHAT_MEMORY_ENABLED` with opposite
    defaults, and the long-term one was never read, so it could not be turned
    on. `CHAT_MEMORY_ENABLED` now only governs conversation history.

---

## RAG Workflow

!!! note "Library API — not wired by default"
    Nothing in the default app registers `RagWorkflowHandler`. Opt in from host
    code by registering it for an intent, as its docstring shows:
    `orchestrator.register_handler("rag_full", RagWorkflowHandler(service))`.
    Until then the steps below, the answer caches and the `CHAT_GUARDRAILS_*`
    keyword guard (`baselith/core/chat/guardrails.py`) do not run. What the
    default `/chat` path does instead is `StandardRagHandler`; its retrieval
    settings are under [Retrieval policy](#retrieval-policy-default-rag-handler).

The RAG pipeline is implemented natively as an **Orchestrator-compatible
`FlowHandler`** (`RagWorkflowHandler` in `baselith/core/chat/rag_workflow.py`) driving a
typed `AgentState` through explicit steps — conditional early exits
(guardrail rejection, pre-retrieval cache hit, clarification request,
answer-cache hit) and extensibility without any external graph framework.
`RagWorkflowHandler.handle` runs the `RagWorkflow` steps in this order:

```mermaid
graph TD
    A[User Query] --> B[validate_input / classify_intent]
    B -- state.done --> Z[Return]
    B --> C[load_history]
    C --> D{check_precheck_cache hit?}
    D -- Yes --> Z
    D -- No --> E[retrieve_documents]
    E -- clarification_reason --> Y[request_clarification] --> Z
    E --> F[score_documents]
    F --> G[build_context]
    G --> H{check_cache hit?}
    H -- Yes --> Z
    H -- No --> I[plan_backlog]
    I --> J[generate_answer]
    J --> K[finalize_answer]
    K --> L[Return with Sources]
```

The handler's result carries `sources` (one entry per retrieved document:
`source` — its URL or path —, `title`, `document_id` and, when ranked, its
best `score`). The assembled context goes to the output groundedness rail
under the private `_grounding_context` key, which the output guard always
removes: retrieved text never passed the PII filter, so it never reaches the
caller. A retrieval hit whose score cannot be read as a
number (`"n/a"`, `None`) is kept but ignored for ranking and the score floor.

### Backlog Planner

`baselith/core/chat/workflow_planner.py` exposes `BacklogPlanner`, which mutates an
`AgentState` in place to attach a generated backlog. It is constructed with
the owning `ChatService` and operates on the shared loop state:

```python
from baselith.core.chat.workflow_planner import BacklogPlanner

planner = BacklogPlanner(service=chat)
planner.plan_backlog(state)  # mutates state in place; returns None
```

---

## Answer caching: two layers, two freshness contracts

The `RagWorkflowHandler` pipeline (opt-in — see [RAG Workflow](#rag-workflow);
the default `qa_docs` handler has no answer cache) can serve a repeated
question from cache at **two different points**, and the difference between them is not performance but *freshness*.
Understanding which guarantee you are buying matters more than the latency
number.

```mermaid
graph TD
    A[load_history] --> P{precheck cache<br/>opt-in, no context in key}
    P -- hit --> Z[Return cached answer]
    P -- miss / disabled --> B[embed query]
    B --> C[Vector search]
    C --> D[Cross-encoder rerank]
    D --> E[Build context]
    E --> R{response cache<br/>context in key}
    R -- hit --> Z
    R -- miss --> G[LLM generation]
    G --> W[Write BOTH cache layers]
```

### Layer 1 — response cache (`CHAT_RESPONSE_CACHE_ENABLED`, default `true`)

`RetrievalContextMixin.check_cache` keys on
`(normalized_query, sha256(history_text + context))`. Because the retrieved
context is *in the key*, this cache is **self-invalidating**: reindex a
document, the context changes, the hash changes, and the stale entry becomes
unreachable. It can never serve an answer derived from a corpus that no longer
exists.

The price of that guarantee is where it sits. The key cannot be computed until
the context exists, so a hit has already paid for the vector search, the
cross-encoder rerank and the context build. **Only LLM generation is saved.**

### Layer 2 — pre-retrieval cache (`CHAT_RAG_PRECHECK_ENABLED`, default `false`)

`RetrievalPrecheckMixin.check_precheck_cache` runs immediately after
`load_history` and keys on `(normalized_query, sha256(scope + history_text))`
— **no context**. A hit ends the request before any retrieval work happens:
no query embedding, no vector search, no cross-encoder pass, no context
assembly. On a repeated question that is close to the entire non-LLM cost of
the turn.

!!! danger "This layer trades freshness for latency — read before enabling"
    Dropping the context from the key drops the corpus-change signal with it.
    A document that is reindexed, added or deleted changes **neither the query
    nor the history**, so a pre-check entry written before the change looks
    just as valid afterwards. Unlike layer 1, this cache can serve an answer
    that the current corpus would no longer produce. That window is real and
    it is the reason the feature ships off.

#### How the staleness window is bounded

Three mitigations, strongest first:

1. **Corpus version in the key.** `IndexingService.index_version` is a
   monotonic counter bumped on every registry mutation — batch flush, stale
   deletion, state reload. It is folded into the hashed scope, so an
   in-process reindex orphans *every* pre-check entry at once. This is genuine
   invalidation, not expiry. If the version cannot be read,
   `build_precheck_key` returns `None` and the probe degrades to a no-op
   rather than risking a hit it cannot validate.
2. **A separate, short TTL** — `CHAT_RAG_PRECHECK_TTL`, default **60s**
   against the response cache's 3600s. This is the *only* defense against a
   reindex performed by **another process or replica**, whose `index_version`
   this process never observes. Multi-replica deployments should treat the TTL
   as the real bound and keep it small.
3. **A separate cache namespace** — Redis prefix segment `…:rag_precheck`, or
   a distinct in-process `TTLCache`. The layer can be flushed wholesale
   (`DEL <prefix>:rag_precheck:*`) after a bulk reindex without disturbing the
   response cache.

Beyond `index_version` there is **no push-based invalidation hook** in the
codebase: nothing in `baselith/core/services/indexing/` notifies the chat caches when
documents change. For cross-process corpus mutations the short TTL is the
entire defense. Documented deliberately — do not assume a listener exists.

#### Key scope

Without a context hash, nothing else in the key is tenant-dependent, so the
scope string carries what the response cache only encoded *implicitly* through
the retrieved context:

```text
rag_precheck:v1|corpus=<index_version>|tenant=<id>|kb=<label>|rag_only=<0|1>
```

The `rag_precheck:v1` marker also guarantees the two key spaces can never
collide, and lets the scheme be revised without honouring entries written
under the old one.

!!! danger "`tenant=` comes from the authenticated context, not the request body"
    `build_precheck_key` reads `baselith.core.context.get_current_tenant_id()` — the
    tenant bound to the request by the auth/tenancy middleware. It previously
    read `ChatRequest.tenant_id`, a **client-supplied** field that normal
    callers leave unset: with the pre-check enabled, every tenant therefore
    hashed `tenant=` to the same empty string and shared one bucket, which is
    exactly the cross-tenant serve this key scope exists to prevent. Upgrade
    behaviour: entries written under the old scheme hash differently and are
    simply never read (they expire on the TTL). `ChatRequest.tenant_id` still
    exists for compatibility but no longer influences the cache key — an
    ambient tenant context is now what isolates the layer.

!!! note "The layer inherits tenant-context resolution rules"
    `get_current_tenant_id()` returns `"default"` when no tenant context is
    set, unless `STRICT_TENANT_ISOLATION=true` (the default), in which case it
    raises `TenantContextError`. Neither `build_precheck_key` nor
    `check_precheck_cache` catches that, so enabling the pre-check on a code
    path that runs *outside* a request context — a background job, a script —
    requires setting the tenant context first
    (`baselith.core.context.set_tenant_context`), exactly as the storage layer does.

#### When entries are written

Both layers are populated from the same place —
`ResponseGenerator._store_answer_in_cache` — so they can never disagree about
what the answer for a turn was. The pre-check layer additionally refuses to
store an answer whose `state.context` is empty: pinning an ungrounded
"I couldn't find anything in the documents" reply would keep serving it for
the whole TTL, including after the very document the user asked about gets
indexed.

#### Choosing

| | Response cache | Pre-retrieval cache |
| --- | --- | --- |
| Default | on | **off** |
| Saves | LLM generation | embedding + search + rerank + context + LLM |
| Corpus change | always invalidates | invalidates in-process only |
| TTL | `CHAT_RESPONSE_CACHE_TTL` (3600s) | `CHAT_RAG_PRECHECK_TTL` (60s) |
| Namespace | `…:response` | `…:rag_precheck` |

Enable layer 2 when repeated identical questions dominate traffic, the corpus
is reindexed rarely or on a predictable schedule, and answers being up to
`CHAT_RAG_PRECHECK_TTL` seconds behind the index is acceptable. Leave it off
for live-updating corpora, or anywhere a stale answer is a correctness
problem rather than a cosmetic one.

```bash
CHAT_RAG_PRECHECK_ENABLED=true
CHAT_RAG_PRECHECK_TTL=60      # seconds; the staleness window you accept
CHAT_RAG_PRECHECK_MAXSIZE=256 # in-process backend only
```

---

## Conversation History

!!! info "Across conversations"
    History belongs to one `conversation_id`. What a person says about themselves can be
    kept for the next one: see [User Memories](user-memories.md) (off by default). The
    message is read after a complete answer; a failed, abandoned or replayed one is not.

`POST /chat` and `POST /chat/stream` are stateful per `conversation_id`.
`handle_chat_async` and `handle_chat_stream_async` load the conversation's prior
turns **before** orchestration and pass them to the flow handler in the context
under `history_text` (oldest first, preceded by the rolling summary when there is
one). The default `qa_docs` handler places them in the prompt as
`Conversation so far:` ahead of the retrieved context — see
[Orchestration › Streaming pipeline](orchestration.md#streaming-pipeline).
By default retrieval runs on the question as typed, so a bare follow-up
("and the second one?") searches without its topic. `CHAT_QUERY_CONDENSATION=concat`
appends the previous user question to a short follow-up for the search only, and
`CHAT_QUERY_CONDENSATION=llm` has a model write a standalone search query for
it (one extra, small call per follow-up); see
[Retrieval policy](#retrieval-policy-default-rag-handler).

Replayed turns and retrieved documents are **data, not instructions**: both the
`qa_docs` handler and the chat workflow's `build_prompt` (`baselith/core/chat/prompt.py`)
scan them for indirect prompt injection and seal each in an untrusted envelope
(`conversation_history`, `document_retrieval`), and the prompt carries the
`RAG_CONTEXT_IS_DATA_RULE`, so a poisoned earlier turn or document cannot pass
itself off as the user's request.

The turn is recorded **after** the answer, and only a real answer: a result
carrying `error`, a run paused for approval (`awaiting_approval`, whose
`response` is the pause notice), or an empty `response`, is not stored. On the streaming route
the turn is recorded once the stream completes; a stream that raises or that the
client abandons is not recorded, so a partial answer is never replayed to the
model as something it said. A failure to load or store history is logged and the
request proceeds without it.

The storage key is `<user_id>:<conversation_id>` (`anonymous` when there is no
authenticated user), on top of the history cache's tenant namespace. Inside one
tenant, a client that reuses or guesses another user's `conversation_id` gets a
separate, empty conversation. A request without `conversation_id` is stateless.
The user is the bound user context or, where there is none, the user of the bound
[agent principal](auth.md#the-agent-principal): a queued run
([`POST /agent/async`](task-queue.md#async-agent-runs-agentasync)) carries the
principal but no user context, so it keys its history under the user who enqueued
it — the same conversation that user's `POST /chat` turns use — and never under
`anonymous`.
The helpers live in `baselith/core/services/chat/utils/conversation.py`.

History is on when `ChatDependencyConfig.history_enabled` is true; it defaults to
`CHAT_MEMORY_ENABLED` (`baselith/core/config/app.py`, default `true`), and the manager
follows the other `CHAT_MEMORY_*` settings:

| Variable | Default | Effect |
|----------|---------|--------|
| `CHAT_MEMORY_ENABLED` | `true` | Load and record conversation turns |
| `CHAT_MEMORY_MAX_TURNS` | `6` | Recent turns replayed into the prompt |
| `CHAT_HISTORY_TRIM_STEP` | `1` | Turns dropped at once when that window overflows (see [below](#conversation-history-and-the-prompt-cache)) |
| `CHAT_HISTORY_MAX_MESSAGE_CHARS` | `12000` | Longest question or answer replayed, in characters. The middle of a longer one is left out of the prompt; the stored turn stays whole. `0` replays it whole |
| `CHAT_MEMORY_TTL` | `3600.0` | Seconds a conversation stays in the history cache |
| `CHAT_MEMORY_MAX_SESSIONS` | `1024` | Conversations held by the history cache |
| `CHAT_MEMORY_SUMMARY_ENABLED` | `true` | Fold older turns into a rolling summary |
| `CHAT_MEMORY_SUMMARY_MAX_TURNS` | `8` | Turns kept in the summary |
| `CHAT_MEMORY_SUMMARY_MAX_CHARS` | `800` | Summary length cap |

The replayed history is also held to half of the request's token cap
(`ORCHESTRATOR_LOOP_MAX_TOKENS`, counted at three characters per token): the oldest turns
beyond it are left out, and the newest always fits. Without this bound a conversation
whose history alone filled the cap failed on every new turn.

**What is not recorded.** Only an answer becomes a turn. The notice of a failed run, of a
refused request or of a run paused for approval is shown to the user and left out of the
history, for a stream too: replayed, it would read to the model like something it said.

`ChatHistoryManager` (`baselith/core/services/chat/utils/history.py`) is the storage layer
underneath: async, cache-backed, and keyed by the string it is given. It exposes `load` (returns the
trimmed turns plus a formatted history/summary string) and `append_turn`:

```python
from baselith.core.services.chat.utils.history import ChatHistoryManager

history = ChatHistoryManager(
    cache,                  # CacheProtocol | None; built by the dependency factory
    max_turns=6,            # required keyword — the factory passes CHAT_MEMORY_MAX_TURNS (default 6)
    summary_enabled=False,  # opt-in rolling summary (summary_max_turns=8, summary_max_chars=800)
)

# Load prior turns for a conversation -> (turns, history_text)
turns, history_text = await history.load("conv-123")

# Append a completed turn
await history.append_turn(
    conversation_id="conv-123",
    history_turns=turns,
    user_query="Hello!",
    answer="Hi! How can I help?",
)
```

`append_turn` re-reads the stored turns and writes them back with the new one
appended. That read-modify-write runs under a per-conversation lock shared by
every manager in the process, so two concurrent requests on one conversation (a
double submit, two open tabs) both keep their turn — before, the second write
silently dropped the first. The cache protocol has no compare-and-set, so
writers on *different* workers are not serialised; a client that must never
lose a turn under that race should not fire two turns of one conversation in
parallel.

Under `CACHE_BACKEND=redis` the turns live in the `history` namespace of
`TenantScopedRedisCache`, and that namespace is built with
`early_refresh_beta=0.0`:
[probabilistic early refresh](cache.md#xfetch-probabilistic-early-refresh) is off
for it, whatever `BASELITH_CACHE_XFETCH_BETA` is set to. Early refresh treats a
still-valid entry as a miss so that one caller recomputes it ahead of the TTL.
Conversation history cannot be recomputed: an early miss made a turn answer
without the earlier turns and then overwrite the stored history with that turn
alone. With it off, a history read is a plain `GET`, which also takes two `PTTL`
commands out of every chat request: the deterministic Redis command count of a
chat turn goes from 8 to 6, and of a turn answered from the response cache from
7 to 5. The response, pre-check and rerank caches keep early refresh.

### Conversation history and the prompt cache

The window slides by default: once `CHAT_MEMORY_MAX_TURNS` turns are stored, each
new turn pushes the oldest one out, so the start of the history changes on every
request. That is invisible to the model and fatal to a provider's prompt cache,
which can only read back a prefix that is byte-identical to one it already
stored. With `CHAT_HISTORY_TRIM_STEP=N` (`ChatHistoryManager(trim_step=N)`,
default `1`, clamped to `1..CHAT_MEMORY_MAX_TURNS - 1`) an overflow drops `N`
turns at once instead of one, and the rolling summary absorbs the same `N`. The
window then oscillates between `CHAT_MEMORY_MAX_TURNS - N + 1` and
`CHAT_MEMORY_MAX_TURNS` turns (never above the maximum), and the start of the
history stays put for `N` requests in a row.

Leave it at `1` unless the answering model sits behind a prompt cache that can
use it (Anthropic: the RAG prompt marks its history prefix, see
[Prompt-cache breakpoints on the text path](services.md#prompt-cache-breakpoints-on-the-text-path)).
Without a trim step, a conversation that has filled its window never reads its
prefix back, and each request that carries a breakpoint pays the cache-write
premium on it; with `N=3` and the default window, a long conversation reads its
prefix back on two requests out of three. The setting changes how much history
the model sees on the turns after an overflow, which is why it is not on by
default.

---

## Streaming Responses

```python
# Stream tokens for real-time output — pass a ChatRequest
from baselith.core.models.chat import ChatRequest

req = ChatRequest(query="...", conversation_id="conv-123")
# handle_chat_stream_async is a coroutine that *returns* the async stream:
# await it first, then iterate.
stream = await chat.handle_chat_stream_async(req)
async for chunk in stream:
    print(chunk, end="", flush=True)
```

The `chat_request_latency{route="stream"}` histogram is observed when the
stream finishes (drained, failed or closed by the consumer), so it measures the
whole generation; a pipeline that fails before streaming records it at once.

### Citations on a stream

The chunk protocol carries text only, so the streaming RAG handler records the
cited documents on the orchestration context and `ChatStream.sources` exposes
them: after the last chunk, the same one-dict-per-document list
`ChatResponse.sources` carries (`None` when nothing was cited, and for a
replayed or paused run, which executes nothing).

```python
stream = await chat.handle_chat_stream_async(req)
async for chunk in stream:
    print(chunk, end="")
print(stream.sources)  # [{"source": "manual.pdf", "document_id": "d1", "score": 0.91}]
```

`POST /chat/stream` forwards them as one extra SSE event, `event: sources`,
sent after the last text chunk and before `event: done`
(`baselith/core/chat/stream_sources.py`). It is **opt-in per request**: send
`X-Baselith-Stream-Events: sources`. Clients released before the SDKs and the
bundled web UI learned to skip a named event they do not handle read every frame
that is not `done` or `error` as answer text, so an unannounced event would land
inside the answer of every client already deployed; a request without the header
gets the stream it always got. The current Python and TypeScript SDKs and the
web UI ignore any named event other than `done` and `error` (and send no such
header), so only a frame with no `event:` field, or `event: message`, is answer
text to them. The event is also withheld when nothing was
cited and when the stream did not end on its own (client gone, timeout, failure).
See [REST › chat streaming](../api/rest.md#post-chatstream-sse-streaming).

---

## Structured Prompt Architecture

BaselithCore implements a **4-Layer Prompt Architecture** to ensure prompts are modular, versioned, and resilient.

### The 4 Semantic Layers

| Layer | Name | Description |
| :--- | :--- | :--- |
| **Layer 1** | **Identity** | Who is the agent? (Role, personality, boundaries). |
| **Layer 2** | **Instructions** | What are the rules? (Workflow, error handling, escalation). |
| **Layer 3** | **Context** | What does it know? (Dynamic runtime data like user profile). |
| **Layer 4** | **Constraints** | How should it respond? (Output format, JSON schemas). |

### PromptEngine Usage

The `PromptEngine` handle assembly and rendering. It uses simple `{key}` substitution instead of Python's `.format()` to avoid conflicts with JSON braces.

```python
from baselith.core.chat.prompt_engine import PromptEngine, FewShotExample

# 1. Define the engine
engine = PromptEngine(
    identity="You are a senior research analyst.",
    instructions="Always search the web before answering.",
    output_constraints='Respond in JSON: {"answer": "...", "confidence": "high|low"}',
    version="1.2",
    changelog=["v1.2 - Added confidence scores", "v1.1 - Initial instructions"]
)

# 2. Add few-shot examples (Layer 2.5)
engine.with_example(FewShotExample(
    user_input="What is BaselithCore?",
    agent_output="BaselithCore is a white-label framework for building agents...",
    label="definition"
))

# 3. Render with runtime variables
system_prompt = engine.render(
    user_name="Antonio",
    context="User is exploring the core modules."
)
```

### Few-shot library bridge

`engine.with_library(library, task_type, limit=..., tags=...)` splices
examples from the task-indexed
[`FewShotLibrary`](../core-modules/personas.md) (`baselith.core.personas`) into the
few-shot layer. The library is YAML/JSON-backed — curated, version-controlled
example files editable by non-engineers — and a packaged seed ships at
`baselith/core/personas/examples/default_examples.yaml`
(`baselith.core.personas.DEFAULT_EXAMPLES_PATH`):

```python
from baselith.core.personas import DEFAULT_EXAMPLES_PATH, load_library

library = load_library(DEFAULT_EXAMPLES_PATH)
system_prompt = engine.with_library(library, "refusal").render()
```

### Registry-backed conversation prompt

The production conversation system prompt is **prompt-as-code**: the
canonical template lives in `baselith/core/chat/prompts/conversation_system.md`
(YAML front matter + body) and is served through the global
`PromptRegistry` under the name `conversation_system`. `build_prompt`
renders the `production`-labelled version on every request, emitting a
`prompt.render` span (name/version/checksum) so LLM spans are attributable
to a prompt version. Deployments override it by shipping a catalog via
`BASELITH_PROMPTS_DIR` — their versions/labels win over the packaged
default; the embedded constant remains only as a registry-unavailable
fallback.

Version 3 moves the only per-request value, `{{ current_date }}`, from the
opening sentence to the last line. Everything above it is now byte-identical
from one request (and one day) to the next, which is what provider prefix
caching keys on — OpenAI caches automatically once the shared prefix passes
1 024 tokens, so a deployment catalog that lengthens this prompt benefits
directly. Keep per-request values at the end when overriding it.

### Versioning & Audit

Every prompt managed by `PromptEngine` carries a version and a changelog. This allows for rigorous audit trails in production as prompts evolve.

```python
print(engine.version_info())
# Prompt version: 1.2
# Changelog:
# v1.2 - Added confidence scores
# v1.1 - Initial instructions
```

---

## Configuration

Key `ChatDependencyConfig` fields (`baselith/core/chat/dependencies.py`):

| Field                    | Description                                   |
| ------------------------ | --------------------------------------------- |
| `embedder_model`         | Embedding model for similarity search         |
| `reranker_model`         | Cross-encoder for reranking (runs on the dedicated inference pool — see [NLP › Where inference runs](nlp.md#where-inference-runs)). Left unset with a rerank server configured, it resolves to the served model — see [Inference services](../advanced/inference-services.md) |
| `history_enabled`        | Toggle conversation history                   |
| `history_max_turns`      | Conversation turns kept in context            |
| `response_cache_enabled` | Toggle exact-match response caching           |
| `precheck_cache_enabled` | Toggle the opt-in pre-retrieval cache (default off — see [Answer caching](#answer-caching-two-layers-two-freshness-contracts)) |
| `precheck_cache_ttl`     | Staleness window for the pre-retrieval cache, seconds |
| `summary_enabled`        | Toggle rolling history summarization          |

!!! note "Embedder and reranker are built on first use"
    `create_default_dependencies()` does not load either model. It stores a
    `LazyEmbedder` / `LazyReranker` (`baselith.core.nlp.lazy`) holding the factory and
    the model name; the model is built the first time the RAG path embeds a
    query or reranks candidates, in a worker thread rather than on the event
    loop. A plain install without the `[rag]` extra therefore boots and serves
    non-RAG chat; only the first RAG request fails, with the "install
    `baselith-core[rag]`" error.

`rerank_hits` scores candidates through `baselith.core.nlp.rerank.score_pairs` rather
than `predict` directly, so the cross-encoder runs with a batch size suited to
its device (8 off CUDA, 32 on CUDA) — see
[NLP › Loading models off the event loop](nlp.md#loading-models-off-the-event-loop).

!!! note "Candidate / top-k counts"
    `INITIAL_SEARCH_K` (`40`) and `FINAL_TOP_K` (`6`) are class-level
    constants on `ChatService`, not `ChatDependencyConfig` fields.

!!! info "How many chunks the default RAG prompt carries"
    The default `qa_docs` handler (`StandardRagHandler`) never puts more than
    `CHAT_FINAL_TOP_K` (default `5`) retrieved chunks in the prompt, with or
    without `CHAT_ENABLE_RERANKING`. It used to ask the store for
    `CHAT_INITIAL_SEARCH_K` (20) chunks when re-ranking was off and send all of
    them: four times the retrieved context for the same answer, about 4,000 more
    input tokens per turn. With re-ranking on, the vector store still widens its
    own candidate pool (`max(k * 3, 20)`) before narrowing back to `k`;
    `CHAT_INITIAL_SEARCH_K` is therefore not read by this handler — nor by anything
    else in the runtime: the setting is deprecated and has no effect (the opt-in
    `RagWorkflowHandler` pipeline sizes its sweep with the `ChatService.INITIAL_SEARCH_K`
    class constant).

### Retrieval policy (default RAG handler) {#retrieval-policy-default-rag-handler}

Three `ChatConfig` settings (`baselith/core/config/chat.py`) tune what the default
`qa_docs` handler searches for and keeps. Both behaviours are **off by default**;
enable them together:

| Variable | Default | Effect |
| --- | --- | --- |
| `CHAT_QUERY_CONDENSATION` | `off` | `concat`: a short follow-up is searched together with the previous user question. `llm`: a model rewrites it into a standalone search query (one small call; on any failure the question is searched as typed). |
| `CHAT_QUERY_CONDENSATION_MAX_WORDS` | `12` | Longer questions are treated as standalone. |
| `CHAT_QUERY_CONDENSATION_MODEL` | empty | Model for the `llm` rewrite; empty is the deployment default. |
| `CHAT_QUERY_CONDENSATION_TIMEOUT_SECONDS` | `5.0` | Time the `llm` rewrite may take before the question is searched as typed. |
| `CHAT_MIN_RELEVANCE_SCORE` | `0.0` | Drop retrieved chunks scoring below this (`0.0`-`1.0`); `0.0` is off. |

```bash
CHAT_QUERY_CONDENSATION=concat
CHAT_MIN_RELEVANCE_SCORE=0.35   # calibrate for YOUR re-ranker, see below
```

The floor compares the score the vector store returns: the re-ranker's when
`CHAT_ENABLE_RERANKING` is on and the model answered, the vector similarity
otherwise. A value that suits one is wrong for the other, so measure it with
`python scripts/run_retrieval_evals.py --embedder real --sweep 0.2,0.3,0.4`.
When no chunk reaches the floor the handler answers with its fixed "no relevant
documents" reply and does not call the model. **A floor without condensation
hurts follow-ups**: the bare question (`and the second one?`) scores low against
everything and is answered "not found". Details, limits and the exact search
text are in [Orchestration](orchestration.md#retrieval-policy-relevance-floor-and-query-condensation);
the logic is covered by the [retrieval eval gate](evaluation.md#retrieval-eval-gate),
which does not measure the quality of any real embedding model.

!!! tip "Plugin Extension"
    Register custom `FlowHandler`s in your plugin to intercept or augment the RAG pipeline at specific graph nodes without modifying core code.

---

## AgentState — loop instrumentation

`baselith/core/chat/agent_state.py` exposes `AgentState`, the shared dataclass
passed between chat steps. In addition to the request, history, hits,
and answer fields, the state carries explicit loop instrumentation so
handlers can record what the agent did without changing call sites.

| Field | Type | Purpose |
|-------|------|---------|
| `iteration_count` | `int` | Number of agentic loop steps so far |
| `retry_count` | `int` | Self-correction retries within the loop |
| `cost_usd` | `float` | Accumulated estimated LLM cost for this request |
| `scratchpad_ref` | `str \| None` | Optional thread id binding to a `Scratchpad` |
| `trajectory` | `list[ToolCall]` | Ordered record of every tool invocation |
| `trajectory_dropped` | `int` | Count of oldest `trajectory` entries pruned by the sliding window |
| `logs_dropped` | `int` | Count of oldest `logs` entries pruned by the sliding window |

The companion method `state.record_tool_call(call)` appends a typed
`ToolCall` to `trajectory`. Trajectory-aware evaluation
(see [Evaluation](evaluation.md)) consumes this list to score runs
against `TrajectoryCase` specifications.

### Sliding-window pruning

To prevent unbounded memory growth on long-running sessions, both
`trajectory` and `logs` are capped with class-level constants and pruned
in place on append:

| Constant | Default | Effect |
|----------|---------|--------|
| `AgentState.MAX_TRAJECTORY_ENTRIES` | `200` | Oldest tool calls are dropped once the cap is exceeded |
| `AgentState.MAX_LOG_ENTRIES` | `500` | Oldest log lines are dropped once the cap is exceeded |

Override at process start (e.g. in a startup hook) for workloads that
need a wider history; the dropped-counter fields make truncation
observable to evaluators and dashboards.

### Example

```python
from baselith.core.chat.agent_state import AgentState

state = AgentState(request=req)
state.iteration_count += 1
state.cost_usd += estimate_cost(model_id, input_tokens, output_tokens)
state.record_tool_call({"name": "search", "args": {"q": q}, "ok": True})
```

### Models layer — portability primitives

The same dataclass cooperates with three companion primitives in
`baselith/core/models/`:

| Module | Purpose |
|--------|---------|
| [`pricing.py`](https://github.com/baselithcore/baselithcore/blob/main/baselith/core/models/pricing.py) | Provider pricing table + `estimate_cost(model_id, in, out)` |
| [`routing.py`](https://github.com/baselithcore/baselithcore/blob/main/baselith/core/models/routing.py) | `ModelRouter` selects the right model by `TaskCategory` + `Complexity` |
| [`fallback.py`](https://github.com/baselithcore/baselithcore/blob/main/baselith/core/models/fallback.py) | `FallbackChain` retries against secondary providers with circuit-breaker skip |

```python
from baselith.core.models.routing import ModelRouter, TaskCategory, Complexity
from baselith.core.models.pricing import estimate_cost

decision = ModelRouter().select(
    TaskCategory.EXECUTION, complexity=Complexity.COMPLEX
)
# decision.model_id, decision.rule, decision.category, decision.complexity
state.cost_usd += estimate_cost(decision.model_id, 1_200, 800)
```
