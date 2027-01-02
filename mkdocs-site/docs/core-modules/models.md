---
title: Domain Models & Portability Primitives
description: Chat/domain Pydantic models, pricing, routing, and fallback
---

The `baselith/core/models` module holds the framework's domain Pydantic models (chat and
document/search types) plus the **provider-portability primitives**: a pricing
table, a cost-aware model router, and a provider fallback chain. These
primitives are provider-agnostic, so swapping LLM vendors does not touch
business logic.

## Overview

```text
baselith/core/models/
├── __init__.py    # Re-exports domain models
├── chat.py        # ChatRequest, ChatResponse, FeedbackRequest, FeedbackDocumentReference
├── domain.py      # Document, SearchResult
├── pricing.py     # ModelPrice, DEFAULT_PRICING, get_price, estimate_cost
├── routing.py     # ModelRouter, RoutingPolicy, TaskCategory, Complexity, RoutingDecision
├── routing_stats.py # RoutingScoreboard, LearnedModelRouter, RouteStats
├── stage_time.py  # How a chain's time is divided among its stages
└── fallback.py    # FallbackChain, Provider, FallbackOutcome, AllProvidersFailedError
```

The package `__init__` re-exports the domain models:

```python
from baselith.core.models import (
    ChatRequest, ChatResponse,
    FeedbackRequest, FeedbackDocumentReference,
    Document, SearchResult,
)
```

The portability primitives are imported from their submodules
(`baselith.core.models.pricing`, `baselith.core.models.routing`, `baselith.core.models.fallback`).

---

## Chat models

`baselith/core/models/chat.py`.

### `ChatRequest`

Input to the agent. Rejects unknown fields (`extra="forbid"`).

| Field | Type | Notes |
| ----- | ---- | ----- |
| `query` | `str` | Required, 1–8000 chars |
| `conversation_id` | `str \| None` | Conversation/session id, ≤ `MAX_ID_LENGTH` (128) chars |
| `stream` | `bool \| None` | Compatibility flag; use `/chat/stream` |
| `rag_only` | `bool` | Restrict to retrieval-only answers |
| `kb_label` | `str \| None` | Knowledge-base label filter, ≤ 128 chars |
| `tenant_id` | `str \| None` | Tenant override, ≤ 128 chars |
| `max_response_tokens` | `int \| None` | Upper bound, 1–16000 |

### `ChatResponse`

Agent output (`extra="allow"`): `answer` (str), optional `metadata`, `sources`
(list of dicts), and `conversation_id`.

### `FeedbackRequest`

Feedback on a generated answer (`extra="ignore"` — unexpected keys are
dropped rather than persisted):
`query` (1–8000), `answer` (1–32000), `feedback` (`positive`|`negative`),
optional `conversation_id` (≤ 128), `sources`, and `comment`.

`sources` holds at most `MAX_FEEDBACK_SOURCES` (50) references, and each is held
to per-field limits: `document_id` / `origin` ≤ `MAX_SOURCE_ID_CHARS` (256),
`title` ≤ `MAX_SOURCE_TITLE_CHARS` (512), `path` / `url` and any other text
field ≤ `MAX_SOURCE_LOCATOR_CHARS` (2048). A reference sent as a plain object
(the RAG path's `source` key, for one) is checked by `bound_source_item` against
the same table, plus at most `MAX_SOURCE_KEYS` (32) fields with names of at most
`MAX_SOURCE_KEY_CHARS` (128), so the free-form branch of the union is not a way
around them. A nested value counts by its JSON length.

`MAX_ID_LENGTH` (128) is the shared bound on caller-supplied identifiers; the
API routers reuse it for the async-run `conversation_id`, the tenant-creation
`id` and the `/approvals` `tenant_id` filter.

### `FeedbackDocumentReference`

A source reference cited in an answer (`extra="forbid"`): `document_id`,
`title`, `path`, `url`, `origin`, `source_type` (`path`|`url`), and `score`,
with the length limits listed under `FeedbackRequest`.

---

## Domain models

`baselith/core/models/domain.py`.

### `Document`

A document in the system (`extra="allow"`): `content` (str), `id` (str,
defaults empty), `metadata` (dict), and optional `vector` (list of floats). A
model validator backfills `id` from `metadata["id"]` when `id` is empty.

### `SearchResult`

A vector-store hit (`extra="ignore"`): `document` (a `Document`) and `score`
(float).

---

## Pricing

`baselith/core/models/pricing.py` — an LLM pricing table for cost-aware decisions.
Prices are USD per 1M tokens, kept as a data table so a refresh is a single PR.

### `ModelPrice`

Frozen dataclass. Rates are USD per 1M tokens:

| Field | Default | Meaning |
|---|---|---|
| `input_usd_per_million` | — | Standard (non-cached) input rate |
| `output_usd_per_million` | — | Output rate |
| `cache_read_usd_per_million` | `None` → `0.1 ×` input | Tokens served from a prompt-cache hit |
| `cache_write_usd_per_million` | `None` → `1.25 ×` input | Tokens newly written into the prompt cache |
| `batch_multiplier` | `0.5` | Applied to the **whole** estimate (input, output and both cache tiers) when a call is priced via the Message Batches API |
| `long_prompt_threshold_tokens` | `None` | A prompt longer than this (fresh input plus cache reads plus cache writes) is priced with `long_prompt_price` |
| `long_prompt_price` | `None` | The second rate card for a prompt over the threshold; the fields above stay the up-to-threshold card |

The two derived defaults are exposed as `effective_cache_read_usd_per_million` /
`effective_cache_write_usd_per_million`, so a model that does not publish its own
cache rates still prices correctly.

A row may also **override** a derivation by naming the rate, and one in
`DEFAULT_PRICING` does: `claude-fable-5-1` carries
`cache_read_usd_per_million=0.25` against a `$10` input rate — `0.025 ×`, not
the derived `0.1 ×`. The derivation is wrong there, and it billed **four
times** the published rate, on the term that dominates an agent loop (whose
prefix is cached by design) and on the number the tenant budget gate aborts
against. Several rows now name their own cache-read rate:

| Row | Input / output (USD per 1M) | Cache read |
|---|---|---|
| `claude-opus-5-5`, `claude-opus-5-6` | 4 / 20 | 0.20 (`0.05 ×`) |
| `claude-fable-5-2`, `claude-mythos-5-2` | 8 / 40 | 0.20 (`0.025 ×`) |
| `claude-fable-5-1`, `claude-mythos-5-1` | 10 / 50 | 0.25 (`0.025 ×`) |
| `claude-sonnet-5-5`, `claude-sonnet-5-6` | 2 / 10 | 0.10 (`0.05 ×`) |

Cache writes keep the derived `1.25 ×` input (5-minute cache) and batch the
`0.5 ×` multiplier on every row.

A model missing from the table is priced at `UNKNOWN_PRICE`, deliberately
high, so a tenant budget gate aborts an agent loop on it rather than under-charging.
`gpt-6-luna` ($0.10 input / $0.50 output / $0.01 cached input) was added for
that reason, and so was `claude-sonnet-5-5` (2 USD input and 10 USD output per
million tokens, cache reads at 0.10 USD). Unlisted, the cache write of about
40k tokens in the first model call of an assistant turn was billed at roughly
5 USD and aborted every turn against the 0.50 USD per-run budget. Before you
point a deployment at a newer model id, check that `is_priced(model_id)` is
true. The capability table in `services/llm/model_capabilities.py` needs the
same row: a longer id such as `claude-sonnet-5-5` otherwise inherits the
settings of its shorter `claude-sonnet-5` prefix, including a forced
`tool_choice` that the newer model rejects.

Rows are keyed by the bare first-party id, and a decorated spelling of the
same model prices as that row. `get_price` strips a vendor prefix the same way
the capability table does (the two share `normalise_model_id`), so Bedrock's
`us.anthropic.claude-opus-5-v1:0` and `anthropic.claude-sonnet-5-5-v1:0`
resolve to their rows instead of `UNKNOWN_PRICE`, and so does the Gemini API's
resource spelling (`models/gemini-3.8-flash`). After the row id it accepts
only a release date (`-20251001`, or Vertex's `@20251001`) and a Bedrock
version (`-v1:0`). A further version segment is a different model:
`claude-sonnet-5-7` does not price as `claude-sonnet-5` and stays unpriced
until it has a row. The rows are first-party list prices, and a partner
platform (Bedrock, Vertex) can bill differently. To use its rates, pass a
`table=` with a row for the decorated id; an exact key always wins.

A row can carry a second rate card chosen by prompt length. `claude-haiku-5-5`
bills 0.10 USD input and 0.50 USD output per million tokens for a prompt of up
to 100,000 tokens, and 0.50 USD and 2.50 USD for the whole request when the
prompt is longer. The prompt length counts cache reads and cache writes too, so
a mostly cached prompt is still a long one, and a prompt of exactly 100,000
tokens still bills the cheap card. A reader that shows one flat rate, such as a
price list, shows the cheap card; `estimate` and `estimate_cost` apply the tier.

**OpenAI rows.** The table prices the OpenAI text models at their Standard-tier
list rates (USD per 1M tokens), read from OpenAI's pricing page on 2026-12-22 by
two independent readers that agreed on every row. A request over 272,000 input
tokens (cached input counted) bills the whole request, output included, on the
Long card; the families that publish none have a single card.

| Row | Input / output | Cache read | Long card (over 272,000) |
|---|---|---|---|
| `gpt-6.3-astra`, `gpt-6.2-astra` | 8 / 40 | 0.40 | 16 / 60, cache 0.80 |
| `gpt-6-astra` | 10 / 50 | 1.00 | 20 / 75, cache 2.00 |
| `gpt-6.2-sol`, `gpt-6.1-sol` | 2 / 10 | 0.10 | 4 / 15, cache 0.20 |
| `gpt-6-sol` | 2 / 10 | 0.20 | 4 / 15, cache 0.40 |
| `gpt-6.1-terra` | 1 / 5 | 0.05 | 2 / 7.50, cache 0.10 |
| `gpt-6-luna` | 0.10 / 0.50 | 0.01 | 0.20 / 0.75, cache 0.02 |
| `gpt-5.6-sol`, `gpt-5.5` | 5 / 30 | 0.50 | 10 / 45, cache 1.00 |
| `gpt-5.6-terra` | 2 / 12 | 0.20 | 4 / 18, cache 0.40 |
| `gpt-5.6-luna` | 0.20 / 1.20 | 0.02 | 0.40 / 1.80, cache 0.04 |
| `gpt-5.4` | 2.50 / 15 | 0.25 | 5 / 22.50, cache 0.50 |
| `gpt-5.5-pro`, `gpt-5.4-pro` | 30 / 180 | derived | 60 / 270 |
| `gpt-5.4-mini` | 0.75 / 4.50 | 0.075 | none |
| `gpt-5.4-nano` | 0.20 / 1.25 | 0.02 | none |
| `gpt-5.2` | 1.75 / 14 | 0.175 | none |
| `gpt-5.2-pro` | 21 / 168 | derived | none |
| `gpt-5.1` | 1.25 / 10 | 0.125 | none |
| `gpt-4.1` | 2 / 8 | 0.50 | none |
| `gpt-4.1-mini` | 0.40 / 1.60 | 0.10 | none |
| `gpt-4o` | 2.50 / 10 | 1.25 | none |
| `gpt-4o-mini` | 0.15 / 0.60 | 0.075 | none |

The cache-read rate is not a tenth of input on every row, which is why each row
names it: `gpt-4o` and `gpt-4o-mini` charge half the input rate and `gpt-4.1` a
quarter, where the derived default under-charged the cached part of a prompt
five- and 2.5-fold. The pro models show a dash for the cached-input rate on the
vendor's page and keep the derived default. What is not modelled errs low: Fast
and Ultrafast processing are dearer, and regional processing adds 10%; cache
writes keep the derived `1.25 ×`, which no OpenAI provider path reports. Batch
and Flex are half price on both cards, the default `0.5 ×` multiplier.
`gpt-5` is not on the current list; its older row stays, on the dear side,
until an operator shows the id is retired. The cyber, law, healthcare and
rosalind configs, `chat-latest` and fine-tuned snapshots have no row, and an
`ft:` id never prices from its base model. OpenAI's dated ids are exact rows,
not a suffix rule: `gpt-4o-2024-08-06`, `gpt-4o-mini-2024-07-18`,
`gpt-4.1-2025-04-14` and `gpt-4.1-mini-2025-04-14`, the four the vendor's
fine-tuning list names, bill at their alias's card, and any other dated id
(`gpt-4o-2024-11-20`, `gpt-5.5-2026-04-23`) stays unpriced until it has a row.
Snapshots of one family have been priced apart (`gpt-4o-2024-05-13` charged
twice the input rate of `gpt-4o-2024-08-06`), so pricing any dated id as its
alias could under-estimate where a budget gate cannot see it.

**OpenAI embedding and image rows.** `text-embedding-3-small`, `text-embedding-3-large`
and `text-embedding-ada-002` have an input rate only. The `gpt-image-*` rows carry
the text-input, cached and image-output rates: an image given as *input* to an edit
costs more than text and would be under-estimated, which `generate_image` never sends.

**Gemini rows.** The table prices the current Gemini text models at their
Standard-tier list rates (USD per 1M tokens; the output rate already includes
thinking tokens), read from Google's pricing page on 2026-12-20 and read again
on 2026-12-22, when every row agreed:

| Row | Input / output | Cache read |
|---|---|---|
| `gemini-4-carbon` | 4 / 20 | 0.20 (`0.05 ×`) |
| `gemini-4-neon` | 3 / 15 | 0.15 (`0.05 ×`) |
| `gemini-4-hydrogen`, `gemini-helium` | 1.50 / 7.50 | 0.075 (`0.05 ×`) |
| `gemini-3.8-flash`, `gemini-3.6-flash` | 1.50 / 7.50 | 0.15 |
| `gemini-3.5-flash-lite` | 0.30 / 2.50 | 0.03 |
| `gemini-3.1-flash-lite` | 0.25 / 1.50 | 0.025 |
| `gemini-3.1-pro-preview`, `gemini-3.1-pro-preview-customtools` | 2 / 12 up to 200,000 prompt tokens, 4 / 18 over | 0.20, then 0.40 |
| `gemini-3-flash-preview` | 0.50 / 3 | 0.05 |
| `gemini-2.5-flash-lite` | 0.10 / 0.40 | 0.01 |

Every Gemini row names its cache-read rate. `gemini-3.1-pro-preview` is the
second row with a long-prompt band (the whole request moves to the dearer card
above 200,000 prompt tokens, cache reads counted). A few caveats are part of the
rows, not hidden in them:

- `gemini-3.8-flash` and `gemini-3.6-flash` are half price through 2026-12-31
  (0.75 / 3.75). The rows carry the standing rate from 2027-01-01, so the last
  days of 2026 are over-estimated, which is the safe side of a budget gate.
- `gemini-3.1-flash-lite`, `gemini-3-flash-preview` and `gemini-2.5-flash-lite`
  bill audio input higher. The rows carry the text, image and video rate, and
  audio prompt tokens are not reported apart, so an audio-heavy prompt is
  under-estimated.
- Priority-tier rates are dearer and Batch and Flex half; only Standard is
  priced, with the default `0.5 ×` batch multiplier. A Gemini call reports no
  cache-write bucket, so the cache-write rate is never used.
- `gemini-2.5-pro` and `gemini-2.5-flash` were shut down on 2026-12-01. Google
  still answers them, routed to `gemini-3.8-flash` and `gemini-3.5-flash-lite`
  at those models' rates, so the two ids now carry those rates (they used to
  carry the 2.5 list prices). `gemini-4-argon` was shut down on 2026-12-15 and
  is routed to `gemini-4-carbon` at its rates, so it carries them too. Retired
  ids whose page states no routed rate (`gemini-2.0-*`, `gemini-3.7-flash`,
  `gemini-3.5-flash`) have no row.

An id with no row is not guessed from a neighbour: `gemini-2.0-flash`,
`gemini-3.1-flash-lite-preview` and `gemini-3.8-flash-tts` are all unpriced, and
bill at `UNKNOWN_PRICE` under the default unknown-model policy
(`BASELITH_UNKNOWN_MODEL_COST_POLICY`: `charge`, `zero` or `reject`), with a
once-per-id `unknown_model_cost` warning whatever the policy. Check
`is_priced(model_id)` before pointing a deployment at a new Gemini id; the
Gemini provider reports thinking and cached tokens in the buckets these rates
price (see [Services](services.md)).

`claude-mythos-5-1` used the derived `0.1 ×` rate until its cache-read price
was published ($0.25, verified against the 2026-11-03 table). When a rate is
unknown, the derivation is the safe direction to be wrong in: over-charging
closes a budget early, which an operator sees and can raise, while
under-charging overspends a cap silently.

`estimate(prompt_tokens, completion_tokens, *, cache_read_tokens=0,
cache_write_tokens=0, batch=False) -> float`. A negative token count raises
`ValueError`.

### Table & helpers

- `DEFAULT_PRICING` — a snapshot mapping common model ids to `ModelPrice`
  (Anthropic, OpenAI, Google, and zero-cost local models). Treat it as a
  default. There is no configuration hook yet: the framework's own call
  sites read it, and your own code can pass `table=` to `estimate_cost` or
  `get_price` to price with negotiated rates.
- `PRICING_AS_OF` — the date of the most recent vendor price table that
  `DEFAULT_PRICING` was checked against (ISO string, currently `2026-12-22`).
  Display this in dashboards/reports instead of hand-syncing a copy. It is
  **not** a re-verification of every row. The 2026-12-22 pass re-read the
  Google rows and the OpenAI Standard text list; `claude-opus-5-6` and
  `claude-sonnet-5-6` were read on 2026-12-23. The 2026-11-03 pass covered
  `claude-opus-5-5`, `claude-fable-5-2`, `claude-mythos-5-2`, the
  `claude-mythos-5-1` cache-read rate, `claude-sonnet-5-5` and
  `claude-haiku-5-5`. The other Anthropic rows were last verified on
  2026-09-13, and `gpt-5` is covered by no pass. The comment beside the constant in
  `pricing.py` lists the coverage of each pass.
- `known_context_window(model_id)` (`baselith.core.models.context_windows`) — the context
  window the vendor publishes, in tokens, or `None` for a model the table does not
  list. Ids resolve as the pricing rows do. Nothing is assumed for a new model.
- `UNKNOWN_PRICE` — a deliberately high fallback so missing entries are visible.
- `UNKNOWN_EMBEDDING_PRICE` — the same fallback for an embedding model: the dearest
  embedding row, because `UNKNOWN_PRICE` is about a thousand times what embeddings cost.
- `LOCAL_PROVIDERS` / `LOCAL_PRICE` / `qualified_model_id(provider, model)` —
  self-hosted inference is capacity-bound, not price-bound, so any
  `ollama/<model>` or `vllm/<model>` id prices at **zero without needing a
  table row**. This is
  not cosmetic: a bare local tag has no row, so it used to be priced through
  the unknown-model policy at `UNKNOWN_PRICE`'s punitive 100 $/M — money that
  was never spent, and enough to abort a budgeted run. Call
  `qualified_model_id` before costing a turn; it namespaces a model by its
  provider when that provider is local, and is idempotent. A local endpoint
  that fronts a paid model can still be priced with an explicit row for the
  qualified id, which wins.
- `is_priced(model_id, *, table=DEFAULT_PRICING)` — whether a lookup is backed
  by a real rate (a row, or a local model's known zero). What is left is a
  hosted model with no row, which is the case the unknown-model policy and its
  warning exist for.
- `get_price(model_id, *, table=DEFAULT_PRICING)` — an exact table row, else
  the row a decorated id names (see above), else `LOCAL_PRICE` for a local id,
  else `UNKNOWN_PRICE`. `is_priced` resolves the same way.
- `normalise_model_id(model)` — lowercases an id and strips any vendor prefix
  before `claude-`; shared with the capability table.
- `estimate_cost(model_id, input_tokens, output_tokens, *, cache_read_tokens=0,
  cache_write_tokens=0, batch=False, table=...)` — one-call USD estimate.

```python
from baselith.core.models.pricing import estimate_cost

usd = estimate_cost("claude-sonnet-5", 1200, 400)

# Forward the service layer's Usage fields straight through
usd = estimate_cost(
    "claude-sonnet-5",
    usage.input_tokens,
    usage.output_tokens,
    cache_read_tokens=usage.cache_read_tokens,
    cache_write_tokens=usage.cache_write_tokens,
)
```

!!! warning "`estimate_cost`'s first two parameters were renamed"
    They are now `input_tokens` / `output_tokens` (they were
    `prompt_tokens` / `completion_tokens`), matching the `Usage` fields the LLM
    service layer produces. **Positional callers are unaffected; keyword callers
    are not** — `estimate_cost(model, prompt_tokens=..., completion_tokens=...)`
    now raises `TypeError`. `ModelPrice.estimate` keeps the older parameter
    names.

---

## Model routing

`baselith/core/models/routing.py` — picks a model that fits the task instead of always
using the flagship. Policy-driven and provider-agnostic.

### Concepts

- **`TaskCategory`**: `PLANNING`, `REASONING`, `EXECUTION`, `CLASSIFICATION`,
  `SUMMARIZATION`, `EMBEDDING`.
- **`Complexity`**: `SIMPLE`, `MEDIUM`, `COMPLEX` — breaks ties within a
  category.
- **`RoutingDecision`** (frozen): the chosen `model_id` plus rationale (`rule`,
  `category`, `complexity`).
- **`RoutingPolicy`**: maps categories to a `primary` model and optional
  `complexity_upgrade` overrides; `select()` applies an upgrade if present,
  otherwise the primary. Defaults are production-safe (planning/reasoning →
  flagship; execution → mid; classification/summarization → small).
- **`ModelRouter`**: a thin facade over a `RoutingPolicy`.

```python
from baselith.core.models.routing import ModelRouter, TaskCategory, Complexity

router = ModelRouter()
decision = router.select(TaskCategory.EXECUTION, Complexity.COMPLEX)
print(decision.model_id, decision.rule)  # upgraded model, "complexity_upgrade"
```

### Learned routing (opt-in)

A static table encodes what someone believed at design time; production
traffic knows better. `baselith/core/models/routing_stats.py` turns the table into a
scoreboard fed by observed outcomes.

```python
from baselith.core.models.routing import TaskCategory
from baselith.core.models.routing_stats import LearnedModelRouter, RoutingScoreboard

board = RoutingScoreboard(min_samples=20, margin=0.05)
board.record(TaskCategory.SUMMARIZATION, "claude-haiku-4-5",
             success=True, cost_usd=0.0004, latency_ms=310)

router = LearnedModelRouter(scoreboard=board)
decision = router.select(TaskCategory.SUMMARIZATION)
decision.rule  # "primary" | "complexity_upgrade" | "learned_override"
```

Three guards keep the scoreboard from being worse than the static default:

- **Minimum samples** — one lucky run cannot get an architecture review
  downgraded to a small model.
- **Margin** — a challenger must beat the incumbent by a real gap, not by
  measurement noise.
- **Allowed set** — the scoreboard may only prefer a model the policy already
  lists, so it can never route to something the deployment never vetted.

Every override is reported as `rule="learned_override"`: an audit can always
tell a policy decision from a learned one. Without a scoreboard,
`LearnedModelRouter` behaves exactly like `ModelRouter`.

The router also writes the change to the
[audit trail](audit-trail.md#self-modification-self_modify) when its decision
for a situation (category, static pick, cost guard) changes: a new override or
a switch to another challenger is `self_modify.apply`
(`action="routing.override"`), the scoreboard giving a category back to the
static policy is `self_modify.rollback` (`action="routing.override_revert"`).
The record carries the model before and after, both models' evidence and the
actor `system:routing_scoreboard`. Repeating the decision in force and
recording an outcome write nothing, and an audit failure never changes the
routing decision. The router remembers the last decision of its most recent 512
situations to tell a change from a repeat; a situation forgotten after 512 others
may write its `apply` again.

!!! warning
    The scoreboard trusts whatever `success` flag it is handed. A lenient
    verifier produces a lenient routing table — define the acceptance
    criterion with the same rigor as an eval case.

### Runtime wiring

The router is wired into `LLMService` via `baselith.core.services.llm.model_routing`:
enable with `LLM_ROUTING_ENABLED=true` and (optionally) override the policy
with `LLM_ROUTING_POLICY` — a JSON object mapping category values to model ids
(e.g. `{"planning": "gpt-4o", "classification": "gpt-4o-mini"}`);
`LLM_ROUTING_MAX_COST_PER_1K_USD` (unset by default) is forwarded as the
`max_cost_per_1k_usd` budget hint of `ModelRouter.select()`. Callers pass
`task_category="classification"` (etc.) to `generate_response()`/`generate()`;
model precedence is **pinned > per-call > routed > config default**. See
[LLM service](services.md) for details.

---

## Fallback chain

`baselith/core/models/fallback.py` — try a primary provider, then secondaries on
failure. Provider-agnostic and composable with circuit breakers.

### Concepts

- **`Provider`** (frozen, generic): a `name`, an async-or-sync `call`, and an
  optional `is_open` breaker check.
- **`ProviderAttempt`** (frozen): per-attempt record (`provider`, `succeeded`,
  `error`, `skipped`).
- **`FallbackOutcome`** (frozen, generic): the successful `result`, the winning
  `provider`, and the full `attempts` trail.
- **`AllProvidersFailedError`**: raised when every provider failed/was skipped;
  carries `.attempts`.
- **`FallbackChain`**: ordered list of providers; requires at least one and
  rejects duplicate names. Accepts `fatal_exceptions` — exception types that
  re-raise immediately instead of falling through (used for budget/deadline
  errors, where a second provider would double-spend, not recover) — plus two
  independent latency bounds, `stage_timeout_seconds` and
  `total_timeout_seconds`.

`FallbackChain.run(*args, **kwargs)` iterates providers, skipping any whose
breaker reports open, awaiting sync or async calls transparently, and returns
the first success as a `FallbackOutcome`.

```python
from baselith.core.models.fallback import FallbackChain, Provider

chain = FallbackChain(
    [
        Provider(name="anthropic", call=call_anthropic, is_open=breaker.is_open),
        Provider(name="openai", call=call_openai),
        Provider(name="local", call=call_ollama),
    ],
    stage_timeout_seconds=30.0,   # per stage; Provider.timeout_seconds overrides
    total_timeout_seconds=60.0,   # wall-clock for the whole chain
)

outcome = await chain.run(prompt="…")
print(outcome.provider, len(outcome.attempts))
```

### Stage and chain timeouts

| Argument | Scope | Effect when exceeded |
| -------- | ----- | -------------------- |
| `stage_timeout_seconds` | One stage (a `Provider.timeout_seconds` wins over it) | That stage becomes a failed attempt; the chain moves on |
| `share_timeout_seconds` | The stages that have no limit of their own | The same: each gets a share of this time |
| `total_timeout_seconds` | The whole `run()`, measured on `time.monotonic()` | Remaining stages are **skipped**, recorded as `skipped=True` with `error="chain_deadline_exceeded"` |

All default to `None` (unbounded). When a total budget is set, each stage's
effective timeout is `min(stage_timeout, time remaining)` — so no single stage
can outlive the chain — and a stage reached with zero budget left is never
started at all.

A total budget alone lets the first stage spend all of it: a provider that hangs
then leaves nothing for the healthy one behind it. `share_timeout_seconds` divides
the time among the stages that can still answer (`baselith.core.models.stage_time`).
A stage gets an equal part of the time left, at least 30 seconds and never more than
half while another stage can follow. The last stage gets everything. A stage whose
breaker is open takes no share.

| Budget | Stages | First stage | Second, when the first used its share | Third |
| ------ | ------ | ----------- | ------------------------------------- | ----- |
| 120 s | 2 | 60 s | 60 s | |
| 120 s | 3 | 40 s | 40 s | 40 s |
| 120 s | 5 | 30 s | 30 s | 30 s (then 15 s, 15 s) |
| 40 s | 2 | 20 s | 20 s | |

A provider that is sending its answer is not cut at the end of its share: the limit
restarts with every event the provider receives, up to the total budget.

A stage cut off by its limit counts as a failure for the provider's
[circuit breaker](resilience.md#a-caller-that-leaves-a-dependency-that-hangs), so a
provider that hangs is skipped after a few requests instead of costing every one of
them its share. A stage that started with only the seconds its predecessors left is
cut off without being counted.

!!! warning "A per-stage timeout does not bound the chain"
    Without `total_timeout_seconds` the worst case is
    `stages × (SDK timeout × retry attempts + backoff)`. Three stages over a
    120s SDK timeout with retries is *many minutes* of one held HTTP request —
    long past the point the caller hung up and a reverse proxy (60s by default
    in nginx) returned a gateway timeout. Skipping the tail stages is the
    honest outcome: nobody is still listening for their answer.

Skipped-on-deadline stages are visible in the outcome, so an operator can tell
"every provider failed" from "we ran out of time":

```python
from baselith.core.models.fallback import AllProvidersFailedError

try:
    outcome = await chain.run(prompt="…")
except AllProvidersFailedError as exc:
    for attempt in exc.attempts:
        print(attempt.provider, attempt.skipped, attempt.error)
        # e.g. ("local", True, "chain_deadline_exceeded")
```

`attempt.error` is the type of the error and its HTTP status, such as
`RateLimitError (HTTP 429)`. The provider's own message goes to the log only: it can
quote a prompt or a credential.

### Runtime wiring

The chain is wired into `LLMService.generate_response()` via
`baselith.core.services.llm.fallback_runtime`, and into
`generate_response_stream()` via `baselith.core.services.llm._stream_fallback` (which
can only switch provider before the first chunk reaches the caller): declare ordered stages with
`LLM_FALLBACK_CHAIN=provider:model,…` (empty disables it). Stages are cached
`LLMService` clones with per-provider credentials; open circuit breakers are
skipped; budget/deadline errors are fatal. The serving provider is recorded on
the span (`gen_ai.baselith.serving_provider`, `gen_ai.baselith.serving_model`) and in
GenAI metrics; `gen_ai.response.model` is what that provider says answered.

The runtime supplies the bounds from config: `stage_timeout_seconds` from
`LLM_FALLBACK_STAGE_TIMEOUT` (unset ⇒ the stages share the total, as above) and
`total_timeout_seconds` from `LLM_FALLBACK_TOTAL_TIMEOUT`, which **falls back
to `LLM_REQUEST_TIMEOUT` (default `120.0`)** rather than to "unbounded" — a
chain has no business outliving the request that started it. A run whose
`LoopBudget` has less time left than that shares what the run has. See
[LLM service](services.md) for details.
