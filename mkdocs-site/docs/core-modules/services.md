---
title: Core Services
description: LLM, VectorStore, Vision, Voice, and other services
---

The `baselith/core/services` module provides domain-agnostic services. The chat service
(`baselith/core/services/chat/`: request handling, streaming and per-conversation history)
is documented in [Chat & RAG](chat.md), in particular
[Conversation History](chat.md#conversation-history) and its
[entry points](chat.md#entry-points) — `handle_chat_async` and
`handle_chat_stream_async` take a stable `run_id` so a retried request resumes
its durable run (a retried stream replays a completed answer, or resumes an
interrupted run, through `services/chat/stream_session.py`). A stream without one
is named before it starts when a checkpoint store is configured, so the user who
started it can [stop it or follow it](../api/rest.md#stop-or-follow-your-own-run).

A conversation's history is keyed `<user>:<conversation_id>`
(`services/chat/utils/conversation.py`). The user is the bound user context or,
where there is none, the user of the bound
[agent principal](auth.md#the-agent-principal) — which is all a queued run has —
so two users who send the same `conversation_id` never share a history, in a
queued run any more than in a request.

What people say about themselves can be remembered across conversations by
`baselith/core/services/user_memory/`: off by default, described in [User
Memories](user-memories.md); it reads at most four waiting messages per user.

## Overview

```mermaid
graph TB
    subgraph Services["Core Services"]
        LLM[LLM Service]
        VS[VectorStore]
        Vision[Vision Service]
        Voice[Voice Service]
        Eval[Evaluation]
        Sandbox[Sandbox]
    end

    subgraph Providers
        OpenAI[OpenAI]
        Ollama[Ollama]
        HF[HuggingFace]
        VLLM[vLLM]
        Qdrant[Qdrant]
    end

    LLM --> OpenAI & Ollama & HF & VLLM
    VS --> Qdrant
```

---

## LLM Service

Abstraction for language model providers.

!!! info "Provider SDKs are imported on demand"
    `baselith.core.services.llm.provider_factory` imports a provider client inside the branch that builds it, never at module scope. A deployment configures one provider; importing this module used to import the anthropic, openai, ollama and huggingface clients in order to construct exactly one of them, costing 0.38 s and roughly 1 800 modules on every path that reached the service.

In tests, patch a provider where it is **defined** —
`baselith.core.services.llm.providers.openai_provider.OpenAIProvider` — not as an
attribute of the factory, which no longer has one. See
[import-time laziness](../advanced/lazy-loading.md#import-time-laziness).

### LLM Structure

```text
baselith/core/services/llm/
├── __init__.py
├── service.py          # Main LLMService (generate_response + generate)
├── interfaces.py       # Provider protocol
├── tool_calling.py     # Neutral tool/structured-output types
├── deferred_tools.py   # Which tools a turn is sent when some load on demand
├── structured.py       # Native-vs-fallback orchestration for generate()
├── thinking.py         # Anthropic thinking-budget helpers
├── _telemetry.py       # Shared gen_ai.* span + cost-controller helpers
├── providers/          # Provider implementations
│   ├── anthropic_provider.py
│   ├── _anthropic_client.py    # api|bedrock|vertex SDK client construction
│   ├── openai_provider.py
│   ├── ollama_provider.py
│   ├── vllm_provider.py        # OpenAI-compatible, self-hosted (subclasses OpenAIProvider)
│   └── huggingface_provider.py
├── cost_control.py     # Cost control
├── rate_limit.py       # Opt-in client-side call rate limit (RESILIENCE_LLM_RATE_*)
└── exceptions.py
```

### LLM Basic Usage

```python
from baselith.core.services.llm import get_llm_service

llm = get_llm_service()

# Generate a response (returns a plain str)
text = await llm.generate_response(
    prompt="Explain relativity",
    model="gpt-4o-mini",      # optional; defaults to config
    system_prompt="You are concise.",
    temperature=0.2,          # optional; forwarded to the provider
    max_tokens=512,           # optional; forwarded to the provider
)
print(text)

# Streaming generation (async iterator of str chunks) — same sampling params
async for chunk in llm.generate_response_stream("Tell a story", temperature=0.7):
    print(chunk, end="")
```

### Sampling Parameters & Caching

Both `generate_response` and `generate_response_stream` accept optional
`temperature` and `max_tokens`; both now flow through to the underlying provider
(previously they were ignored). The exact-match response cache keys on
`prompt + system_prompt + temperature + max_tokens`, so calls that differ only in
their system prompt or sampling parameters no longer collide on a stale cached
answer.

On the OpenAI provider, reasoning families (o-series, gpt-5 and later) reject
any `temperature` but the default 1, so a different value is left out of the
request, and logged, rather than failing it; other models, including unknown ones behind a
compatible endpoint, keep theirs. This holds on every OpenAI path: text,
streaming, message and structured output (`generate_structured`, the path any call
with a `response_format` takes). The `LLM_OPENAI_REASONING_EFFORT` default is
sent on the text, streaming and message API paths, but never to gpt-3, gpt-4 or
chatgpt models, which answer 400 to the field.
The streamed message turn (`generate_messages_stream`, the path every tool-calling
chat uses) carries it too: a reasoning model refuses function tools on Chat
Completions unless the effort is `none`, so a streamed turn without the default
answers 400. A `reasoning_effort` passed by the caller wins.

When a call passes no `max_tokens`, `LLM_MAX_TOKENS` (`LLMConfig.max_tokens`)
fills it on every path — text, streaming, structured and the message API —
via `baselith.core.services.llm.model_capabilities.configured_max_tokens`. The setting
used to be bound and advertised but read by nothing, so it capped nothing and
OpenAI/Gemini/Ollama calls ran to the model's own ceiling. Unset (the default)
keeps each provider's default: Anthropic's per-family table, the model limit
elsewhere. The resolved cap is part of the response-cache key.

### Native Tool-Calling & Structured Outputs

`generate_response` returns a plain `str`. For agentic use, `generate()` returns
a structured `LLMResult` (text and/or parsed tool calls), using each provider's
native tool API where available:

```python
from baselith.core.services.llm import get_llm_service, LLMToolSpec, ToolChoice, ResponseFormat

llm = get_llm_service()

result = await llm.generate(
    prompt="What's the weather in Paris?",
    tools=[
        LLMToolSpec(
            name="get_weather",
            description="Get current weather. Call when the user asks about weather.",
            parameters={
                "type": "object",
                "properties": {"city": {"type": "string"}},
                "required": ["city"],
            },
        )
    ],
    tool_choice=ToolChoice.forced("get_weather"),   # or the AUTO/ANY/NONE singletons
)

for call in result.tool_calls:
    print(call.name, call.arguments)   # arguments is already a parsed dict
print(result.text)                     # any assistant text
```

A forced choice (`ANY` or `forced(...)`) is relaxed to `auto`, with an
`anthropic_forced_tool_choice_downgraded` warning, on the Anthropic models that
reject it with a 400: Fable 5.1 and 5.2, Mythos 5.1 and 5.2, Opus 5.5 and 5.6,
Sonnet 5.5 and 5.6 (Haiku 5.5 accepts it). The list lives in
`model_capabilities.py`, and a newer model id needs its own row there (and in
`models/pricing.py`), because the longest-prefix match would otherwise give it
the settings of the shorter family id.

Structured JSON output uses `response_format=ResponseFormat(schema={...})`. Tool
specs are provider-agnostic; an MCP tool converts directly via
`tool_spec_from_mcp(mcp_tool)` (the MCP `input_schema` maps to `parameters`).

A spec with `deferred=True` is not shown to the model until the conversation loads it.
Pass the same list on every turn: `tools_for_turn` (`deferred_tools.py`) sends it whole to
a provider whose `supports_deferred_tools(model)` is `True` (Claude 4.5 and later, through
`defer_loading`) and works out the shorter list for any other. The agent loops set it; see
[Tools found by searching](agent.md#tools-found-by-searching).

**Pydantic bridge (`generate_typed`).** Instead of hand-writing a JSON Schema
and parsing text, pass a Pydantic model and get a validated instance back —
the schema comes from `model_json_schema()`, the response is
`model_validate`d, and a schema-violating answer is retried once with the
validation error fed back to the model:

```python
from pydantic import BaseModel
from baselith.core.services.llm import generate_typed, get_llm_service

class Verdict(BaseModel):
    is_real: bool
    confidence: float

verdict = await generate_typed(get_llm_service(), "Judge this claim: ...", Verdict)
verdict.is_real   # typed access — no json.loads, no manual validation
```

**Strict schemas.** A provider that enforces the schema exactly (OpenAI's
`json_schema` response format with `strict: true`) accepts a narrower dialect
than JSON Schema: every key in `properties` must appear in `required`, every
object must set `additionalProperties: false`, and a `$ref` may not carry
sibling keywords. `model_json_schema()` breaks the first rule for any field
with a default, and the request is rejected with a 400 *before* generation:

```text
Invalid schema for response_format 'ClaimSet': 'required' is required to be
supplied and to be an array including every key in properties. Missing 'kind'.
```

A defaulted field whose type is a nested model or enum fails a second way,
because Pydantic emits the default beside the reference — `{"$ref": "#/$defs/
Kind", "default": "fact"}` — which is rejected with `$ref cannot have keywords
{'default'}`. The adapter reduces such a node to the bare `$ref`.

`baselith/core/services/llm/_strict_schema.py::to_strict_schema` adapts the document
(including nested models under `$defs`) on the way out, so a response model
may keep its defaults. Requiring a defaulted field costs nothing: the model
now always emits a value, so the default is simply never exercised. A field
typed `X | None` keeps its `null` branch, which is the provider's own
recommended way to express "optional". The adaptation is skipped for
`ResponseFormat(strict=False)`, where the caller's schema is the contract.

**Anthropic's dialect.** `output_config.format` compiles the schema into a
grammar and refuses a different set of keywords: every object must set
`additionalProperties: false`, and numeric, string and most array constraints
(`minimum`, `maxLength`, `maxItems`, `minItems` above 1, …) are rejected
outright. A plain Pydantic model with a nested object or a `Field(max_length=…)`
was therefore a 400 before generation:

```text
output_config.format.schema: For 'object' type, 'additionalProperties' must be
explicitly set to false
```

`baselith/core/services/llm/providers/_anthropic_schema.py::to_anthropic_schema`
adapts every Anthropic request on both paths (`generate_structured` and the
message API) the way Anthropic's own SDK helpers do. It closes every object. It
moves each refused constraint out of the schema and into the field's
description (`{maxLength: 200}`), so the model still reads it. It also turns
`oneOf` into `anyOf` and reduces a `$ref` to stand alone. The caller still
validates the answer against the original model, so a constraint taken out of
the schema is still enforced, on the client side. Unlike the OpenAI dialect,
optional properties stay optional: Anthropic accepts them, and each one counts
against the request's limit of 24 optional parameters.

**Images (`generate_image`).** Illustration is an ordinary model call, so it
sits next to the text seams rather than in each caller:

```python
from baselith.core.services.llm import generate_image, get_llm_service

image = await generate_image(
    get_llm_service(),
    "A paper tape threaded through a mechanical gate, stopped mid-run",
    size="1536x1024",
    quality="low",
)
image.data          # raw bytes — commit them, store them, serve them
image.media_type    # read off the bytes: "image/png", "image/webp", …
image.revised_prompt  # what the provider actually drew, when it rewrites
```

Bytes, not a URL: a hosted image expires and every consumer would otherwise
re-implement the download. A provider without image support raises
`LLMProviderError` immediately — no network call, so a caller can treat "this
deployment cannot draw" as a cheap, ordinary outcome. Implemented today by the
OpenAI provider, with `gpt-image-2.5-sunburst` by default (OpenAI shut down
`gpt-image-1`, the former default, on 2026-10-23). `model=` names any other.

An image is paid for like text: the tenant's budget is checked before the call, and
its tokens then count in the run's budget, the tenant's spend and the usage
reports (`image.usage`). A model that reports no usage is logged as
`llm_call_not_metered_by_provider` and books nothing.

**The payload is decoded defensively, and the format is sniffed, not assumed.**
Providers return base64 text, and two things go wrong there without raising.
`base64.b64decode` silently drops characters outside the alphabet, so a
gateway that answers with a data URL (`data:image/png;base64,…`) decodes into a
corrupt image that only shows up as a broken `<img>` much later; and the
documented format is not always what arrives — the GPT image models return
WebP for some requests. `baselith/core/services/llm/images.py::decode_image_payload`
strips any data-URL prefix, decodes with `validate=True`, and identifies the
result with `baselith.core.utils.images.sniff_image_type` (PNG, JPEG, GIF, WebP by
magic bytes). Bytes that are not a recognised image raise `LLMProviderError`
quoting their head — an HTML error page from a proxy reads as
`3c 68 74 6d 6c` — so a caller stores a real image or a reason, never a
plausible-looking corruption. `media_type` therefore describes the bytes, and
a consumer can use it to name the file it writes.

`quality` is the cost lever: the GPT image models take `low`/`medium`/`high`,
Sunburst and Flare also `xhigh`/`max`, and the vendor picks a tier (`auto`) when it is
unset. Accepted values differ per model, so when `quality` is `None`
the provider omits the key entirely rather than guessing a tier the API would
reject. Size follows the same passthrough philosophy: the string goes to the
provider verbatim (Sunburst and Flare take `1024x1024`, `1536x1024`, `1024x1536`,
`auto`, or a `WIDTHxHEIGHT` whose edges are multiples of 16, up to 3840,
within a 1:3 to 3:1 ratio).

**Routing.** `generate()` uses a provider's native tool API only when the
`enable_native_tools` flag is on **and** the provider advertises
`supports_native_tools`:

| Provider | Native tool-calling |
|----------|---------------------|
| Anthropic (`tools` + `output_config.format`) | ✅ |
| OpenAI (`tools` + `response_format` json_schema) | ✅ |
| Ollama (`tools` + `format` schema) | ✅ |
| vLLM (`tools` + `response_format` json_schema, guided decoding) | ✅ when the server runs `--enable-auto-tool-choice` (`LLM_VLLM_NATIVE_TOOLS`) |
| Gemini (`function_declarations` + `response_schema`) | ✅ (optional extra `[gemini]`) |
| HuggingFace | ❌ (fallback only) |

**Gemini errors and finish reasons.** `GeminiProvider` holds its key as a
`SecretStr` and unwraps it only to build the SDK client. SDK failures go
through `map_gemini_exception` onto the shared error taxonomy:
`APIError.code` 429 becomes `LLMRateLimitError`, 5xx `LLMServerError`, other
4xx a breaker-neutral `LLMClientError`, and httpx/aiohttp timeouts and
connection failures `LLMTimeoutError` / `LLMConnectionError`. So transient
failures are retried and a bad request never opens the circuit breaker. The
first candidate's finish reason is mapped by `gemini_stop`: `MAX_TOKENS` is
`max_tokens` (logged as truncated on the text paths), the safety-type reasons
(`SAFETY`, `RECITATION`, `BLOCKLIST`, `PROHIBITED_CONTENT`, `SPII` and the
`IMAGE_*` variants) and a blocked prompt are `refusal`. A refusal raises
`LLMRefusalError` unless the caller passes `allow_refusal=True`, as with
Anthropic and OpenAI. `generate_structured` reports the mapped stop reason and
leaves the policy to `apply_stop_reason`. Any other finish reason
(`MALFORMED_FUNCTION_CALL`, `UNEXPECTED_TOOL_CALL`, `TOO_MANY_TOOL_CALLS`,
`MISSING_THOUGHT_SIGNATURE`, `MALFORMED_RESPONSE`, `OTHER` and so on) keeps
passing through lower-cased as the stop reason and now also logs a
`llm_gemini_abnormal_finish` warning carrying the model and the reason, so an
empty answer from a malformed tool call is no longer unexplained.

**Gemini forced tool.** `ToolChoice.forced("name")` is function-calling mode
`ANY` restricted to that function (`allowed_function_names`). It used to send
`ANY` alone, which lets the model call any declared function. `any` stays
unrestricted, `none` is mode `NONE`, and `auto` sends no `tool_config`.

**Gemini usage accounting.** Every Gemini call publishes the metered usage the
way the Anthropic and OpenAI providers do: to the caller's `usage_sink` (text,
streaming and structured paths) and on `LLMResult.usage` (structured path), so
the `LoopBudget`, the tenant ledger and the spans price the real buckets
instead of an estimate. Gemini reports the prompt as one figure that already
contains the cached tokens, so `usage_metadata` is split as follows:

| `Usage` bucket | Gemini fields |
|---|---|
| `input_tokens` | `prompt_token_count` minus `cached_content_token_count`, plus `tool_use_prompt_token_count` |
| `output_tokens` | `candidates_token_count` plus `thoughts_token_count` (thinking is billed as output) |
| `cache_read_tokens` | `cached_content_token_count` (implicit cache hits included) |
| `cache_write_tokens` | always 0: `generateContent` reports no cache-write bucket |

`tokens_used` is the sum of the buckets, so thinking and tool-use tokens are in
it. Before this, `tokens_used` was `prompt_token_count + candidates_token_count`
and nothing reached `usage_sink`: thinking tokens never counted and a cache read
was billed at the full input rate, so a deployment on a thinking model sees its
Gemini spend go up, and well-cached prompts go down in price. A streamed call
publishes once, from the last chunk's cumulative metadata, also when the stream
ends in a refusal or an error. The pricing rows these numbers are priced against
are listed in [Models, Pricing](models.md#pricing).

**Gemini SDK range and API version.** The `gemini` extra accepts
`google-genai>=1.16.0,<4.0` (it was `<2.0`). The provider's Gemini tests,
including `test_gemini_sdk_contract.py`, which checks what the provider builds
and reads against the SDK's real types, pass on 1.16, 1.30, 1.75, 2.34 and
3.12; `uv.lock` stays on 1.75.0. google-genai 3.0 changed the SDK's default API
version from `v1beta` to `v1`, so the client is built with an explicit
`api_version` of `v1beta` (`GEMINI_API_VERSION`), the one 1.x and 2.x already
used: which API answers a request no longer depends on the SDK release a
deployment resolves. No request was sent to the live API with a 2.x or 3.x SDK,
so make one real call before moving a production deployment onto one.

When native tools are off or the provider lacks support, `generate()` falls back
to **prompt coercion**: the tool catalog (and any response schema) is injected
into the system prompt, JSON mode is requested via the legacy string path, and a
`{"tool": ..., "arguments": {...}}` object is parsed back into a `ToolCall`
(`baselith.core.services.llm._coercion`). The parse fails closed: only a leading,
closed `<think>…</think>` block, surrounding whitespace and one enclosing
markdown code fence are removed, and what remains must be exactly one
`{"tool": ...}`/`{"tool": null, "final": ...}` object. An unterminated leading
`<think>` (everything after it is reasoning, possibly truncated) and a stray
reasoning tag after the block both refuse. JSON is never extracted from prose,
so a tool call the model merely quotes (from an untrusted tool output, say) is
never executed. Any other reply is answered with **one** re-ask ("reply again
with ONLY a valid JSON object", quoting the rejected reply inside the untrusted
envelope); if that fails too, the original
text is returned as a plain answer with no tool call. The coercion call runs through
`LLM_FALLBACK_CHAIN` like plain text, so a failing primary fails over and the
serving stage lands on the span. The
return type is a uniform `LLMResult` in both modes. The flag is **on by
default** — the `supports_native_tools` guard keeps providers without a native
API on the coercion path, so the default is safe everywhere; set
`LLM_ENABLE_NATIVE_TOOLS=false` to force prompt coercion for every provider.
Token usage, the middleware cost controller, and the per-request `LoopBudget`
are charged identically on both paths.

**Streamed message turns.** `generate_messages(on_text=...)` streams a turn's
text chunk by chunk on providers that declare `supports_streaming_tools`
(OpenAI, vLLM, Anthropic; `generate_messages_stream`), while still returning the whole
`LLMResult` with exactly one usage record. Coerced tools, structured output,
other providers and `LLM_STREAM_AGENT_TEXT=false` keep the buffered turn. See
[Messages](messages.md#streaming-a-turn-on_text).

**Cross-provider fallback (`LLM_FALLBACK_CHAIN`).** `generate_response()` can
fall through an ordered chain of `provider:model` stages when the primary
provider fails or its circuit breaker is open — e.g.
`LLM_FALLBACK_CHAIN=openai:gpt-6-luna,ollama:llama3.2` (empty disables
fallback, the default). Each stage is a cached `LLMService` clone with the
provider's dedicated credentials (`baselith.core.services.llm.fallback_runtime`, whose
shared machinery lives in `_fallback_support`); a clone never recurses into its
own chain. The cache is keyed by `(provider, model, endpoints)`: two bases that
resolve the same `provider:model` to different servers (a gateway of the
deployment's own, the vendor's host) each get a stage that dials theirs, so
where a call goes never depends on which base asked first. The span records `gen_ai.baselith.serving_provider` and
`gen_ai.baselith.serving_model`, and GenAI metrics are attributed to the provider that
actually served the call.

**Requested and answered model.** An alias can be served by a dated snapshot, and
a gateway can route to something else. The id the provider returned is kept next
to the requested one: `LLMResult.response_model`, `Usage.response_model`,
`UsageReport.response_model` and the span attribute `gen_ai.response.model`, on
streamed calls too. It is empty when the provider does not say: the in-process
Hugging Face model never does, and a message-API stream cut before its end has
not said yet. Costs are still booked under the requested model (or the fallback
stage that answered), because that is the id the price table knows.

**What never falls through.** Budget and deadline errors, because the request
is out of money or time. A refusal, because the model ran and was billed. And
a **client error** (`LLMClientError`: expired or wrong key, unknown model,
malformed payload) — the chain covers outages, not configuration. Without that
last rule a deployment whose hosted key lapsed served every request from its
local stage instead, successfully and indefinitely, with a warning as the only
symptom. A 5xx, a timeout, a connection error and a rate limit still fail over,
which is what a chain is for.

<a id="a-conversation-that-does-not-fit"></a>
**A conversation that does not fit.** A request refused because it is longer than the
model's window raises `LLMContextOverflowError`, a `LLMClientError`: no retry, no
fallback, no effect on the breaker. It is recognised from an HTTP 413, from the provider's
error code, or from the wording of a 400 or 422, for every provider that goes through
`map_provider_exception`, for Gemini and for the OpenAI Responses API. A streamed request
raises it too, instead of the general "Streaming failed". The agent loops and the document
answers catch it and send less
([Agent](agent.md#a-conversation-too-long-for-the-model)). Wordings differ between
providers and change: one that is not recognised stays a plain `LLMClientError`, as
before. Ollama shortens the input itself without an error, so there is nothing to recognise.

**A fallback that serves is an alertable event.** The request returns 200
either way, so a log line is not enough: each fallback answer increments
`mas_llm_fallback_served_total{primary,served_by,path}` (paths: `text`,
`structured`, `messages`, `stream`) and logs `llm_fallback_served` with the
trail of stage failures behind it. Alert on the counter — inference moving to
another provider, often a local one on whichever host happens to run it, is an
operational event and not an implementation detail.

**Cost follows the answer, not the request.** Every ledger — the middleware
controller, the per-run `LoopBudget`, the tenant's cumulative spend and the
GenAI cost metric — books the model that actually served, provider-namespaced
when that provider is local (`baselith.core.models.pricing.qualified_model_id`). Two
bugs closed at once: a fallback answer used to be priced at the *primary's*
rate, and a self-hosted model, having no pricing row, was priced through the
unknown-model policy at `UNKNOWN_PRICE`'s punitive 100 $/M — spend that never
happened, large enough to abort a budgeted run. Any `ollama/<model>` id now
(and `vllm/<model>`) prices at zero without needing a table row, while tokens are still metered, so
a run cannot escape its token cap by moving to a local model. A local endpoint
that fronts a paid model can still be priced by adding an explicit row for its
qualified id.

Stages are identified by `provider:model`, not by provider alone, so a chain
may name the primary's own provider with a different model — big model first,
a cheaper one as the safety net. Keying stages by provider made that ordinary
configuration illegal: it collided with the primary and raised `duplicate
provider names in chain` on *every* call, turning a fallback into a total
outage. The circuit breaker stays keyed by **provider** (a rate limit is a
property of the provider, not of one model).

**Startup posture check (`LLM_PREFLIGHT`).** `baselith.core.services.llm.preflight`
runs once from the startup health checks and answers the question the runtime
cannot: *will this deployment serve from what it thinks it will?* It reports

- an **unset `LLM_PROVIDER`**, which inherits the package default (`ollama`)
  and serves every request from a local model on that host — successfully, and
  with no other symptom;
- a **primary without credentials**, which otherwise fails on the first
  request, after the rollout is live;
- **chain stages without credentials**, or a chain that cannot be parsed (it is
  parsed per request, so a typo used to surface only under load);
- **local endpoints and models**: every Ollama target the deployment may reach
  — primary, chain stage and the separately-configured vision provider — is
  probed with `GET /api/tags`, and a model that is not installed is named. It
  is never pulled: several gigabytes is an operator's decision, not a boot
  step. Severity follows the dependency, not the check: a gap on the inference
  path — the primary, a chain stage — blocks the boot, while one only the
  vision provider asks for is reported as a warning and the deployment starts.
  A model no request routes to must not cost a deployment everything it serves,
  which under `Restart=always` is what a fatal check amounts to. vLLM targets
  (primary or chain stage) are probed with `GET {LLM_VLLM_API_BASE}/models`: an unreachable
  server (`vllm_unreachable`), a rejected key (`vllm_unauthorized`) and a model
  the server does not serve under that name (`vllm_model_missing`, listing
  what it does serve) are all inference-path errors.

`auto` (the default) raises in a production environment and warns elsewhere;
`warn`, `strict` and `off` force the behaviour. It **never calls a hosted
provider**: a startup that depends on a vendor answering is one a vendor
incident can stop, and a credential check that costs money is one nobody
leaves enabled. The same checks back `baselith doctor` (`LLM Fallback` and
`LLM Local Models`).

**Bound the stages (`LLM_FALLBACK_STAGE_TIMEOUT`).** Unset — the default —
the stages share the time of the whole chain, so a provider that hangs leaves time
for the one behind it: with the default 120 seconds, a primary followed by one
fallback has 60 seconds to answer, and one followed by two has 40. The rule and a
table are in [Stage and chain timeouts](models.md#stage-and-chain-timeouts). Set the
variable and that value applies to every stage instead; set it below the read timeout
of your reverse proxy (60s by default in nginx). An overrunning stage becomes a failed
attempt the chain moves past, and a failure for its provider's circuit breaker.

!!! tip "A slow model as the primary"
    A local model that needs more than its share before the first event it sends is
    cut off in favour of the next stage. Raise `LLM_FALLBACK_TOTAL_TIMEOUT`, or set
    `LLM_FALLBACK_STAGE_TIMEOUT` to what the model needs. Without a chain nothing
    changes: `LLM_REQUEST_TIMEOUT` is the only limit.

**Bound the whole chain (`LLM_FALLBACK_TOTAL_TIMEOUT`).** A per-stage bound
does not bound the chain. This is the wall-clock budget for `run()` end to
end, retries and backoff included. Unset it and
`baselith.core.services.llm.fallback_runtime._chain_timeout` **falls back to
`LLM_REQUEST_TIMEOUT` (default `120.0`)** — the safe reading of "unset" here is
*one request's worth of time*, not *forever*.

| Setting | Default | Bounds |
| ------- | ------- | ------ |
| `LLM_FALLBACK_STAGE_TIMEOUT` | unset ⇒ a share of the chain's time | One stage |
| `LLM_FALLBACK_TOTAL_TIMEOUT` | unset ⇒ `LLM_REQUEST_TIMEOUT` (`120.0`) | The whole chain |

Each stage runs under `min(stage timeout, chain time remaining)`, and a stage
reached after the budget is spent is skipped rather than started — it lands in
`FallbackOutcome.attempts` as `skipped=True` with
`error="chain_deadline_exceeded"`, which is what distinguishes "everything
failed" from "we ran out of time" in a postmortem. Both bounds apply to the
buffered, message, streaming and native-structured paths alike. On a text stream
they bound the wait for the first chunk only: an answer the caller is reading is
never cut. The same holds for an agent turn from the first text it delivers. See
[Fallback chain](models.md#fallback-chain) for the primitive.

The **streaming path** (`generate_response_stream()`) falls through the same
chain via `baselith.core.services.llm._stream_fallback`, with one hard limit: failover
happens only **before the first chunk reaches the caller**. Each candidate is
opened and its first chunk awaited — a failure there is invisible to the
consumer and switches provider, while a failure afterwards propagates, because
a partially rendered answer cannot be un-sent. Without this, an unreachable
primary produced a split reality: buffered calls kept working off the chain
while every streaming surface (chat, interviews, any token-by-token UI) failed
with the primary's connection error.

Opening a stream is retried like a buffered call when the provider answers 429 or
5xx: three attempts with backoff, `Retry-After` honoured, nothing shown to the caller
in the meantime. A timeout or a refused connection is not retried there, it goes to
the next stage. A stage served by a smaller model of the *same* provider counts as a
fallback too, and is booked at its own model's price.

The typed event stream
(`generate_stream_events()`) deliberately does **not** fail over: a fallback
provider may not support native tool-call streaming, which would change the
contract mid-consumption.

The **native structured path** (`generate()` with tools / `response_format`)
falls through the same chain via `maybe_run_structured_with_fallback`:
stages whose provider lacks native tool support are skipped (a
prompt-coercion stage would silently change semantics mid-chain), and the
serving provider lands on the span identically.

**Cost-aware routing (`LLM_ROUTING_ENABLED` / `LLM_ROUTING_POLICY`).**
`generate_response()` and `generate()` accept a `task_category` hint (a
`baselith.core.models.routing.TaskCategory` value, e.g. `"classification"`). When
routing is enabled, the hint resolves to a model tier via `ModelRouter`;
`LLM_ROUTING_POLICY` is a JSON object mapping category to model id. Model
precedence is **pinned > per-call `model=` > routed > config default**, and
routing is a hint, never an error — unknown categories fall back to the
config default. The intent classifier passes `task_category="classification"`
so classification runs on the cheap tier out of the box.

`LLM_ROUTING_MAX_COST_PER_1K_USD` (unset by default; must be `> 0` when set)
adds a budget cap on top. When the routed model's approximate cost per 1K
tokens (500 in / 500 out, from the pricing table) exceeds it, the router
substitutes the *priciest* model in the policy pool that still fits
(`rule="cost_guard"`); when none fits, it takes the cheapest one rather than
raise. The provider check below still applies to the substituted model.

**The routed pick must be servable by the configured provider.** The built-in
policy names Claude ids for every category, so switching `LLM_ROUTING_ENABLED`
on in an OpenAI, Gemini, Ollama or HuggingFace deployment used to ask that
provider for a model it has never heard of — one 404 per categorized call, from
a feature sold as a cost optimization. `routed_model()` now resolves the pick's
vendor family from its id prefix and checks it against the configured provider:

| Family | Id prefixes | Providers that serve it |
| ------ | ----------- | ----------------------- |
| Anthropic | `claude-` | `anthropic`, `bedrock`, `vertex` |
| OpenAI | `gpt-`, `o1-`, `o3-` | `openai`, `azure`, `azure_openai` |
| Google | `gemini-` | `gemini`, `vertex`, `google` |

`LLM_PROVIDER` itself accepts only `openai`, `ollama`, `huggingface`,
`anthropic`, `gemini` and `vllm`; the extra names in the table exist for configs that
carry a provider string of their own. Anthropic-on-Bedrock/Vertex is
`LLM_PROVIDER=anthropic` plus `LLM_ANTHROPIC_BACKEND` (below), which already
resolves to the Anthropic family.

On a mismatch `routed_model()` logs a warning naming the model and the provider,
then resolves to `None` — the module's existing "fall back to the configured
default model" contract, so routing stays a hint and never raises. The check is deliberately **one-sided**:
it rejects only a *provable* mismatch. An id whose family cannot be recognized
passes untouched — that covers every local Ollama tag (`llama3.2`,
`qwen2.5-coder`), which is whatever the operator pulled — as does a config that
names no provider at all.

!!! warning "Non-Anthropic deployments need their own policy for routing to do anything"
    The built-in policy is Claude-only, so on any provider outside the
    Anthropic family — `openai` (what `.env.example` ships), the package
    default `ollama`, `gemini`, `huggingface` — every categorized call is
    blocked by the guard and falls back to `LLM_MODEL`. Routing stays a no-op
    until `LLM_ROUTING_POLICY` maps the categories onto that provider's own
    model ids, e.g. `{"planning": "gpt-4o", "classification": "gpt-4o-mini"}`.

The agentic loop consumes this end-to-end:
[`ReActAgent`](reasoning.md#native-tool-calling) auto-detects the flag +
provider support and drives its Thought/Action/Observation loop over
`LLMResult.tool_calls` instead of regex-parsing action text — through
`generate_messages(...)` where the service has it, and `generate(tools=...)`
where it does not.

### One round trip for a message history

`baselith/core/services/llm/message_transport.py` is the single seam both agent loops
send a conversation through. Only one of them had it for a while: the typed
[`Agent`](agent.md) spoke the [message API](messages.md), while the ReAct loop
the orchestrator actually runs rebuilt a flat prompt every turn. This is that
round trip, written once, so the two cannot drift apart again.

```python
from baselith.core.services.llm.message_transport import generate_over_messages
from baselith.core.services.llm.messages import Message

history = [Message.user("population of Rome?")]

result = await generate_over_messages(
    llm_service,               # an LLMService, or whatever a caller injected
    history,                   # list[Message], oldest first
    specs=specs,               # list[LLMToolSpec] | None
    response_format=None,      # ResponseFormat | None
    system="You are a precise geography assistant.",
    model=None,                # deployment default
    task_category=None,        # cost-aware routing hint
)
```

Everything after `history` is keyword-only, and the return is the ordinary
`LLMResult`. Import it by path; it is deliberately not re-exported from
`baselith.core.services.llm`.

**Two paths, one contract.** `service_supports_messages(service)` decides:
`service.generate_messages(...)` when the service advertises
`supports_messages` **and** that method is callable, otherwise
`render_for_completion(history)` through the legacy `generate(prompt=...)`. It
appends
[`CONVERGENCE_NUDGE`](messages.md#degradation-render_as_prompt) when the
history contains a `ToolResultBlock` and the user has not just spoken mid-run — a flattened conversation has no
`tool_result` block to say the work came back, so without the instruction the
model re-requests calls it has already been answered until the iteration cap.
It loses the structure, not the conversation.

**The history is passed as a copy, always.** A loop appends to its own list
after every turn, and handing the live object to the service would let a later
append rewrite what an earlier call was given — and make every traced request
look identical.

!!! danger "The capability check is `is True`, deliberately"
    `getattr` on a `Mock` answers with a truthy `Mock`, so
    `service_supports_messages` compares `supports_messages` with `True` by
    identity. Without that, a bare `AsyncMock` double would be routed down the
    message path and silently exercise the wrong seam.

See [Neutral Message API](messages.md) for the types themselves, and
[Reasoning › The turn is a message](reasoning.md#the-turn-is-a-message-not-a-rebuilt-prompt)
for what the ReAct loop appends between round trips.

### Prompt-cache breakpoints on the text path

A plain-text prompt reaches a provider as one string, which leaves it no way to
tell the part of a turn that repeats (instructions, older conversation) from the
part that changes (retrieved chunks, the new question). `SegmentedPrompt`
(`baselith/core/services/llm/prompt_parts.py`) is a `str` that also carries
`breakpoints`: character offsets where a reusable prefix ends. It *is* the text,
so every layer between the caller and the provider handles it as a string; any
operation that builds a new string from it (concatenation, slicing, `replace`)
returns a plain `str`, which turns the hint off instead of misplacing it.

`AnthropicProvider` reads the offsets on both the text stream (`stream_text`) and
`generate`. It splits the user turn into text blocks at the boundaries and puts an
ephemeral `cache_control` on each block that ends a prefix. The characters on the
wire are exactly the prompt. A boundary is spent only when the **cumulative**
prefix (system prompt plus the text up to the boundary) reaches the cacheable
minimum of the target model, at most three are used per request (the API allows
four, the system prompt can take one), and a prompt with none eligible is sent as
the plain string it always was. `BASELITH_LLM_PROMPT_CACHE=false` turns the
splitting off. Other providers ignore the offsets.

The minimum is read from the model capability table
(`prompt_cache_min_chars(model)`), at about four characters per token:

| Family | Shortest cacheable prefix | Floor used |
| --- | --- | --- |
| Fable 5.x, Mythos 5.x, Opus 5, 5.5 and 5.6, Sonnet 5.5 and 5.6, Haiku 5.5, and an unlisted `claude-*` 5.x id | 512 tokens | 2048 characters |
| Every other model, Sonnet 5 included | 1024 tokens or more | 4096 characters |

Opus 4.7 (2048 tokens), Opus 4.6 and Haiku 4.5 (4096 tokens) need more than the
general floor and are deliberately not given a higher one. The API ignores a
breakpoint on a prefix it finds too short, without an error or a charge, so a
floor that is too low costs nothing, while one that is too high gives up a cache
read.

The same rule holds for the part of a request that comes before the messages,
on every Anthropic path that sends tools (the message API, the structured call
and its streaming twin). Tools render ahead of `system`, so the tool block gets a
breakpoint when it reaches the minimum by itself, and the system prompt gets one
when **tools plus system** reach it. A small tool set and a short system prompt,
each under the minimum and together over it, used to be sent unmarked: every new
run, whose first message differs, then paid for both in full. The moving
breakpoint at the end of the conversation is measured over tools, system and
messages together, as before, so a message-API request spends at most three.

The RAG prompt (`build_rag_user_prompt`) marks two boundaries inside the history
section: where the **newest turn starts** (what the previous request cached) and
where the **history ends**, just before its closing tag (what the next request
will read). History only ever grows at the end, so consecutive requests of a
conversation share a byte-identical prefix up to the first boundary and the
second request reads from the cache what the first one wrote. The retrieved
chunks and the question come after the last boundary and never enter the cached
prefix.

A breakpoint costs a cache write (1.25x input) on the first request that
establishes it, and pays back only if a later request reads it. History that is
trimmed one turn at a time moves the start of the prefix on every request, so a
conversation that has filled its window never reads anything back. Set
`CHAT_HISTORY_TRIM_STEP` (Chat configuration; default `1`, the sliding window of
today) to drop several turns at once when the window overflows, which keeps the
start fixed until the next drop. See
[Chat › Conversation history](chat.md#conversation-history-and-the-prompt-cache).

### Plain-text streams read as dictionaries (OpenAI, vLLM)

`generate_stream` on the OpenAI and vLLM providers reads each streamed chunk as
the dictionary the server sent, not as the SDK's typed object
(`stream_chat_chunks` in `providers/_openai_request.py`: the SDK's
`with_streaming_response.create(...)` and `parse(to=AsyncStream[object])`). A
typed chunk is a tree of validated models built for every token and read for one
string; building it cost more than everything else the stream did.

Measured through the real `generate_stream` against the in-process stub server
(`benchmarks/fake_llm.py`), CPU per 1,050-token stream, before and after
interleaved in one process:

| Path | Before | After |
| --- | --- | --- |
| OpenAI | 35.0 ms | 18.4 ms |
| vLLM, text held back (default) | 37.4 ms | 18.4 ms |
| vLLM, thinking off | 36.1 ms | 18.2 ms |

The yielded text, the token counts and the usage record are the same; so are the
figures on the oldest SDK release the package accepts. Three things differ:

- The request carries one more header, `x-stainless-raw-response: stream`, which
  is how the SDK is told not to parse the body itself.
- A malformed chunk (not an object, `choices` that is not a list, a null choice,
  a choice with no delta) is skipped. Some of these used to end the stream with
  a provider error.
- Closing the stream early closes the HTTP response before the close returns,
  rather than when the generator is garbage-collected (see
  [Resilience](resilience.md#streaming-async-generators) for the same change in
  the circuit breaker).

Turns with tools (`generate_messages_stream`) and the buffered `generate` still
use the typed response. No call was made to a real OpenAI or vLLM endpoint for
these figures.

### Streaming with tool calls

`baselith/core/services/llm/stream_events.py` — stream a structured generation as a
neutral event sequence, so agent UIs can render text deltas and show tool
invocations while the model emits them:

```python
from baselith.core.services.llm.stream_events import (
    StreamEnd, TextDelta, ToolCallStarted, generate_stream_events,
)

async for event in generate_stream_events(service, prompt, tools=specs):
    match event:
        case TextDelta(text):          ...   # render incrementally
        case ToolCallStarted(id, name): ...  # show "calling <name>…"
        case StreamEnd(result):        ...   # authoritative LLMResult
```

Events: `TextDelta` / `ToolCallStarted` / `ToolCallDelta` (partial arguments
JSON — render-only, never parse incrementally), then exactly one `StreamEnd`
carrying the same `LLMResult` the non-streaming path returns (parsed tool
calls, tokens, stop reason). Routing mirrors `generate()`: native SSE
streaming when `enable_native_tools` is on and the provider implements
`generate_structured_stream` (Anthropic); otherwise the buffered structured
path is replayed as events — the consumer contract is identical. Deadline
(`stream_within_deadline`) and token/cost accounting match the sibling paths.

!!! danger "Anthropic deltas are read off `content_block_delta`"
    The Anthropic reader (`baselith/core/services/llm/providers/_anthropic_streaming.py`)
    dispatched on `event.type == "text_delta"` — a shape no Anthropic SDK
    emits. The delta type lives on `event.delta.type`, inside a
    `content_block_delta` event, so the branch never matched and both
    Anthropic streaming paths (`stream_text` and `stream_structured`) yielded
    no text at all: token counts and the final message were right, the visible
    answer was empty. Both now normalise the raw `content_block_delta` event,
    which is also the only one carrying `index` — without it a partial-JSON
    delta cannot be attributed to the tool call it belongs to. The SDK's own
    accumulated companions (`TextEvent`, `InputJsonEvent`) are deliberately
    **not** read, or every chunk would be emitted twice; a top-level
    `text_delta` / `input_json_delta` is still accepted for hand-built doubles
    and wrappers that forward bare delta objects.

### Batch generation (offline, −50% cost)

`baselith/core/services/llm/batch.py` — for offline workloads (eval replays,
consolidation summaries, labeling) that don't need interactive latency:

!!! note "Library API — not wired by default"
    No framework code path calls `generate_batch`; it is a helper for your own
    offline jobs.

```python
from baselith.core.services.llm.batch import BatchPrompt, generate_batch

results = await generate_batch(service, [
    BatchPrompt(custom_id="case-1", prompt="Summarize ..."),
    BatchPrompt(custom_id="case-2", prompt="Classify ...", system_prompt="..."),
])
```

On Anthropic this submits one **Message Batches** job (50% of standard token
prices; polls to completion, 24h ceiling); other providers get a sequential
fallback with the identical `BatchCompletion` result shape. Results are keyed
by `custom_id` and returned in submission order regardless of provider
ordering. Batch jobs are offline by design: they bypass the per-request
LoopBudget and cost-control middleware — callers own their own budgets.

### Gen AI metrics (semconv)

Every LLM call (plain, structured, streaming) emits the OTel Gen AI
semantic-convention Prometheus metrics `gen_ai_client_token_usage`
(input/output histograms) and `gen_ai_client_operation_duration_seconds`,
labeled by `gen_ai_provider_name` (formerly `gen_ai_system` — see
[the deprecation notes](observability-module.md#genai-semantic-conventions-genai_semconvpy))
and `gen_ai_request_model` — standard dashboards
light up without bespoke queries. Calls to models in the pricing table also
emit `gen_ai_client_cost_usd_total` (estimated USD, extension metric — no
semconv name for cost exists yet), which powers the "LLM Cost (USD)" panel in
`grafana/dashboards/agentic-metrics.json`; the token panel there queries the
`gen_ai_*` metrics, not the legacy `mas_llm_*`/`llm_tokens_total` family.

### Per-plugin span attribution

Every LLM span also carries `baselith.plugin` — the plugin the call was made on
behalf of, or nothing at all when the call is not running for one. The value
comes from the request context, which is already bound by the time a generation
starts: the plugin-context middleware sets it for every request routed to a
plugin, and the orchestrator sets it around an intent dispatch.

It matters because without it a reader of the traces could see that *something*
spent tokens without seeing who. That is the difference between a per-plugin
cost view — or an agent topology — that covers the whole deployment and one
that covers only the work the orchestrator happens to mediate.

The lookup is best-effort by design: it is wrapped so that a context backend
failing can never fail a completion. When it cannot resolve a plugin the span
simply omits the key, and nothing is logged, because a failure here costs the
caller nothing and would otherwise fire once per completion.

### OpenInference span enrichment (Phoenix/Arize)

The same LLM spans that carry the `gen_ai.*` attributes can additionally carry
**OpenInference** attributes, the naming scheme LLM-observability backends
like Arize Phoenix key on. Opt in with `BASELITH_OPENINFERENCE_ENABLED=true`
and `generate_response` / `stream_response` add `openinference.span.kind=LLM`,
`llm.model_name`, `llm.provider` and
`llm.token_count.prompt`/`.completion`/`.total` to each span
(`baselith/core/observability/openinference.py`, wired in
`baselith/core/services/llm/_generation.py` and `_streaming.py`) — the existing OTLP
exporter then feeds a Phoenix-style backend directly, with no second
telemetry pipeline.

Capturing the actual text (`input.value`/`output.value`, truncated to
`MAX_CONTENT_CHARS = 4096`) is a **separate** opt-in,
`BASELITH_OPENINFERENCE_CAPTURE_CONTENT=true`, because prompts routinely carry
user PII. Streaming spans capture the prompt side only — the completion text
is not retained chunk-by-chunk. See
[Observability › OpenInference enrichment](observability-module.md#openinference-enrichment-openinferencepy).

### Provider & Model Selection

`LLMService` reads its provider and model from configuration — they are **not**
constructor arguments. The constructor only controls caching and cost tracking:

```python
from baselith.core.services.llm import LLMService
from baselith.core.services.llm.cost_control import CostTracker

# Provider/model come from LLMConfig (env LLM_PROVIDER / LLM_MODEL, etc.)
llm = LLMService(
    cost_tracker=CostTracker(max_tokens=100_000),
    enable_cache=True,
    enable_semantic_cache=False,
    semantic_threshold=0.85,
)
```

Switch providers (OpenAI, Anthropic, Gemini, Ollama, vLLM, HuggingFace) via `LLM_PROVIDER` /
`LLM_MODEL` in the environment. All providers implement an async interface that
`LLMService` invokes via `await`.

#### OpenAI-compatible endpoints (`LLM_API_BASE`)

`OpenAIProvider` accepts an optional `base_url`, and the provider factory
forwards `LLMConfig.api_base` (env `LLM_API_BASE`) when `LLM_PROVIDER=openai`
— so the default provider can be any OpenAI-compatible *hosted* gateway: an
Azure OpenAI gateway, LiteLLM, OpenRouter. Left unset (`None`), the SDK
default (`api.openai.com`) applies. A self-hosted vLLM server has its own
provider (below).

```python
from baselith.core.services.llm.providers.openai_provider import OpenAIProvider

provider = OpenAIProvider(
    api_key="sk-...",
    base_url="https://litellm.internal/v1",   # LiteLLM / gateway
)
```

`LLM_API_BASE` remains the endpoint of the *default* provider only — a policy
or fallback stage that switches provider resolves the endpoint that belongs to
the provider actually called, via `api_base_for` (see
[Central Per-Plugin LLM Policy](#central-per-plugin-llm-policy)).

#### OpenAI Responses API (`LLM_OPENAI_API`)

The `openai` provider speaks Chat Completions by default. `LLM_OPENAI_API=responses`
makes it speak the Responses API instead (`LLMConfig.openai_api`, values `chat`
and `responses`, default `chat`). Nothing else changes for the rest of the stack:
the provider keeps its name (`openai`), key, `LLM_API_BASE`, error taxonomy and
circuit breaker (`openai_provider`, so a fallback chain that skips an open
`openai` stage still sees it), and a fallback stage `openai:<model>` follows the
same setting. With the default, `create_provider` returns the same
`OpenAIProvider` as before and `client.responses` is never touched.

```env
LLM_PROVIDER=openai
LLM_OPENAI_API=responses
```

| | `chat` (default) | `responses` |
| --- | --- | --- |
| Provider class | `OpenAIProvider` | `OpenAIResponsesProvider` (subclass, imported only when selected) |
| Endpoint | `/v1/chat/completions` | `/v1/responses` |
| System prompt | leading `system` message | `instructions` |
| Tool definition | nested `function` object, `strict` only when set | flat, `strict` **always sent explicitly** (omitted, the Responses API tries strict mode and silently falls back) |
| Structured output | `response_format` | `text.format` (`json_schema`; `json_object` for JSON mode) |
| Output cap | `max_completion_tokens` | `max_output_tokens`, which **includes reasoning tokens**; values below the API floor of 16 are raised to 16 |
| Per-call `effort` hint | ignored | mapped to `reasoning.effort` |
| State | none | none: every call sends `store=false` and never a `previous_response_id` |
| Streamed agent turns | yes | no, see below |

**Stateless, with the reasoning replayed.** A reasoning model's tool loop only
works when the reasoning items it returned come back with the tool results. The
provider keeps each response's complete `output` list, exactly as the API
returned it, in one carrier `ThinkingBlock` (payload type `responses_output`)
placed first in the assistant `Message` that `generate_messages` returns, next to
the ordinary `TextBlock` and `ToolUseBlock`s the agent loop reads. On the next
request those items are sent back verbatim and the message's own text and tool
blocks are skipped, since they describe the same items. The carrier is replayed
only to the model that produced it; a different model, a history compacted with
`strip_thinking`, a turn rebuilt from durable storage, or a turn that came from
another provider is rebuilt from its neutral blocks (`function_call` and
`function_call_output` items correlated by `call_id`, no reasoning), which is
always valid and loses only the reasoning. The carrier holds encrypted
reasoning: it is persisted like any thinking block, counted by history
compaction, and never logged. History compaction rewrites earlier turns, and
OpenAI documents that on newer models an edit before a reasoning item makes the
API drop that reasoning (it does not reject the request).

The carrier is private to this provider: the Anthropic mapping only replays
`thinking` and `redacted_thinking` payloads, so a fallback to Anthropic drops
it, and Chat Completions ignores it.

**Effort.** The per-call `effort` hint (`generate_response(effort=...)`, the
`effort` of `generate_messages`, or one derived from `task_category`) becomes
`reasoning.effort`; Chat Completions never sends it. A `reasoning_effort` kwarg
passed by the caller wins over the hint, and the hint wins over the provider
default `LLM_OPENAI_REASONING_EFFORT`. Nothing is sent to gpt-3, gpt-4 or chatgpt
models. Whether a given model accepts a given value is the model's rule (some
reject `none` or `minimal`); a rejected value is an HTTP 400, classified as a
client error and not retried.

| `effort` | `reasoning.effort` |
| --- | --- |
| `off` | `none` |
| `low`, `medium`, `high`, `xhigh` | the same value |
| `max` | `xhigh` (which models take `max` is per model, so the portable value is sent) |

**Results.** Text comes from the `output_text` parts of `message` items and tool
calls from `function_call` items (their `arguments` JSON string is parsed, with
the same `_raw` fallback as Chat Completions). Usage splits `input_tokens` into
fresh input and cached input (`input_tokens_details.cached_tokens`, a cache read)
and takes `output_tokens` whole: reasoning tokens are already inside it and are
billed as output. `cache_write_tokens` is not mapped, because how it is billed is
not documented. Stop reasons: a completed response is `tool_use` when it holds a
`function_call` and `end_turn` otherwise; `incomplete` is `max_tokens`
(`max_output_tokens` can be spent on reasoning before any text, so a small cap
yields an empty answer more often than on Chat Completions) and so follows the
usual truncation policy; a `refusal` part, or `incomplete` for `content_filter`,
is `refusal`.

**Errors.** SDK exceptions map through the same table as Chat Completions
(429 to `LLMRateLimitError`, 5xx to `LLMServerError`, other 4xx to
`LLMClientError`, connection and timeout errors). A response whose `status` is
`failed` arrives inside a successful HTTP call and is raised from its
`error.code`: `rate_limit_exceeded` as `LLMRateLimitError`, `server_error` as
`LLMServerError`, the request-rejection codes (`invalid_prompt`, the image codes,
`bio_policy`, `data_residency_mismatch`) as `LLMClientError`, anything else as
`LLMProviderError`. Both kinds count against the `openai_provider` breaker the
same way; a rejected request is breaker-neutral. A response left `cancelled`,
`queued` or `in_progress` is an error.

**Streaming.** Plain text streaming (`generate_response_stream`, backed by
`generate_stream`) works: text arrives as `response.output_text.delta` events,
and the final `response.completed` event supplies the exact usage and stop
reason through the same reader as a buffered call. Streaming a turn that
carries tools is **not implemented**: `OpenAIResponsesProvider` declares
`supports_streaming_tools = False`, so `generate_messages_stream` is never used
by the agent loop and raises `NotImplementedError` if called directly. Agent
turns therefore run buffered, and `on_text` receives nothing until the turn is
done (the whole answer is returned at once, as for any provider without
streaming tools). Provider-side state (`previous_response_id`), the built-in
tools (web search, file search, code interpreter, MCP) and background mode are
not used.

**Endpoint requirement.** A custom `LLM_API_BASE` (a gateway, LiteLLM, Azure)
must itself serve `/v1/responses`; many OpenAI-compatible servers only serve
Chat Completions, and the failure is an ordinary 404, a client error.

!!! warning "Not exercised against the live API in CI"
    The test suite builds every response with the installed SDK's own
    `Response.model_validate` from fixtures shaped like the documented API and
    drives the provider through a fake client; it needs no key and never calls
    OpenAI. It proves the request shapes, the mapping and the replay logic, and
    that every request validates against the SDK's request types. It cannot
    prove that the live service accepts a replayed turn (the pairing rules for
    reasoning and function-call items are not documented in full). Make one live
    smoke call before enabling `LLM_OPENAI_API=responses` in production: a tool
    round trip on a reasoning model, with the second request carrying the first
    response's items.

A smoke script for that check (one tool round trip, the second request replaying the first response; it reads `OPENAI_API_KEY`):

```python
import asyncio, os

from baselith.core.services.llm import LLMToolSpec, Message, ToolResultBlock
from baselith.core.services.llm.messages import message_from_result
from baselith.core.services.llm.providers.openai_responses_provider import (
    OpenAIResponsesProvider,
)

tool = LLMToolSpec(
    name="get_weather",
    description="Current weather for a city",
    parameters={
        "type": "object",
        "properties": {"city": {"type": "string"}},
        "required": ["city"],
    },
)


async def main(model: str) -> None:
    provider = OpenAIResponsesProvider(api_key=os.environ["OPENAI_API_KEY"])
    history = [Message.user("What is the weather in Rome? Use the tool.")]
    first = await provider.generate_messages(history, model, tools=[tool])
    assert first.tool_calls, "the model did not call the tool"
    history.append(message_from_result(first))
    history.append(
        Message.tool_results(
            [ToolResultBlock(first.tool_calls[0].id, "21 C, clear")]
        )
    )
    second = await provider.generate_messages(history, model, tools=[tool])
    print(second.text, second.usage)
    await provider.close()


asyncio.run(main("<a reasoning model your key can reach>"))
```

#### vLLM (`LLM_PROVIDER=vllm`)

`VLLMProvider` talks to a self-hosted `vllm serve` over its OpenAI-compatible
API. It reuses the OpenAI request path — native tool calling, structured output
via `response_format` json_schema (enforced server-side by guided decoding),
streaming with an exact terminal usage chunk — and fixes what reaching vLLM
*as* `openai` got wrong:

| Concern | As `openai` + `LLM_API_BASE` | As `vllm` |
| ------- | ---------------------------- | --------- |
| API key | mandatory (a fake one) | optional; `EMPTY` is sent for a keyless server |
| Circuit breaker | `openai_provider` — a GPU outage opened the hosted OpenAI stage too | `vllm_provider`, its own |
| Cost | unpriced → `UNKNOWN_PRICE` (100 $/M) | `vllm/<model>` priced at zero, tokens still metered |
| Errors | reported as OpenAI's | reported as vLLM's |
| Startup check | none | `GET {LLM_VLLM_API_BASE}/models`: server up, key accepted, model served |

```bash
# Server side
vllm serve Qwen/Qwen3-8B --served-model-name qwen3-8b \
    --enable-auto-tool-choice --tool-call-parser hermes --api-key "$VLLM_API_KEY"

# Framework side
LLM_PROVIDER=vllm
LLM_MODEL=qwen3-8b                        # must match --served-model-name
LLM_VLLM_API_BASE=http://gpu-host:8000/v1 # /v1 is appended when missing
LLM_VLLM_API_KEY=                         # the server's --api-key; empty = keyless
LLM_VLLM_NATIVE_TOOLS=true                # false without --enable-auto-tool-choice
```

- **Several servers, one per model (`LLM_VLLM_ENDPOINTS`).** A vLLM server
  serves one model, so a second model is a second server on another port. List
  them once — `LLM_VLLM_ENDPOINTS=http://gpu:8002/v1,http://gpu:8003/v1` — and
  name models, never ports: `baselith.core.services.llm.vllm_endpoints` reads each
  server's `GET {LLM_VLLM_API_BASE}/models` (cached 60 s; a model missing from the cache forces
  one refresh, so a newly started model is found on the next call) and routes
  every call to the server serving its model. The provider keeps one client
  per server; plugins holding their own SDK receive, through
  `resolve_governed_client_config`, the `/v1` root of the server that serves
  their pinned model (per scope). A server that does not answer is skipped
  (its last good catalog keeps routing for five minutes, then the server is
  treated as unreachable until it answers again), a model on two servers goes to the
  first listed, and a model no reachable server serves fails with the list of
  what is served. `LLM_VLLM_API_BASE` is the one-server form and joins the
  list; with a single server nothing is probed on the request path. URL
  handling (`normalize_vllm_base_url`, `VLLM_NO_KEY`) lives in
  `baselith.core.services.llm._vllm_url`, which imports no provider — the
  endpoint registry and the startup preflight use it, so a deployment on another
  provider never imports the OpenAI SDK at boot; `vllm_provider` re-exports both
  names. The
  startup check probes every server; a model is *missing* only when every
  server answered and none serves it (otherwise it is *unverified*).
- **The endpoint is required.** There is no default: vLLM's `:8000` is also
  where this backend listens, so a guessed `localhost:8000` would call the
  framework itself. `LLM_API_BASE` is honoured only when `vllm` is the default
  provider; a policy pin or fallback stage (`LLM_FALLBACK_CHAIN=openai:gpt-6-luna,vllm:qwen3-8b`)
  reads `LLM_VLLM_API_BASE`.
- **Only the dedicated key is ever sent.** `LLM_VLLM_API_KEY` (or
  `VLLM_API_KEY`, the variable the server itself reads); `LLM_API_KEY` is
  ignored for vLLM even when it is the default provider, because that field
  also answers to `LLM_OPENAI_API_KEY` and a hosted OpenAI key must never
  reach a self-hosted box. No dedicated key means a keyless request.
- **Tool calling is a server flag.** Without `--enable-auto-tool-choice` and a
  `--tool-call-parser` matching the model, set `LLM_VLLM_NATIVE_TOOLS=false`:
  tool use then goes through prompt coercion instead of a rejected request.
  That holds for the message path too (`generate_messages`, which every
  `baselith.core.agent.Agent` turn takes): a turn that offers tools or carries tool
  blocks is rendered as a transcript and coerced, so no `tools`/`tool_choice`
  ever reaches the server, while a tool-free turn still goes out as messages.
  A message-path fallback-chain stage in that state is skipped on a turn that
  offers tools (tool history alone is sent as ordinary messages, which a
  parserless server accepts). The coerced call itself fails over through the
  text chain.
- **JSON mode turns thinking off.** A `json_mode` call (the coercion path uses
  it) adds `extra_body.chat_template_kwargs.enable_thinking=false`, merged with
  any `extra_body` the caller passed; a caller that sets `enable_thinking`
  keeps its choice. Without it a thinking template (Qwen3) opens `<think>` and
  `json_object` decoding forces the reasoning inside the JSON.
- **vLLM-only sampling parameters** (`top_k`, `min_p`, `repetition_penalty`,
  `chat_template_kwargs` — e.g. `{"enable_thinking": false}` for Qwen3) travel
  in `extra_body`, forwarded untouched.
- **No image generation**: `generate_image` raises before any request.
- **Answers, not reasoning.** A thinking model (Qwen3, DeepSeek-R1) on a server
  started **without `--reasoning-parser`** returns its reasoning inside the
  answer — no opening tag, the reasoning closed by `</think>`, then the answer.
  `baselith.core.services.llm.reasoning_text` drops it: `strip_reasoning` for whole
  answers, `ReasoningStreamFilter` for streams (it holds text back until the
  `</think>` or the end of the stream, and stops holding back as soon as the
  server streams a separate `reasoning_content`). The provider applies both; a
  plugin with its own OpenAI client applies them to its vLLM path. Start the
  server with `--reasoning-parser <qwen3|deepseek_r1|…>` — that is the real
  fix, and with it the filter is inert.

#### Anthropic serving backends (`LLM_ANTHROPIC_BACKEND`)

The Anthropic provider serves the same models through three backends
(`LLMConfig.anthropic_backend`, default `"api"`), selected without a code
change and without an OpenAI-compatible gateway in between:

| Backend | SDK client | Credentials |
| ------- | ---------- | ----------- |
| `api` (default) | `AsyncAnthropic` | `ANTHROPIC_API_KEY` — required |
| `bedrock` | `AsyncAnthropicBedrock` | AWS credential chain (SigV4) — **no Anthropic key** |
| `vertex` | `AsyncAnthropicVertex` | Google ADC — **no Anthropic key** |

The "Anthropic API key is required" constructor check applies **only** to the
`api` backend; `bedrock`/`vertex` accept `api_key=None` and authenticate
through the cloud's own credential chain. An unknown backend raises
`LLMProviderError` at construction. All three clients are built by
`baselith/core/services/llm/providers/_anthropic_client.py` with the same discipline
as the rest of the stack: `max_retries=0` (the service owns retries) and an
explicit `httpx.Timeout` (no 600 s SDK default).

Region/project configuration is optional — each field, when unset, defers to
the Anthropic SDK's own environment resolution:

| Env | Backend | Unset falls back to |
| --- | ------- | ------------------- |
| `LLM_ANTHROPIC_BACKEND` | — | `api` |
| `LLM_ANTHROPIC_AWS_REGION` | `bedrock` | the SDK's `AWS_REGION` |
| `LLM_ANTHROPIC_VERTEX_PROJECT` | `vertex` | `GOOGLE_CLOUD_PROJECT` |
| `LLM_ANTHROPIC_VERTEX_REGION` | `vertex` | `CLOUD_ML_REGION` |

```env
LLM_PROVIDER=anthropic
LLM_ANTHROPIC_BACKEND=bedrock
LLM_ANTHROPIC_AWS_REGION=eu-west-1   # or leave unset and export AWS_REGION
```

The configured `LLM_MODEL` string is passed to the selected backend as-is, so
it must use that backend's model naming (Bedrock model IDs / Vertex model
names for the cloud backends).

#### Beta features and gateway headers

Two optional settings reach every Anthropic request. Both default to empty,
which keeps today's behaviour exactly: the stable Messages endpoint, no beta
header, no extra header.

| Env | Value | Effect |
| --- | ----- | ------ |
| `LLM_ANTHROPIC_BETAS` | comma-separated list or JSON array of beta flags | Requests go through the SDK's beta Messages endpoint and carry the flags in the `anthropic-beta` header. A per-call `betas=` is merged on top. |
| `LLM_ANTHROPIC_EXTRA_HEADERS` | JSON object of string header values | Added to every request (gateway routing, cost attribution). A per-call `extra_headers=` wins on a name clash. |

```env
LLM_ANTHROPIC_BETAS=files-api-2025-04-14,context-1m-2025-08-07
LLM_ANTHROPIC_EXTRA_HEADERS={"X-Gateway-Route": "team-a"}
```

Header values may be gateway credentials, so the setting is a `SecretStr` and
the provider keeps each value wrapped, unwrapping it only when the request is
built; nothing logs them. A value that is not a JSON object of strings fails
provider construction with an error that never quotes it. The settings apply to
the Anthropic provider only (a fallback stage on another provider never sees
them). On the `bedrock` and `vertex` backends the flags travel the same way, and
the cloud decides whether it accepts them.

!!! note "Cloud-auth dependencies"
    The Anthropic SDK resolves cloud credentials lazily at request time via
    `boto3`/`botocore` (Bedrock) or `google-auth` (Vertex). Install the
    matching package extra — `pip install "baselith-core[bedrock]"` or
    `pip install "baselith-core[vertex]"` (thin wrappers over the SDK's own
    `anthropic[bedrock]` / `anthropic[vertex]` extras); the default `api`
    backend needs neither.

!!! note "Credential handling"
    Each provider stores its API key as a `SecretStr` internally and unwraps it
    only at the SDK client boundary (`AsyncOpenAI(api_key=...)`,
    `AsyncAnthropic(api_key=...)`, `InferenceClient(token=...)`). The plaintext
    is never held as a bare instance attribute, so a provider captured in a
    traceback or Sentry frame does not leak the key. Constructors accept either
    a raw `str` or a `SecretStr`.

### Central Per-Plugin LLM Policy

`get_llm_service()` is **context-aware**: an operator can pin, per plugin, which
provider and/or model the shared funnel serves it — without the plugin changing
a line of code. Three framework pieces compose the mechanism:

1. **Plugin identity context** — `baselith.core.context.get_current_plugin()`. Bound only
   at framework chokepoints, never self-declared: the pure-ASGI
   `PluginContextMiddleware` attributes each HTTP request to the plugin owning
   its route (router prefix, then mounted sub-app), and the orchestrator binds
   the owner of an intent's flow handler around dispatch
   (`PluginRegistry.get_flow_handler_owner`).
2. **Policy seam** — `baselith.core.services.llm.set_plugin_llm_policy_resolver`. An
   admin-facing plugin registers a resolver at activation;
   `resolver(plugin_name)` returns a `PluginLLMPolicy(provider=..., model=...)`
   to pin that plugin's routing, or `None` to keep the deployment default. Like
   the tenancy-override seam, core never imports the policy source — the
   Sacred-Core boundary stays intact, and with no resolver registered behaviour
   is byte-for-byte the default.
3. **Policy-aware resolution** — `get_llm_service()` returns the config-default
   singleton, unless the bound plugin has a policy: then it returns a cached
   `LLMService` clone built for the pinned `(provider, model)` pair, sharing
   the central config's timeouts, caching and cost accounting.

Every provider takes `request_timeout` and `connect_timeout` from the
`LLMConfig` its service was built with — Ollama included. A caller that builds
`LLMService(config=LLMConfig(..., request_timeout=600))` for a slow local model
gets that deadline; Ollama used to read the process-wide `LLM_REQUEST_TIMEOUT`
instead, so a long structured generation on a large local model was cut off at
the global default however long its own config allowed. A provider built
directly with no explicit timeouts still falls back to the global values.

```python
from baselith.core.services.llm import PluginLLMPolicy, set_plugin_llm_policy_resolver

# resolver(plugin_name) -> PluginLLMPolicy | None (cheap, cached, never raises)
set_plugin_llm_policy_resolver(my_policy_lookup)
```

Resolution rules (unless the policy is `strict`, all fail **open** to the default
service — governance must never break LLM availability):

- A pinned **model** is governance, not a hint: it also wins over the plugin's
  own per-call `model=` overrides (string, streaming and structured paths).
- A pinned **provider** requires an explicit model when it differs from the
  default provider (the default model belongs to the default provider); a
  cross-provider pin without a model is ignored.
- **`PluginLLMPolicy(strict=True)`** turns the pin from a preference into a rule, for a
  plugin whose data may go to one provider only. The pin is served as written or the call
  fails with `PinnedProviderUnavailableError`: an unsupported provider, a missing
  credential or a missing model no longer falls back to the default, and the configured
  fallback chain is not used. Voice calls on an OpenAI-type provider follow it too. The
  flag travels with queued jobs. The default is `False`.
- An unsupported provider, a resolver error, or an unusable target (e.g.
  missing credentials) degrades to the deployment default.
- A **resolver that raises** is logged as an error, `llm_policy_resolver_failed`, with the
  plugin name and the traceback. If its last answer for that plugin was a strict pin, the
  call fails with `PinnedProviderUnavailableError`; a job queued meanwhile carries that
  last pin. Any other plugin keeps working on the default. One limit: the last answer is
  remembered per process, so until the resolver has answered once for a plugin nothing says
  that its pin is strict, and the call uses the default.

**Background jobs carry the pin with them.** Most jobs run with no plugin started,
so the resolver an admin plugin installs at activation does not exist there —
resolution in a worker would always answer "no policy", and a plugin pinned to
one provider would have its HTTP calls served by that provider and its queued
work by the deployment default. The same plugin, two different models, with
nothing on screen to say so. So the enqueuing side (where the resolver lives)
records the resolved policy on the job alongside its tenant and owning plugin
(`baselith.core.task_queue.scheduler.ambient_job_meta`), and `TenantAwareWorker`
restores all of it for the duration of the job
(`baselith.core.services.llm.policy.bind_llm_policy`). A live resolver always wins over
the carried policy, so a process that *does* host plugins keeps resolving
fresh. One consequence worth knowing: a self-rescheduling chain re-stamps what
it is running under, so it keeps the pin that was in force when the chain
started until it is restarted.

Credentials are **never** part of a policy. The primary `LLM_API_KEY` belongs
to the default `LLM_PROVIDER`; policy-routed providers read their dedicated
config fields — `LLM_ANTHROPIC_API_KEY`/`ANTHROPIC_API_KEY`, `OPENAI_API_KEY`,
`LLM_HUGGINGFACE_API_KEY`/`HF_TOKEN`, `LLM_VLLM_API_KEY`/`VLLM_API_KEY`
(`baselith.core.services.llm.runtime.api_key_for` resolves the lookup;
`provider_configured` reports which providers a policy may pin). Ollama stays
keyless; vLLM is keyless-capable and counts as configured once
`LLM_VLLM_API_BASE` names its server. A vLLM key may also arrive through the
credential seam (an operator storing it from an admin console): the provider
sends `LLM_VLLM_API_KEY` first, else that stored key, and the startup probe
and governed clients use the same one.

**Endpoints are per-provider too.** `LLM_API_BASE` is the endpoint of the
*default* `LLM_PROVIDER` — it is not a global base URL. A policy (or a fallback
stage) that switches provider must not inherit it: an OpenAI-compatible gateway
serves nothing on Ollama's `/api/chat`, so a call aimed there stalls until the
request timeout and then reports a timeout — a misconfiguration wearing the
costume of a slow model. `baselith.core.services.llm.runtime.api_base_for` resolves the
endpoint that belongs to the provider actually being called, and every seam that
builds a provider client goes through it (the policy clone, the governed-client
config, each fallback-stage clone, and the Ollama provider's own fallback).

For Ollama the order is widest to narrowest: `LLM_OLLAMA_API_BASE` (the
dedicated field, mirroring how a dedicated `<provider>_api_key` outranks the
primary one), then `LLM_API_BASE` **only when Ollama is the deployment
default**, then `OLLAMA_HOST` (the SDK's own convention — last, because it is
often exported machine-wide and must not shadow an explicit configuration
choice), then `http://localhost:11434`. So a deployment running a hosted
default *and* a local box side by side sets `LLM_OLLAMA_API_BASE` and leaves
`LLM_API_BASE` to the hosted provider.

A credential left **blank** — `ANTHROPIC_API_KEY=` in a `.env`, or one holding
only whitespace — counts as *unset*, not as an empty key: `provider_configured`
reports the provider as unconfigured instead of advertising a pin that would
only fail at the first call. Blank values are also skipped during alias
resolution, so an empty `LLM_ANTHROPIC_API_KEY=` line does not shadow a real key
supplied under the SDK-standard `ANTHROPIC_API_KEY`.

When central configuration carries nothing for a provider, `api_key_for` makes
one last call: `baselith.core.services.llm.credentials.resolve_llm_credential`. That is a
registration seam — like the policy resolver, core exposes it and never imports
whatever fills it — so a deployment can let an operator supply a missing key
from an admin surface without the environment ever losing precedence. The
resolver is reached only on the path where configuration already yielded
nothing, so a key present in the environment can never be displaced by a stored
one. It must be cheap and total: any failure degrades to "no stored credential",
and with no resolver registered behaviour is identical to a deployment without
a credential store. Credentials still never live in an LLM *policy* — a policy
names a provider, the credential seam supplies its key.

`api_key_from_config` is the configuration-only half of the same lookup: it
never consults the seam, so an admin surface can ask "does the deployment
already carry this key?" without a stored key making the provider look
deployment-managed.

Gemini is pinnable too, but its SDK is an optional extra
(`pip install "baselith-core[gemini]"`) imported lazily at first use, so
`provider_configured` additionally requires `google-genai` to be importable —
a key alone would otherwise advertise a pin that fails on the first call.

**The pin is read at call time, not when the service is fetched.** A service
issued by `get_llm_service()` — the default singleton or a policy clone, and
therefore also the one dependency injection hands out — re-resolves the pin on
every call (`generate_response`, `generate`, `generate_messages`,
`generate_response_stream`, and the module-level `generate_image`,
`generate_batch`, `generate_stream_events`, `generate_typed`) and forwards the call to the
service that pin selects for whoever is calling. A plugin that keeps the
service it got at load time — an agent, a flow handler, a DI-injected client —
therefore follows the console: the pin decides for the plugin bound to the
call, and a re-pin applies to the next call with no restart. Before this, such a
plugin ran on whatever was in force when it fetched the service (usually the
deployment default, since nothing is bound while plugins load). Services built
from an explicit `LLMService(config=...)` are not re-routed (see below).

!!! warning "Scope: the shared funnel only"
    A policy governs LLM calls that reach a provider through
    `get_llm_service()`. Code constructing its own `LLMService(config=...)`,
    using a provider class directly, or bundling its own SDK/keys is not
    intercepted — by design: an explicit config is a deliberate opt-out.

#### Governed clients for plugins that hold their own SDK

Some plugins keep their own provider SDK client (an OpenAI-compatible or native
Ollama client) because they depend on features the shared funnel does not model
— schema-constrained decoding, Ollama `think` / reasoning effort, per-role model
splits, in-process embeddings. Routing them through `get_llm_service()` would
drop the feature, so instead they resolve the *effective* routing for their
plugin and point their own client at that governed target:

```python
from baselith.core.services.llm import resolve_governed_client_config

gov = resolve_governed_client_config("my-plugin")   # None ⇒ keep your own defaults
if gov is not None and gov.speaks_openai:            # openai or vllm
    base_url, api_key, model = gov.api_base, gov.openai_key(), gov.model
    # build the plugin's own OpenAI client pointed at (base_url, api_key)
    # and use `model` as the default model.
```

**vLLM through a plugin's own SDK.** vLLM speaks the OpenAI protocol, so an
engine that bundles an OpenAI client can serve a vLLM pin — and must, or the pin
is dropped while the console reports the plugin as pinned.
`GovernedClientConfig.speaks_openai` is true for `openai` and `vllm`
(`OPENAI_WIRE_PROVIDERS`); for `vllm`, `api_base` already arrives as the `/v1`
root, and `openai_key()` returns vLLM's own key or the `EMPTY` placeholder the
OpenAI SDKs require for a keyless server. Never substitute the engine's own
OpenAI key: it belongs to api.openai.com.

`resolve_governed_client_config(plugin_name)` returns a `GovernedClientConfig`
(`provider`, `model`, `api_key: SecretStr | None`, `api_base`) — exactly the pin
the funnel would apply — or `None` when the plugin is unpinned, the pin is a
cross-provider switch without a model, or resolution fails (fail-open: keep the
plugin's own defaults). It exposes the same policy the funnel obeys as plain
config; credentials still come only from central `LLMConfig`. A plugin whose SDK
cannot reach `gov.provider` (e.g. an OpenAI/Ollama-only engine pinned to
`anthropic`) should ignore it and fall back to its own default. Governance sets
the plugin's *default* provider/model; explicit per-call/per-role overrides
inside the plugin remain the plugin's choice.

#### Endpoints for clients that speak the wire protocol directly

`api_base` above is `None` for a hosted provider, because an SDK fills in its
own default. A component with no SDK at all — it talks HTTP itself because it
must see the provider's answer verbatim, like an evaluation bench recording raw
reasoning — has nothing to fill that gap, and copying the public API hosts into
a plugin is the second path to a provider that `check_no_plugin_llm_keys.py`
forbids. `direct_endpoint` resolves every provider in one place:

```python
from baselith.core.config import get_llm_config
from baselith.core.services.llm import direct_endpoint
from baselith.core.services.llm.runtime import api_key_for

config = get_llm_config()
endpoint = direct_endpoint(config, "vllm", "qwen")   # None ⇒ not reachable here
if endpoint is not None:
    # endpoint.protocol: "chat_completions" or "anthropic_messages"
    # endpoint.base_url: ".../v1" root, or the Anthropic API root
    key = api_key_for(config, endpoint.provider)     # read at call time
```

| Provider | `base_url` | Protocol |
| --- | --- | --- |
| `openai` | `LLM_API_BASE` when OpenAI is the default provider, else the public API | `chat_completions` |
| `anthropic` | `LLM_API_BASE` when Anthropic is the default provider, else the public API; `None` on `bedrock`/`vertex` | `anthropic_messages` |
| `gemini` | Gemini's OpenAI-compatible endpoint (the native SDK base is never used) | `chat_completions` |
| `huggingface` | The Inference Providers router | `chat_completions` |
| `ollama` | `ollama_root(config)` + `/v1`, resolved like `api_base_for` (default `http://localhost:11434`) | `chat_completions` |
| `vllm` | The server serving `model` among `LLM_VLLM_ENDPOINTS` (same registry as the provider), else the single server; `None` when none is configured | `chat_completions` |

The answer never carries a credential and never comes from a caller: the caller
picks a provider id from `SUPPORTED_PROVIDERS` and, for vLLM, a model the
configured servers are asked about. With several vLLM servers the call blocks
on their catalogs (cached), so run it off the event loop on a request path.

#### Named LLM scopes (per-pipeline governance)

A plugin with more than one distinct LLM pipeline can expose each for
*independent* governance by declaring named **scopes** in its manifest, so an
operator pins them separately:

```yaml
# manifest.yaml
llm_scopes:
  - id: chat
    label: Chat / RAG
  - id: ingestion
    label: Ingestion
```

These surface on `PluginMetadata.llm_scopes` (`[{"id", "label"}]`). Both seams
take an optional `scope`:

```python
resolver(plugin_name, scope)                       # policy seam
resolve_governed_client_config(plugin_name, scope) # governed-client seam
```

`resolve_plugin_llm_policy(plugin_name, scope="ingestion")` resolves the pin for
that scope; a **scope with no pin of its own falls back to the plugin's default
pin** (`scope=None`), then to the deployment default — so a single default pin
still governs every scope exactly as before. A plugin resolves each pipeline with
its scope id (e.g. its chat client calls `resolve_governed_client_config(name,
"chat")`, its ingest client `"ingestion"`). Declaring nothing, or passing no
scope, is byte-for-byte the previous single-pin behaviour, and a resolver
registered with the legacy single-argument signature is still accepted (it pins
every scope alike).

### Cost Control

```python
from baselith.core.services.llm.cost_control import CostTracker, estimate_tokens

tracker = CostTracker(max_tokens=10000)

# Estimate tokens before calling
estimated = estimate_tokens("My prompt text here")

# Track usage after calling
tracker.track_tokens(count=estimated, model="gpt-4o-mini")

# Check remaining budget
print(tracker.get_usage())
# {"tokens_used": 150, "max_tokens": 10000, "remaining": 9850}
```

Token estimation uses `tiktoken` when available (exact count per model encoding), with an intelligent character-class heuristic as fallback (different ratios for English prose, code, and CJK text). The implementation is shared via `baselith.core.utils.tokens`. The tiktoken encoder is never loaded on a running event loop (its first load reads, or downloads, the BPE file): a sync `estimate_tokens` call there starts a one-shot background load and uses the heuristic until it lands, while `estimate_tokens_async` awaits the load in a worker thread and returns the exact count. Every generation path (text, streaming, `generate()`, `generate_messages()` and the event stream) passes the resolved model id to `estimate_tokens_async` for its pre-call prompt estimate, so a `claude*` model gets the Claude tokenizer factor (1.2x the cl100k count) and, with `BASELITH_EXACT_TOKEN_COUNTING=true`, the exact count from the Anthropic token-counting endpoint.

!!! note "Enforced per-request budget"
    Beyond token tracking, each `generate_response` call charges its **real USD
    cost** (resolved from `baselith/core/models/pricing`) against the ambient per-request
    `LoopBudget`, so `LoopLimits.budget_usd` is an **enforced** cap rather than
    advisory. Models absent from the pricing table are not charged, so self-hosted
    models never abort a request on an unknown price. See
    [Orchestration › LoopBudget](orchestration.md#loopbudget-iteration-cost-token-cap).

#### Interrupted streams

A stream costs what the provider generated, whether or not anyone read it to the
end. `generate_response_stream()` and `generate_stream_events()` therefore book their
usage when the stream ends, **however it ends**: read to the last chunk, closed by the
caller, cancelled because the client disconnected, or broken by an error. Every ledger
gets the same figures once: the request budget, the tenant's spend, the token sinks
and the GenAI metrics.

| The stream ended | What is booked |
| ---------------- | -------------- |
| After the provider reported its usage | The reported figures |
| While text was arriving | An estimate of the prompt and of the text received |
| Before the first chunk, by the caller | An estimate of the prompt |
| Because the provider refused the request | Nothing |

Close a stream you stop reading, so that it is booked and its connection released at
once and not when Python collects it:

```python
from contextlib import aclosing

async with aclosing(service.generate_response_stream(prompt)) as stream:
    async for chunk in stream:
        if enough(chunk):
            break
```

A turn that takes the run over its budget is also written to the tenant's spend before
`BudgetExceededError` is raised: the provider has answered and will bill it.

#### Tenant cost budgets (cumulative spend)

The per-request `LoopBudget` caps one run; the **tenant cost budget** caps the
ambient tenant's cumulative LLM spend over calendar windows. **All five**
generation paths enforce it through the seam in
`baselith/core/quotas/cost_enforcement.py` — plain generation (`_generation.py`),
streaming (`_streaming.py`), stream events (`stream_events.py`), the
[message API](messages.md) (`message_runtime.py`) and structured output
(`structured.py`). [Vision](#vision-basic-usage), `generate_image` and
[hosted embeddings](../advanced/inference-services.md#what-a-hosted-embedder-costs)
go through the same gate and the same booking:

- **Pre-call gate** — `enforce_tenant_cost_budget(model=...)` runs before any
  provider spend (at stream start for streaming); a tenant over its
  daily/monthly USD limit gets `CostBudgetExceededError` and the span records
  `gen_ai.baselith.error=tenant_cost_budget_exceeded`. Passing `model=` also
  applies the **unknown-model cost policy here**, so a `reject`-policy
  deployment refuses an unpriceable call *before* it spends rather than after
  the provider has answered, raising `UnknownModelCostRejected` — see
  [Usage Quotas › Unknown-model pricing](quotas.md#unknown-model-pricing).
- **Post-call booking** — the turn's USD cost is booked on the tenant's
  cumulative ledger by `record_usage_cost(model, usage)` (for streaming, when
  the stream ends, also when it is [interrupted](#interrupted-streams)), which prices the **whole four-bucket record**, so a cache read is
  billed at its own tier rather than at the full input rate. Booking never
  raises: the money is already spent, and enforcement happens on the *next*
  call (post-paid metering). That is also why an unpriced model under the
  `reject` policy is a "don't meter" here rather than an error — raising after
  the provider has been paid would destroy a completed generation the user
  already owes for.
- **Fail-open** — a quota-store outage degrades to unmetered service with a
  warning, never to an LLM outage; only the budget rejection itself (and a
  configured `reject` refusal, which is not an infrastructure failure)
  propagates.

A no-op unless `QUOTAS_ENABLED=true` and a cost limit is configured
(`QUOTA_TENANT_DAILY_COST_USD` / `QUOTA_TENANT_MONTHLY_COST_USD` or a
per-tenant override). See
[Usage Quotas › Tenant USD cost budgets](quotas.md#tenant-usd-cost-budgets).

### Token-report observer seam

Every generation path (string, structured, streaming, batch events) reports its
measured input/output token counts through one funnel in
`baselith.core.services.llm._telemetry`. Consumers that need to *observe* that usage —
accounting ledgers, dashboards, per-plugin attribution — subscribe with
`register_token_sink` instead of patching internals:

```python
from baselith.core.services.llm import register_token_sink, unregister_token_sink

def my_sink(count: int, model: str) -> None:
    ...  # input reports arrive with model="input"/"input_stream"

register_token_sink(my_sink)   # idempotent
unregister_token_sink(my_sink)
```

Sinks are resolved **at call time**, so a consumer registered late (e.g. a
plugin installed during app construction) still sees every subsequent report.
They are best-effort observers: exceptions they raise are swallowed, and they
run even when the middleware budget check raises — the tokens were consumed
regardless. Do **not** monkeypatch `service._report_tokens_to_middleware`
instead: every call site imports the report function directly at import time,
so rebinding that module alias silently detaches from the real call path.

#### Billed-turn observer seam

The token reports above are what the middleware budget needs *before* and
*during* a call, but they are a poor basis for pricing: the prompt side is a
local tokenizer estimate, cached prompt tokens are folded into it (a cache read
bills at ~0.1x input), a streamed call arrives in chunks, and a batch job
reports nothing at all. A consumer that prices usage — a spend ledger, a cost
dashboard — subscribes to the usage seam instead:

```python
from baselith.core.services.llm import UsageReport, register_usage_sink, unregister_usage_sink

def my_ledger(report: UsageReport) -> None:
    report.model      # the model it is priced as ("ollama/<tag>" when local)
    report.response_model  # the id the provider returned, None when it did not say
    report.usage      # Usage: input, output, cache_read, cache_write tokens
    report.usage.embedding  # True for an embedding call (its own unknown-model rate)
    report.batch      # True when billed at the batch rate
    report.requests   # calls it stands for (a batch job's metered entries)
    report.tenant_id  # tenant bound when the turn ran, None outside one

async def my_async_ledger(report: UsageReport) -> None:
    ...                # I/O-bound sinks may be coroutines

register_usage_sink(my_ledger)   # idempotent
register_usage_sink(my_async_ledger)
unregister_usage_sink(my_ledger)
```

One report is delivered per billed turn, from `record_usage_cost` — the same
point, and the same record, the tenant cost ledger books — so a ledger built on
it agrees with the core's own. `report_external_usage` delivers one too. Sinks
run in the caller's context (the bound identity and plugin are visible), are
resolved at call time, and are best-effort: they never block or fail the call.
The bound tenant is stamped on the report as `tenant_id` before delivery (a
report built with it already set keeps it), so a sink that hands the record to
another task or process does not lose it. A sink that does I/O is an
`async def`: its coroutine is scheduled on the running loop, not awaited
inline, so the turn is never held up by the ledger (with no running loop — a
sync script — it runs to completion in place). The module holds a strong
reference to every pending sink task (the loop only holds them weakly), and
the application lifespan awaits them at shutdown with
`await drain_usage_sinks(timeout=5.0)` (from `baselith.core.services.llm.usage_sinks`):
a turn billed just before the stop signal still reaches the ledger, and a sink
still running at the deadline is cancelled and logged.

A failing sink is **not** silent: a lost ledger write is a billing gap nobody
else would notice, so each failure, sync or async, is logged at `WARNING` and
counted in `mas_usage_sink_failures_total{sink}`, labelled with the sink's
qualified name (never its `repr`, which would carry an address). Alert on any
increase. A turn with an empty record (a cache hit, a call the provider never
answered) is not delivered.

#### Reporting usage measured outside the funnel

A caller that does **not** go through this service — a plugin with a vendored
engine and its own provider client, an out-of-process child that returns its own
counts — is invisible to every sink, so each such plugin read as having spent
zero. `report_external_usage` is the seam for that measured usage:

```python
from baselith.core.services.llm import report_external_usage

report_external_usage("qwen3:8b", prompt_tokens=1200, completion_tokens=80)
# streamed completion → stream=True (selects the "input_stream" sentinel)
```

It emits the funnel's own **paired** reports in the funnel's own order — the
prompt count under `input`/`input_stream`, then the completion count under the
real model id — because consumers pair the two to reconstruct one call. Unlike
`report_tokens_to_middleware` it never raises: the tokens were already spent by
an engine this process does not gate, so a budget rejection must neither corrupt
a response that is already paid for nor swallow the second half of the pair.
The same call is also delivered to the usage sinks as one billed turn.

Report **measured** counts only (the provider's `usage` block, Ollama's
`prompt_eval_count`/`eval_count`) and report from **inside the request that made
the call** — per-plugin and per-user attribution comes from that request's
context, so a report made on a bare worker thread is filed as unattributable
unless the spawn carries the caller's context across (`contextvars.copy_context`).

#### Usage billed in a queue worker

Most queue jobs run with no plugin started, so a sink a plugin registers does not run with them:
whatever a job bills (a plugin calling the funnel from its job, or a model
measured outside it and reported with `report_external_usage`) was invisible to
every per-plugin ledger, and a plugin whose AI work runs in jobs read as having
spent nothing. `baselith.core.services.llm.usage_outbox` hands that usage to the
process that does run sinks, in two halves:

- **Worker side.** `TenantAwareWorker.perform_job` wraps each job in
  `collect_job_usage(connection)`. The work horse collects every billed turn,
  with the tenant, user and plugin the job was enqueued under, and pushes them
  to the Redis list `baselith:llm:usage_outbox` when the job ends, success or
  failure, before the work horse exits (it leaves by `os._exit`, so anything
  held only in memory would be lost). The list keeps at most 100,000 records and
  expires after 14 days, so a deployment with no consumer cannot grow Redis.
  In an [agent run](task-queue.md#what-a-worker-sets-up) the plugins are started, and a
  turn still takes this one way, so no sink counts it twice.
  `BASELITH_WORKER_USAGE_OUTBOX=false` turns the hand-off off; the sinks of an agent run
  are then called directly.
- **Consumer side.** A process that runs sinks calls
  `deliver_worker_usage()` on a timer. It drains the list (one transaction, so
  several processes share it and each turn is delivered once) and re-emits each
  turn through the ordinary sink seam with the recorded tenant, user and plugin
  bound, so a sink sees it as if the call had been made in-process.

Nothing is priced or interpreted on the way: the record is the four-bucket
`Usage` the funnel metered. A Redis failure at either end is logged and
swallowed; usage is an observation and must never fail a job or a request.

### Retry & Circuit-Breaker Layering

`LLMService._generate_with_retry` is the **single retry layer** of the LLM
stack: it retries transient failures (429, 5xx, timeouts, connection errors; 3
attempts, exponential backoff) and lets everything else fail fast. Opening a text
stream has the same three attempts for a 429 or a 5xx. Providers carry **no retry of their
own** — a provider-level blanket retry on `Exception` multiplied attempts
(up to 3×3 upstream calls per request) and pointlessly re-tried
non-transient failures such as a bad API key. Providers keep a per-provider
**circuit breaker** (`@get_circuit_breaker("<name>_provider")`): failure
isolation is a separate concern from retrying.

To keep `_generate_with_retry` the single retry owner, the provider SDK clients
(Anthropic, OpenAI) are constructed with `max_retries=0` and an explicit
`httpx.Timeout(request_timeout, connect=connect_timeout)`, so no request can hang
indefinitely and no hidden SDK retry layer multiplies attempts. Two `LLMConfig`
fields tune the timeouts:

| Field | Default | Env |
| ----- | ------- | --- |
| `request_timeout` | 120 s | `LLM_REQUEST_TIMEOUT` |
| `connect_timeout` | 5 s | `LLM_CONNECT_TIMEOUT` |

`request_timeout` counts the silence between two reads. A reply that is not
streamed is one long silence, so there it bounds the whole call. **Anthropic
replies are always read as a stream**, also when the caller waits for the
finished message (`_anthropic_create.py`): the API keeps data coming while the
model thinks, so a turn may take longer than `request_timeout`, and one that
does is no longer cut off, billed and sent again. What the stream adds:

- A turn still being written after ten minutes (longer for a very large
  `max_tokens`: an hour per 128,000 tokens) is given up and **not** retried.
- A connection that closes before the turn says why it stopped is an
  `LLMConnectionError`, not a short answer.
- An error that arrives inside the open stream is classified by its type
  (`overloaded_error`, `rate_limit_error`, …) and retried like the same error
  sent as an HTTP status.

#### One contract for every provider

Anthropic, OpenAI (both APIs), Gemini, Ollama, vLLM and HuggingFace (hosted and local)
receive and report the same things:

- **The system prompt arrives**, and with it the tool descriptions and the JSON schema
  that the prompt-coerced path writes into it.
- **Sampling parameters arrive**: `temperature`, `max_tokens`, `top_p` and `seed`, under
  the provider's own names, in plain, streamed and native structured calls.
- **Failures have one class each**: `LLMRateLimitError` for a 429, `LLMServerError` for
  a 5xx, `LLMClientError` for another 4xx, `LLMConnectionError`, `LLMTimeoutError`. What
  is retried, what moves on to the next stage of a chain and what opens the breaker
  follow from the class.
- **Usage is the provider's own count** where it reports one; the last item of a stream
  carries it.
- **A stream closed early** releases its connection.

A provider whose API has no field for a parameter is not sent one, because an unknown
field fails the whole request. That is never silent: `llm_parameter_not_supported` is
logged as a warning, once for each provider, model and parameter.
A tool or schema request to a provider without a native API raises
`NotImplementedError` when the provider is called directly; `LLMService` uses prompt
coercion instead.

| Provider | Not supported |
| -------- | ------------- |
| Anthropic | `seed`; on the families without sampling parameters also `temperature`, `top_p` and `top_k` |
| OpenAI, reasoning families | `temperature` other than 1 |
| OpenAI, `LLM_OPENAI_API=responses` | `seed` |
| Ollama | `Retry-After` on a 429 (the SDK does not pass the response headers on) |
| HuggingFace | Native tool calls |
| HuggingFace, local | Native tool calls; usage is estimated; a generation runs to its end when the caller leaves; `seed` is set for the whole process, so it repeats an answer only when one generation runs at a time |

`tests/unit/core/services/llm/test_provider_conformance.py` runs one set of checks over
all of them. Its exceptions are in `provider_conformance_exceptions.py`, next to it: an
entry for something that works fails the suite. A new provider is added to
`provider_conformance_harness.py`.

**HuggingFace models and chat messages.** Both modes send messages and let the model's
chat template render them. The hosted mode uses the chat-completion route, so the model
must be one the router, or your endpoint, serves for chat; its answer to one that is not
is a client error. In local mode a model without a chat template gets the same content
as plain text, and one whose template has no system role gets the instructions at the
start of the user message.

#### Honouring the provider's `Retry-After`

A 429 usually carries the provider's own answer to *when to come back*. Backing
off for less than that window re-sends into a closed door and, with many
providers, deepens the throttle. `_parse_retry_after(exc)` pulls the RFC 9110
`Retry-After` header off the raised provider error and
`_generate_with_retry` attaches it to the `RateLimitError` it re-raises:

```python
from baselith.core.services.llm.exceptions import RateLimitError

err = RateLimitError("429 rate_limit_exceeded", retry_after=8.0)
print(err.retry_after)   # 8.0 — None when the provider did not say
```

The retry decorator then waits exactly that long (capped by its own
`max_delay=30.0`, jitter skipped) instead of running its 1 s / 2 s curve — see
[Resilience › Server-requested delay](resilience.md#server-requested-delay-retry-after).

Three deliberate limits on what is honoured:

| Rule | Behaviour |
| ---- | --------- |
| Lookup is duck-typed | Reads `exc.response.headers`, which the OpenAI and Anthropic SDKs expose on their errors; **every** failure path returns `None` |
| Delta-seconds only | The HTTP-date form is valid per the RFC but rare from these APIs, and parsing it correctly needs the *server's* clock — a skewed one would produce a wildly wrong wait |
| Cap at `_MAX_HONOURED_RETRY_AFTER_SECONDS` (`120.0`) | A provider, or a proxy in front of it, can answer with a window long enough to pin a worker for minutes; beyond the cap the hint is ignored and the local backoff/timeout budget decides |

`None` in any of those cases is not a failure: the retry layer simply falls back
to its own exponential curve.

### Error text: what the log keeps and what a caller is told

An upstream error can quote the prompt it was sent or the credential it was called with.
So the exceptions this layer raises name the provider, the error class and the HTTP
status, and nothing the upstream wrote: `OpenAI error: BadRequestError (HTTP 400)`. The
full message is in the log. The same holds further out: see
[Orchestration › What a failed run tells its caller](orchestration.md#what-a-failed-run-tells-its-caller).

`describe_exception` (the text of the log lines) runs the upstream message through the shared
`baselith.core.observability.redaction.redact_secrets`, so a bearer token, an `api_key=`
pair or a JWT that a provider echoes back is masked. The message is cut to
4096 characters before that pass, so a megabyte error body costs a bounded
scan. It masks only the credential shapes it knows, which is why it is for logs.
`safe_error_text` keeps only the class name and HTTP status, and is what goes into an
exception message, a span attribute or a response.

### Concurrency Cap (per process)

`LLMConfig.max_concurrent_requests` (default `0` = unlimited, env
`LLM_MAX_CONCURRENT_REQUESTS`) puts a per-process `asyncio.Semaphore` around
the provider round-trip of every text path: `generate_response()`, `generate()`,
`generate_messages()` (the agent turns) and the three streaming flavours. (Image
generation is not counted.) Token budgets and rate limits bound
spend per request/minute, but nothing bounded *concurrency*: a burst of
requests opened that many provider calls at once. Two deliberate properties:

- The slot is held **only for the provider round-trip** — a retry backing off
  between attempts releases its slot, so a throttled call cannot pin capacity
  while it waits.
- The semaphore is created lazily on first use, so it binds to the running
  event loop.

The streaming paths hold a slot for the **whole stream** — from open to
close — because an open stream occupies the provider exactly like a non-streaming
call in flight. So a consumer must not start another call *between two chunks* of
a stream it is still reading: with the cap at 1 that call would wait for itself.

Waiting for a slot counts against the ambient budget's `max_seconds`: a request
that cannot get one in time ends with `BudgetExceededError`. A provider in
`LLM_FALLBACK_CHAIN` has its own cap of the same size, so a slow primary does not
take the fallback's slots.

### Call Rate Limit (opt-in)

The concurrency cap bounds calls *in flight*; `RESILIENCE_LLM_RATE_ENABLED=true`
additionally bounds calls *per window*: at most `RESILIENCE_LLM_RATE_LIMIT`
calls every `RESILIENCE_LLM_RATE_WINDOW` seconds (defaults 20 / 60), keyed by
the service's configured provider unless `RESILIENCE_LLM_RATE_PER_PROVIDER=false`.
`acquire_llm_call_slot()` (`baselith/core/services/llm/rate_limit.py`) is awaited once
per logical call on every generation path — text (after the response cache),
`generate()`, `generate_messages()`, both streaming flavours, `generate_image()`
and the Anthropic batch submission — after the tenant cost gate and before the
provider is contacted.

A call over the limit waits (non-blocking `asyncio.sleep`) for up to
`RESILIENCE_LLM_RATE_MAX_WAIT` seconds (default 30), then raises
`LocalLLMRateLimitError`, a `LLMRateLimitError` subclass with
`status_code=None`, so existing `except RateLimitError` handlers catch it. The
window is **per worker process** unless `CACHE_BACKEND=redis`, which shares it
across workers through `RedisRateLimiter`. Off by default: when disabled the
gate is a single cached-config read. Details and the full settings table:
[Resilience → LLM call rate limit](resilience.md#llm-call-rate-limit).

### Stop Reasons

`baselith/core/services/llm/stop_reasons.py` holds one stop-reason policy for
every generation path. A refusal raises `LLMRefusalError` unless the caller
passes `allow_refusal=True`. A truncated answer is logged as
`llm_response_truncated`, and on the paths that return an `LLMResult` it is
flagged `truncated=True` rather than returned as complete. Three reasons count
as truncation (`TRUNCATION_STOP_REASONS`): `max_tokens` (the output cap),
OpenAI's `length` (the same condition), and `model_context_window_exceeded`.
Claude 4.5 and later send the last one when prompt plus output filled the
context window before the requested cap was reached. The text is still
returned, so the caller decides whether a partial answer is usable.

### Extended Thinking / Reasoning Effort

The Anthropic provider supports an optional per-call **thinking budget**. Match the budget to the cognitive load of the task — hard problems benefit from a private reasoning scratchpad, while simple, high-volume calls do not (over-provisioning thinking wastes tokens and can degrade output).

It is **opt-in**: when neither `effort` nor `thinking_budget` is passed, the request carries no thinking configuration and the **provider default** applies. That default depends on the family. On the 5.x families (Opus 5, 5.5 and 5.6, Sonnet 5, 5.5 and 5.6, Haiku 5.5, Fable 5.x, Mythos 5.x) a request without `thinking` runs adaptive thinking at the family's default effort. On Opus 4.8 / 4.7 and older it means no thinking. The capability table records this as `ModelCapabilities.thinking_on_by_default`.

An explicit `effort="off"` is not the same as passing nothing. On a family where omitting `thinking` already means no thinking, it sends nothing. On a family that thinks by default it sends the smallest legal configuration: no `thinking` key and `output_config.effort = "low"`. Those families reject `{"type": "disabled"}`, and Sonnet 5.5 accepts its `between_tools` switch only under extra constraints, so the lowest effort tier is as far down as a request can go. Without this, an "off" call on a 5.x model thought at its default effort, which is harder than a `low` call. A `thinking_budget` above zero overrides `off`.

```python
from baselith.core.services.llm.thinking import resolve_thinking, EffortLevel

# Coarse effort tier → sweet-spot token budget
plan = resolve_thinking(effort=EffortLevel.HIGH, max_tokens=4096)
# plan.enabled is True, plan.budget_tokens == 12000, max_tokens grown for answer head-room

# Or pass through the provider directly
text, tokens = await provider.generate(prompt, model, effort="medium")
text, tokens = await provider.generate(prompt, model, thinking_budget=8000)
```

| Effort | Budget (tokens) | Typical task |
| ------ | --------------- | ------------ |
| `off`    | 0 (5.x families: `output_config.effort = "low"`) | Simple Q&A, classification, routing |
| `low`    | 3 000  | Writing, summarization |
| `medium` | 6 000  | Code implementation, debugging |
| `high`   | 12 000 | Security review, architecture, hard reasoning |

When enabled on a family that takes the legacy budget form, the provider sets `temperature=1` and grows `max_tokens` to leave room for the visible answer above the thinking budget (both required by the Messages API). Adaptive families get `thinking: {"type": "adaptive"}` plus `output_config.effort` instead, and never a `temperature`.

#### Effort by task category

With `LLM_THINKING_ENABLED=true`, calls that carry a `task_category` (and no
explicit `effort`/`thinking_budget`) automatically get the default tier for that
category (`baselith.core.services.llm.thinking.DEFAULT_EFFORT_BY_TASK_CATEGORY`):

| Task category | Default effort |
| ------------- | -------------- |
| `planning`, `reasoning` | `high` |
| `execution` | `medium` |
| `summarization` | `low` |
| `classification`, `embedding` | `off` |

An explicit `effort=` argument always wins. A category whose default is `off`
reaches the provider as `effort="off"` (rendered as described above), not as a
missing argument; a category not in the table sends no `effort`, so the
provider default applies. Only a real `LLM_THINKING_ENABLED=true` turns the
derivation on.

Every generation method of `LLMService` takes `effort=` and resolves it the same
way (`baselith.core.services.llm.thinking.resolve_effort`), then hands the tier to
the provider as an `effort` kwarg:

| Method | `effort=` | Derived from `task_category` |
| ------ | --------- | ---------------------------- |
| `generate_response()` | yes | yes |
| `generate()` (tools / structured output) and `generate_typed()` | yes | yes |
| `generate_messages()` (agent turns) | yes | yes |
| `generate_response_stream()` and `generate_stream_events()` | yes | no — a stream carries no category |

On `generate_messages()` the tier also survives the degraded transcript path
(a provider without the message API) and reaches every fallback-chain stage. The
Anthropic provider renders it on all four of its request builders (buffered text,
structured, message turns, streams). Only providers with a thinking API honour
the hint: Anthropic, and OpenAI when `LLM_OPENAI_API=responses` (it becomes
`reasoning.effort`, see
[OpenAI Responses API](#openai-responses-api-llm_openai_api)). OpenAI on Chat
Completions (the default) and vLLM strip it, and the selective-kwargs providers
(Ollama, HuggingFace, Gemini) ignore it, so passing `effort=` is safe whichever
provider is configured. The applied tier is recorded
on the LLM span as `gen_ai.baselith.thinking_effort`, and the text path's
response cache key includes the effort so tiers never share cached answers.

!!! note "Thinking and a forced tool choice"
    The Messages API refuses a `tool_choice` of `any` or `tool` while thinking is
    on. When a request asks for both, the Anthropic provider keeps the forced
    tool call (the contract a structured-output caller relies on) and drops
    only the `thinking` block; `output_config.effort` is untouched.

#### vLLM: thinking on or off for the deployment

A thinking model served by vLLM (Qwen3) reasons before it answers unless the
chat template is told not to. `LLM_VLLM_ENABLE_THINKING=false` makes the vLLM
provider send `chat_template_kwargs.enable_thinking=false` on every request
(plain generation, structured output, the message-history path that carries tool
calls, and both streams): the model answers directly, which is faster and
cheaper. `true` forces it on, and unset (the default) sends nothing, so the
server's own default stands. A call that sets `chat_template_kwargs.enable_thinking`
itself keeps its choice, and JSON mode still turns thinking off, because a
reasoning block forced inside a constrained JSON object garbles the reply. The
message-history and structured request builders forward `extra_body`, which is
how this reaches the server. It is separate from `LLM_OPENAI_REASONING_EFFORT`,
which is OpenAI's own parameter.

Streaming follows the same switch. A thinking model's reply can open with
reasoning the server did not parse out, so the vLLM stream normally holds text
back until a `</think>` shows where the answer starts (unless the model is listed
in `LLM_VLLM_LIVE_STREAM_MODELS`). A request with thinking off cannot carry such a
block — the template closes it in the prompt — so its stream releases text as
soon as it is clear no `<think>` opens it, instead of holding the whole answer to
the end.

---

## VectorStore Service

Semantic search and vector indexing.

### VectorStore Structure

```text
baselith/core/services/vectorstore/
├── __init__.py
├── service.py                # VectorStoreService
├── orchestrator.py           # SearchOrchestrator: retrieval, re-rank, result cache
├── embedding_cache.py        # Cached embedding generation (model-scoped keys)
├── chunking.py               # Text chunking utilities (default pipeline)
├── recursive_splitter.py     # The recursive character splitter (no LangChain)
├── splitters.py              # Document-aware splitters (markdown, python)
├── qa_splitter.py            # Question/answer chunking (one chunk per pair)
├── parent_chunks.py          # Hierarchical chunks: search small, serve the passage
├── chunking_hierarchical.py  # The same idea as building blocks with a ParentStore
├── _stale_chunks.py          # Deletes what a longer, older version left behind
├── knowledge.py              # Text-level ingest / search / delete helpers
└── providers/
    ├── qdrant_provider.py    # Qdrant implementation (default)
    └── pgvector_provider.py  # PostgreSQL + pgvector implementation
```

!!! info "Choosing a backend"
    `VECTORSTORE_PROVIDER` selects the backend: `qdrant` (default, dedicated
    vector DB) or `pgvector` (PostgreSQL with the `vector` extension —
    reuses the shared async pool, no extra service to run). Both implement
    `VectorStoreProtocol` with cosine similarity and interchangeable result
    objects (`.id` / `.score` / `.payload`), so switching is a config
    change. `pgvector` creates its tables (`vs_<collection>`, HNSW index)
    at `create_collection`; the extension must be installable in the target
    database (`CREATE EXTENSION vector`).

!!! info "How a pgvector search goes over the wire"
    Three things changed in how `PgVectorProvider.search` talks to PostgreSQL, none
    of which changes what it returns. The query vector appears three times in the
    statement (score, `ORDER BY`, `score_threshold`); the placeholders are now named,
    so psycopg sends it **once** (a 1,024-dimension vector is ~20 kB of text, so the
    request is a third of the size). The `SET LOCAL hnsw.ef_search` / `iterative_scan`
    statements ride in the message that opens the transaction
    (`BEGIN; SET LOCAL ...; SET LOCAL ...`, one round trip instead of one per statement:
    3 round trips instead of 5 against a 10 ms link, measured), and the transaction is
    committed once the rows are read. When the connection is **already inside a
    transaction** (`DB_RLS_TENANT_SCOPE=transaction` binds every checkout to one) the
    settings run in a nested transaction instead and nothing is committed, so the tenant
    binding survives. No setting is left on the session: a transaction-mode pooler may
    serve the next statement from another backend.

!!! info "Qdrant: scalar quantization and `hnsw_ef` (opt-in)"
    `VECTORSTORE_QDRANT_QUANTIZATION=scalar` creates **new** collections with int8
    scalar quantization (the searched copy of each vector is a quarter of the size,
    kept in RAM; candidates are rescored against the stored originals). An existing
    collection keeps the configuration it has: changing it is a deliberate
    `update_collection` call, never a side effect of boot.
    `VECTORSTORE_QDRANT_HNSW_EF=<n>` sets the query-time candidate list for every
    search (more recall for latency, no rebuild); a caller's own `search_params` win.
    Both default to off and then add nothing to any call. They were checked against the
    client's models only; no Qdrant server was available to measure recall or memory.

!!! warning "Existing collection width is checked, never auto-dropped"
    `create_collection` is idempotent and leaves an existing collection alone,
    so a changed embedding model or `VECTORSTORE_EMBEDDING_DIM` used to surface
    only later, as failing upserts or meaningless scores. Both providers now
    compare the live width (Qdrant collection params; the pgvector column's
    `vector(n)`) with the configured one at setup and raise
    `EmbeddingDimensionMismatchError` (a `VectorStoreError`) naming both sizes
    and the fix: set `VECTORSTORE_EMBEDDING_DIM` back to the stored width, or
    point `VECTORSTORE_COLLECTION_NAME` at a new collection and re-index. The
    collection is never dropped for you. When the vector store is a required
    resource the boot fails with that message.

!!! warning "pgvector: filtered searches and `hnsw.iterative_scan`"
    An HNSW index scan visits `ef_search` candidates and applies the `WHERE`
    clause *afterwards*. Every tenant-scoped search carries one
    (`payload @> {"tenant_id": …}`), so a tenant owning a small share of a
    collection gets a fraction of `limit`: on 60k vectors with a tenant at
    0.5% of the rows, `LIMIT 10` returned **1** hit. pgvector ≥ 0.8 can keep
    walking the graph until `limit` matches are found; the provider applies
    `SET LOCAL hnsw.iterative_scan = <VECTORSTORE_HNSW_ITERATIVE_SCAN>`
    (default `strict_order`, which keeps exact distance order) to every
    filtered search — tenant, payload filter or `score_threshold` — and the
    same query then returned 10 hits (~20 ms instead of ~4 ms). The server's
    pgvector version is probed once per provider (`pg_extension.extversion`);
    below 0.8 nothing is set, since the `hnsw.` GUC prefix is reserved there
    and an unknown parameter would fail the search. Unfiltered searches are
    untouched. `relaxed_order` is faster but may return hits slightly out of
    order; `off` restores post-filtering.

!!! info "Managed/remote Qdrant: auth, TLS, request deadline"
    Three `VectorStoreConfig` fields make a non-loopback Qdrant usable:
    `QDRANT_API_KEY` (`SecretStr`, unset by default) and `QDRANT_HTTPS`
    (default `false`) are passed to `AsyncQdrantClient` as
    `api_key`/`https`, and `VECTORSTORE_TIMEOUT_SECONDS` (default `30.0`)
    as its `timeout` — a per-request deadline, so a hung Qdrant fails fast
    into the retry/circuit-breaker wrappers instead of stalling callers
    indefinitely. Both auth fields stay unset for the local compose
    default; a remote instance without them would send unauthenticated
    plaintext traffic. `QDRANT_PREFER_GRPC` (default `false`) sends upserts and searches over
    gRPC (`VECTORSTORE_GRPC_PORT`, `6334`) instead of REST — protobuf instead of
    JSON for every 1024-dimension vector. The bundled compose files publish
    only `6333`, so enabling it there means publishing `6334` as well.

!!! info "Embedding Cache"
    The embedding cache keys are scoped by **model identifier, embedding
    dimension and document prompt** (`baselith.core.nlp.roles.cache_key`, role
    `document`) to prevent stale or cross-model hits. Switching
    `VECTORSTORE_EMBEDDING_MODEL`, `VECTORSTORE_EMBEDDING_DIM` or
    `BASELITH_EMBEDDING_DOCUMENT_PREFIX` addresses new entries; the old ones
    expire on their TTL. Upgrading to this key format re-embeds each cached
    chunk once. With `CACHE_BACKEND=redis` the vectors are stored as raw `float32`
    bytes under `<CACHE_REDIS_PREFIX>:embed:v2:<dim>` (see
    [Cache](cache.md#embedding-vectors-redisvectorcache)); the entries an earlier
    release wrote under `...:embed:<dim>` are never read. Cached embeddings now **expire**
    after `VectorStoreConfig.embedding_cache_ttl` (default 7 days, env
    `EMBEDDING_CACHE_TTL`); the backing cache applies this as its
    `default_ttl`, so cache keys never accumulate unbounded.

The index-time cache (`VectorStoreService.cache`, an `EmbeddingVectorCache`)
stores vectors the same way: raw `float32` under
`<CACHE_REDIS_PREFIX>:<tenant>:embedding:v2:<key>`. It used to write each
vector as JSON, about 19.7 kB of decimal text for 1,024 dimensions, built
and parsed on the event loop. For a batch of 2,080 chunks (cache work only,
in-process Redis stand-in):

| | JSON | `float32` |
| --- | --- | --- |
| Event loop held, write | 481 ms | 1.7 ms |
| Event loop held, warm read | 235 ms | 29 ms |
| Redis memory per vector | 19,731 B | 4,097 B |

A hit still returns a list of floats with the same values. Entries written
under `...:embedding:<key>` by an earlier release are not read again and
expire on their TTL, so the first indexing run after the upgrade re-embeds
what it finds. A Redis error is still a logged miss, never an exception.

### VectorStore Basic Usage

```python
from baselith.core.services.vectorstore import get_vectorstore_service
from baselith.core.models.domain import Document

vs = get_vectorstore_service()

# Index documents (returns the number of points written)
count = await vs.index(
    documents=[
        Document(id="doc1", content="Document content 1", metadata={"category": "tech"}),
        Document(id="doc2", content="Document content 2", metadata={"category": "tech"}),
    ],
    collection_name="documents",
)

# Vector similarity search — pass the query embedding vector
results = await vs.search(
    query_vector=query_embedding,   # Sequence[float]
    k=5,
    collection_name="documents",
    query_text="find similar documents",   # drives re-ranking and hybrid search
)

for result in results:           # Sequence[SearchResult]
    print(f"{result.document.id}: {result.score}")
```

### Hybrid Search

A vector finds text that *means* the same; it is weak on the token that means only
itself: an error code, a setting name, a part number. With
`VECTORSTORE_HYBRID_SEARCH=true` a search that knows its question (`query_text`) also
looks for its **words**, and merges the two rankings. It is off by default. The
default RAG chat, the [Knowledge API](knowledge-api.md), the workflow `RETRIEVE` node
and the MCP `search_knowledge_base` tool all pass the question, so the setting is all
they need. The raw `query_points()` / `query_points_groups()` calls, and the plugins
built on them, stay vector-only.

Measured on this documentation (123 pages, 7,086 chunks, `BAAI/bge-m3`), share of
questions with the right page among the first five results:

| Question | Vector | Hybrid |
| --- | --- | --- |
| A setting or function name | 68% | 98% |
| A section heading | 85% | 98–99% |
| A page's one-line description | 89% | 90–91% |

Names and headings contain the very words of the page, which flatters the keyword
side; the last row is the fair one for a question in the user's own words. Measure on
your own documents before relying on the gain.

**What is stored.** Each chunk gets a sparse vector of its words (title, file name
and text), weighed as BM25 does. No model is involved. An identifier is indexed whole
and in parts, so `ERR-4417` is found by the code and by `4417`; case and accents do
not matter; words are not stemmed. Of a question, the first 64 distinct words within its
first 8,000 characters are searched.

| | Qdrant | pgvector |
| --- | --- | --- |
| Where | sparse vector `lexical_v1` beside the dense one | table `lexical_v1_<collection>`, one row per chunk with its `tenant_id`, deleted with it |
| New collection | any supported server | pgvector ≥ 0.7; on an older one the collection is created without, with a warning |
| Existing collection | server and `qdrant-client` ≥ 1.18 | pgvector ≥ 0.7 |
| How rare a word is, judged within | the tenant with `qdrant-client` ≥ 1.19, else the collection | the tenant |
| Not searched | — | words found in more than 1,000 of the tenant's chunks |

**Existing collections** are not changed at boot. Until one is upgraded it is searched
by vector, and a warning says so. Upgrade it once every replica runs this release:

```bash
baselith vectorstore enable-hybrid --collection documents
```

The command reads the stored text, embeds nothing, and can be stopped and run again.
See [CLI › `vectorstore enable-hybrid`](../api/cli.md#vectorstore-enable-hybrid-add-a-keyword-index).
From then on every write keeps the index current, whatever the setting says, so
hybrid search can be switched off and on again.

**Tenants in the pgvector keyword table.** Each row carries the `tenant_id` of its
chunk, and both the ranking query and the count of how many chunks hold a word
filter on it. The terms are also salted per tenant, but the salt only spreads the
tenants' words over one shared space so that a lookup reads mostly the tenant's own
rows: it separates no one, and the column is what keeps another tenant's rows out
of a search and out of a word's count. A count that reached its limit (1,000 chunks
for a word, 10,000 for the tenant's corpus) is remembered in the process for 60
seconds, because counting a frequent word reads its whole list of rows: after a large
deletion, a word that has become rare is searched again within a minute. A keyword table that has no `tenant_id`
column (one created by an earlier release) counts as no keyword index: the
collection is searched by vector, `vectorstore status` reports `keyword_index:
false`, and writes do not update the table. Run `baselith vectorstore
enable-hybrid` on the collection again: it adds the column, fills it from each
chunk's stored payload, and indexes the chunks written meanwhile.

**What a caller sees.** Results are ordered by the merged ranking, but `score` is
still the cosine similarity to the question, as in a vector search. A relevance floor
(`CHAT_MIN_RELEVANCE_SCORE`, `min_score`, `score_threshold`) therefore keeps its
meaning, and with it one consequence: a chunk found by an exact code but far from the
question by meaning can still fall below the floor. Scores are no longer in descending
order. With re-ranking on, the cross-encoder picks from the merged candidates.

**When the keyword side fails** or takes more than two seconds longer than the vector
side, the search answers with the vector results, logs a warning, and does not cache
them.

**Cost.** The two searches run at the same time. On 100,000 chunks in PostgreSQL the
keyword one took about 23 ms for a tenant holding 95% of them and 10 ms for one
holding 5%; indexing existing chunks took 24 s, and the table took 1.6 kB per chunk of 110
words, index included. A pgvector search holds two pool connections instead of one, so
review `DB_POOL_MAX_SIZE` on a busy deployment.

Pass `lexical=False` to `create_collection()` for a collection that is never searched
by its words; agent memory and the semantic cache do. `lexical=True` indexes one
collection regardless of the setting.

### Write Durability

`index()` upserts with `wait=True`, so the call returns only once the points are
durable and searchable. This is deliberate: the same entry point backs bulk
ingestion *and* single-item memory writes (`VectorMemoryProvider.add()`), which
the agent loop may read back within the same turn. A fire-and-forget upsert
would acknowledge before the point is visible and would report only
request-level rejections, hiding post-acceptance failures. Pass `wait=False`
explicitly if a caller knowingly accepts a non-durable write.

The Qdrant provider sends an upsert in slices of 256 points (`batch_size`
overrides it), each with the caller's `wait`. One request for a whole indexing
batch (2,080 chunks of 1,024 dimensions) is a 47 MB body built in one
uninterrupted half second on the event loop, and above the 32 MB a Qdrant server
accepts by default; in slices the largest body is 5.8 MB and the longest stall
about 80 ms (measured against a stub HTTP server, not a real Qdrant). A slice
that fails leaves the earlier ones written; point ids are deterministic, so the
retry or the per-document fallback overwrites them. The pgvector provider builds
its rows (vector text and payload JSON) in a worker thread for the same reason.

`index()` reports failures through its **return value**, not by raising: an
embedding or upsert error is logged and yields a count lower than the number of
documents supplied. Callers must compare the returned count against what they
sent — `IndexingService` does, and treats a shortfall exactly like an exception.

### Deleting Documents

`delete_document()` removes every point belonging to one document ID via the
provider's `delete_by_filter`. `delete_documents(document_ids, collection_name=None, **kwargs)`
is the batch variant — a **single** filtered delete for the whole list:

```python
# One round-trip removes all chunks of all three documents
await vs.delete_documents(["doc1", "doc2", "doc3"], collection_name="documents")
```

Both providers' `delete_by_filter` accept a `list`/`tuple`/`set` as the filter
value, meaning "match **any** of these values": `QdrantProvider` builds a
`MatchAny` condition, `PgVectorProvider` a `payload @> ANY(%s::jsonb[])` containment predicate for `document_id` and `tenant_id` (the keys the service always writes as strings), so the `gin (payload jsonb_path_ops)` index serves it — the `payload->>%s = ANY(%s)` form it replaced read every row (a sequential scan, 28–170 ms against 0.16 ms on 200 000 rows). Any other key, and any negated condition, keeps the text form: containment matches only a JSON string, so it is not assumed for keys whose type the service does not control, and `NOT (payload @> …)` would match rows that lack the key.
Memory compaction relies on this — `VectorMemoryProvider.delete_many()` funnels
into `delete_documents()`, so a 1000-item compaction pays one delete round-trip
instead of 1000. Tenant isolation applies here as everywhere else: the current
`tenant_id` is injected into the filter automatically. The indexing service
clears stale documents the same way — one `delete_documents()` per 500 ids,
`INDEX_MAX_CONCURRENCY` chunks at a time; a chunk that fails keeps its ids in
the registry, so the next run retries them.

A document indexed again overwrites its chunks in place. When the new version has
fewer, the indexing service and `ingest_document` delete the rest after the write, so
text removed from a source file stops being found.

Both providers also expose `list_collections()` (a Qdrant server's collections;
the `vs_*` tables for pgvector), which the GDPR tenant purge uses to delete a
tenant's points from **every** collection with
`delete_by_filter(key="tenant_id", value=tenant)` — see
[Multi-tenancy › Tenant data purge](../advanced/multi-tenancy.md#tenant-data-purge-gdpr).

### Shutdown

`await vs.aclose()` closes the provider's client (the Qdrant `AsyncQdrantClient`;
a pgvector provider borrows the shared database pool and holds nothing).
`close_vectorstore_service()` closes and drops the process-wide instance that
`get_vectorstore_service()` hands out; the app's lifespan calls it on shutdown,
next to `baselith.core.services.llm.runtime.close_llm_services()`, which closes the
default LLM service, every per-plugin policy clone and every fallback-stage
clone once each.

### Tenant Isolation

BaselithCore enforces strict multi-tenant isolation at the service level. The `VectorStoreService` automatically extracts the `tenant_id` from the current execution context (via `get_current_tenant_id()`) and injects it into all operations:

- **Indexing**: Every vector point is tagged with the `tenant_id` in its payload.
- **Search & Retrieval**: A mandatory filter is applied to every query to ensure only the current tenant's data is visible.
- **Deletion**: Documents can only be deleted if they belong to the active tenant.

This isolation is executed **server-side** by the underlying provider (e.g., Qdrant), ensuring that data remains segmented even if internal identifiers are leaked.

!!! danger "The ambient tenant is assigned, never defaulted"
    `query_points()` and `query_points_groups()` — the raw-query escape
    hatches — **assign** `tenant_id = get_current_tenant_id()` over whatever
    the caller passed, rather than `setdefault`-ing it. A caller-supplied
    `tenant_id` in `**kwargs` used to win, which turned anything that forwards
    caller-controlled filter kwargs into a cross-tenant read. There is no
    supported way to query another tenant from inside a request bound to one.

### Reserved payload keys

The indexing pipeline owns these payload keys, and caller metadata may not
shadow them:

```python
# baselith/core/services/vectorstore/_indexing.py
RESERVED_PAYLOAD_KEYS = frozenset(
    {
        "text",
        "chunk_body",
        "source",
        "document_id",
        "tenant_id",
        "chunk_index",
        "chunk_count",
        "ingestion_chunks",
        *PARENT_PAYLOAD_KEYS,  # parent_chunk_id, parent_chunk_first, parent_chunk_text
    }
)
```

Document metadata is merged **under** the keys the pipeline writes; a
colliding key is dropped and logged once per document as
`indexing_metadata_reserved_keys_dropped` (with the `document_id` and the
sorted key names). The merge used to run the other way — `payload.update(metadata)`
*after* the literal — so a document whose metadata carried `tenant_id` named
whatever tenant it liked, and since every isolation check downstream reads
back this same payload (the pgvector `payload @>` predicate, the Qdrant field
condition), one poisoned write was readable by the tenant it named. The others
are read back just as literally — a hit's content comes from `text` and
its document id from `document_id` — so shadowing any of them corrupts
retrieval in its own way. Keep your own metadata on distinct keys; a prefix
such as `app_source` is enough.

### Payload Indexes & Grouped Retrieval

`QdrantProvider` creates keyword payload indexes on `tenant_id` and `document_id`
when a collection is created, and upgrades pre-existing collections with the same
indexes at startup — so tenant-filtered lookups stay fast as collections grow.

For per-document retrieval, `query_points_groups` returns the best-scoring chunk
per document in a **single** round trip. Chat retrieval uses it for its fallback
path instead of issuing one query per document.

### Search Result Cache

`SearchOrchestrator` (`baselith/core/services/vectorstore/orchestrator.py`) fronts the
two-stage search with a Redis-backed result cache (`RedisCache(prefix="search")`),
consulted whenever the caller leaves `use_cache=True`. Two declared
`VectorStoreConfig` fields control it: `search_cache_enabled` (default `True`,
env `VECTORSTORE_SEARCH_CACHE_ENABLED`) and `search_cache_ttl` (default `300`
seconds, `ge=1`, env `VECTORSTORE_SEARCH_CACHE_TTL`). Before these fields were
declared, both services read the attributes with `getattr` against a model that
ignores unknown keys, so setting either variable had no effect. See
[Configuration › Services Config](config.md#services-config-llm-vectorstore-chat).

The key is built by `_search_cache_key()` and covers **every input that can
change the rows**. Its shape is
`<collection>:<tenant_id>:<retrieval_limit>:<fingerprint>:rr=<rerank>:g=<generation>`,
(plus `:hy` for a [hybrid search](#hybrid-search)), where the fingerprint is the
leading 32 hex digits of a sha256 over:

1. the **full** query vector, packed as little-endian doubles;
2. every provider kwarg — the injected `tenant_id`, a `query_filter`, a
   `document_id` restriction, anything else forwarded to the provider —
   canonically serialized (JSON with sorted keys; Pydantic models through
   `model_dump(mode="json")`, sets as sorted strings);
3. `query_text`, but **only when `rerank=True` or the search is hybrid**. Those
   are the paths where the question changes the rows; folding it in
   unconditionally would split entries that are genuinely identical.

Note `retrieval_limit`, not `k`: a re-ranked search deepens retrieval to
`max(k * 3, 20)`, and the cached rows are what the provider was actually asked
for.

**Writes invalidate.** `<generation>` is the write generation of the
(tenant, collection) pair, and every write moves it: `index()` after its
upsert lands, `delete_document()`, `delete_documents()`, `delete_collection()`,
and the trim of an older, longer version's tail
(`_stale_chunks.delete_stale_tails`, which writes past the service). A query
repeated after an ingest therefore sees the new rows at once, and a deleted
document's chunk text is not served from the cache for the rest of the TTL.
Code that writes through `service.provider` directly calls
`VectorStoreService.invalidate_search_cache(collection)` itself.

The generation has two halves, `<local>.<shared>`. `<local>` is a counter in
the `SearchOrchestrator` (this process's writes; it moves even when Redis is
unreachable, which also covers the pending rows below). `<shared>` is a random
token stored in the search cache itself under `gen:<collection>:<tenant_id>`,
so a write on one worker invalidates every worker; a random token rather than
an increment, so two concurrent writes can never land on the same value. The
token lives `max(24 h, 2 × search_cache_ttl)`: when it expires the generation
reads as "none" again, which is only safe once nothing cached under "none" can
still be alive. The generation is read **before** the provider is searched, so
a search that races a write stores its rows under the old generation, where
nobody looks for them. Old entries are never deleted; they expire on their TTL.
The shared token and the entry are read in one round trip: the entry is asked for
under the generation this process saw last, and used only if the token that comes
back with it says that generation is still the current one. The first search after a
write on that collection costs a second round trip.

The re-rank step itself (`baselith/core/services/retrieval/reranker.py`) scores pairs
through `baselith.core.nlp.rerank.score_pairs` on the bounded inference pool
(`run_inference`, the same pool the embedder uses, with the caller's tenant and
span carried into the worker), against the process-wide cross-encoder
(`baselith.core.nlp.get_reranker`, remote client included) rather than a private
copy of the weights. `score_pairs` picks a
device-sized batch (8 off CUDA, 32 on CUDA). Batch size changes padding only,
never scores or order — see
[Performance Tuning](../advanced/performance-optimizations.md#device-sized-rerank-batches).

The cache **write** does not make the search wait for it. The rows are returned
first and stored by a tracked background task (it runs in the caller's context, so
the entry keeps the caller's tenant); at most 64 are in flight per orchestrator,
and past that a search awaits its own write instead of queueing another. Until a
write lands, a repeat of the same search is answered from the pending rows, so the
cache still behaves as read-your-writes inside one process. A failed write only
logs. `SearchOrchestrator.drain_cache_writes()` waits for what is in flight
(shutdown, tests).

The previous key hashed the query vector's **first ten components** and omitted
the provider kwargs entirely. Two distinct embeddings that agreed on their head
collided, and the same vector searched with and without a filter shared one
entry for the whole TTL — the second caller was served the first caller's rows.

!!! danger "An unkeyable argument skips the cache; it is never keyed loosely"
    `_canonical()` represents only the shapes whose identity it genuinely
    captures (Pydantic models — every Qdrant filter is one — and sets).
    Anything else raises, `_search_cache_key()` returns `None`, and the call
    **bypasses the cache on both the read and the write side**, logging at
    `DEBUG` (`Search cache disabled for this call — unkeyable input: ...`).
    Falling back to `repr()` would be worse than useless: the default `repr`
    carries a memory address, so equal filters would key differently inside one
    process, and a partial `__repr__` could make different filters key the same.
    A steady stream of those debug lines is the signal that some caller passes
    an opaque filter object and is paying full provider latency on every query.

!!! info "The key format changed — expect one cold window per rollout"
    Entries written by an older build can no longer be addressed by the new key
    builder, so they are effectively invalidated on deploy and simply expire on
    their own TTL. The first requests after a rollout re-query the provider;
    there is nothing to purge.

### Embedding Generation

Embeddings are produced through an `EmbedderProtocol` implementation passed to
`index()` / `search()` (or resolved from configuration). The vector store caches
embeddings transparently via its model-scoped `embedding_cache`. There is no
`EmbeddingService` export in `baselith.core.services.vectorstore`.

That cache (`RedisCache`) serialises with the JSON codec
(`baselith.core.utils.jsoncodec`); the stored text is plain JSON, and it is
read back with the stdlib parser, so entries any earlier encoder wrote stay
readable. `PgVectorProvider` encodes a vector for the
`vector` type the same way — a JSON array of floats is the pgvector literal.
Both used to format every float in Python on the event loop, ~0.2 ms per
1024-dimension vector.

The indexing registry (`IndexedDocument.metadata`) keeps a document's metadata
without `ingestion_chunks`: a reader's pre-computed chunks repeat the document
text several times, nothing reads them back from the registry, and the
registry is held for the life of the process and written to one Redis value
after every run.

### Recursive chunking (dependency-free)

`chunk_text()` splits on `["\n\n", "\n", ". ", " ", ""]`, recursing into any
piece that is still over `chunk_size` and packing the rest with
`chunk_overlap`. The algorithm lives in
`baselith/core/services/vectorstore/recursive_splitter.py`.

It used to come from LangChain. One algorithm was pulling
`langchain-text-splitters` → `langchain-core` → `langsmith` — ten packages, and
a security constraint the project had to carry (`langsmith>=0.8.18`,
GHSA-f4xh-w4cj-qxq8). The in-repo implementation is **byte-for-byte
compatible**: chunk boundaries are not cosmetic, since a shift re-chunks every
indexed corpus and leaves a deployed vector store holding chunks that no longer
correspond to anything the splitter produces.
`tests/unit/core/services/vectorstore/test_recursive_splitter.py` pins the
output against results captured from LangChain 1.1.2 across a matrix of texts
and `(chunk_size, chunk_overlap)` pairs.

### Document-Aware Splitters

`baselith/core/services/vectorstore/splitters.py` adds structure-aware complements to
the default recursive splitting in `chunking.py` (which is **unchanged**).
Every splitter conforms to the same `split_text(text) -> list[str]` interface
and additionally offers `split(text) -> list[TextChunk]` carrying per-chunk
metadata:

| Splitter | Handles | Chunk metadata |
| -------- | ------- | -------------- |
| `MarkdownHeaderSplitter` | ATX heading hierarchy (`#`–`###` by default, `max_heading_level=3`) | `{"headings": [...]}` — the full heading path of the section |
| `PythonCodeSplitter` | Top-level function/class units via stdlib `ast`, decorators and docstrings included; module-level code as its own chunks (chunk size `DEFAULT_CODE_CHUNK_SIZE`, 2000) | `{"kind": "function"\|"class"\|"module", "name": ...}`; unparsable source falls back entirely to recursive splitting with `{"kind": "fallback"}`. That covers a syntax error and source the parser gives up on (a chain nested too deep to parse, a file too large): the text is an uploaded file, and one the parser cannot read is still text that can be indexed |
| `RecursiveTextSplitter` | Everything else — an adapter over `chunk_text`, behavior identical to the existing pipeline | none |

The markdown splitter is **code-fence aware** (headings inside ` ``` ` blocks
are treated as content), and both structure-aware splitters fall back to
recursive splitting for oversized sections/units while keeping their metadata.

`select_splitter(source, mime=None)` picks the splitter from the file
extension (`.md`/`.markdown`, `.py`/`.pyi`) or MIME type, returning
`RecursiveTextSplitter` for unknown formats:

```python
from baselith.core.services.vectorstore import select_splitter

splitter = select_splitter("docs/guide.md")
for chunk in splitter.split(markdown_text):
    print(chunk.metadata.get("headings"), len(chunk.text))
```

### Question/answer chunking

`baselith/core/services/vectorstore/qa_splitter.py` turns an FAQ into one chunk
per question/answer pair, and embeds the **question**: users ask in the shape of a
question, so matching against the stored question retrieves the right entry far
more reliably than matching against a slice of the answer. Retrieval still
returns the whole pair.

Three input shapes are recognised, in this order:

| Shape | Example |
| ----- | ------- |
| Table (CSV or TSV) | a header naming a `question` and an `answer` column, two separate ones (a title such as "Questions and answers" is not a table); the header decides the delimiter (`,`, `;` or tab), and a doubled quote in a quoted cell is one quote |
| Labelled lines | `Q:` / `Question:` then `A:` / `Answer:`, optionally numbered or bulleted; a value runs to the next label; labels inside a code fence are content |
| Markdown FAQ | a heading ending in `?` is the question, the text under it the answer |

At most 5000 pairs are read from a document, a question over 1000 characters
drops its pair, and an answer over 8000 characters is cut. A document with **no**
recognisable pair yields no chunks and `ingest_document(chunking="qa")` refuses
it, rather than quietly indexing a mis-formatted FAQ as prose. A table with a cell
over 131072 characters, which is most often a quote that is never closed, is refused
too, with the line its row starts at. Parsing takes a time
proportional to the length of the document, whatever its lines contain.

`QASplitter` follows the splitter interface (`split_text`, `split`), and
`qa_ingestion_chunks(text)` returns the pairs in the form the indexing pipeline
takes as precomputed chunks (`embedding_text` is the question, `text` the pair).

### Text-level helpers

`baselith/core/services/vectorstore/knowledge.py` holds the steps every text-level
caller needs around the vector store, so the [knowledge API](knowledge-api.md),
the MCP `index_document` tool and the workflow `RETRIEVE` node share one
implementation:

- `search_by_text(query, top_k=, collection=, rerank=, min_score=)` loads the
  embedder off the event loop, embeds the query as a *query*, and returns
  `KnowledgeHit` records (document id, chunk index, content, score, metadata
  without the pipeline's internal keys). A store failure raises; it is never an
  empty list, because "nothing found" and "the store is down" are different
  answers.
- `ingest_document(content, document_id=, metadata=, collection=, chunking=,
  source_name=, replace=True)` with `chunking` one of `default` (by size), `auto`
  (by structure: markdown headings, python units), `qa` or `hierarchical` ([small
  chunks searched, passages returned](#hierarchical-chunking-small-to-big-retrieval)). Ingesting an id again
  replaces the document: chunk ids are deterministic per tenant, document and
  position, so the new chunks overwrite the old ones in place and only the tail of
  a longer old version is deleted, *after* the new version is written, so a
  failure in between leaves the old document readable.
- `delete_document(document_id, collection=)`.

Chunk point ids include the tenant for every tenant but `default`; see [Upgrade
Notes](../advanced/upgrade-notes.md#vector-point-ids-are-tenant-scoped).

### Hierarchical Chunking (small-to-big retrieval)

One chunk size has to serve two purposes: a small chunk matches a question precisely, a
large one gives the model enough to answer. With hierarchical chunks each does its own
job. A document is cut into **passages** of up to 2,000 characters, and each passage into
**small chunks** of up to 400. Only the small ones are embedded; a match brings back the
passage it belongs to.

Off by default. Turn it on for everything indexed from then on, or per document:

```bash
VECTORSTORE_HIERARCHICAL_CHUNKS=true
CHAT_FINAL_TOP_K=2                    # passages are larger, so fewer are needed
```

```python
await ingest_document(text, document_id="guide", chunking="hierarchical",
                      source_name="guide.md")
```

Measured through `ingest_document` and `search_by_text` on 65 pages of this
documentation (`BAAI/bge-m3`, 260 questions written by a local model from passages of
those pages): share of questions for which the retrieved text contained everything
needed to answer.

| Setup | Results | Text sent (average) | Answer in one paragraph | Answer in two paragraphs |
| --- | --- | --- | --- | --- |
| By size (default) | 5 | 3,190 characters | 77% | 51% |
| By size (default) | 8 | 5,080 | 83% | 57% |
| Hierarchical | 2 | 3,220 | 86% | 81% |
| Hierarchical | 3 | 4,800 | 88% | 85% |
| Hierarchical | 5 | 7,940 | 92% | 87% |

Indexing passages of 2,000 characters directly, without small chunks, did worse than the
default for the same text sent: the gain comes from the pairing. These are English
Markdown pages, where passages follow the sections; on the same pages cut as plain text
the gain on two-paragraph questions was about half. Measure on your own documents.

**How a document is cut.** Markdown and Python (recognised by file name) are cut along
their sections and units, and small neighbours share a passage; anything else by size. A
passage's `headings` are the path all of its sections share. Documents whose reader
already makes its own chunks (Docling) are left as they are.

**Passage fields of precomputed chunks are checked.** A caller that hands the pipeline
ready-made chunks (`metadata["ingestion_chunks"]`) may give each one the passage keys
itself. Retrieval uses the passage id as a lookup key and serves the passage text in
place of the chunk, so each value must have the shape the chunker would produce:

| Key | Accepted | Otherwise |
| --- | --- | --- |
| `parent_chunk_id` | a non-empty string of at most 128 characters (`MAX_PARENT_ID_CHARS`) | all three keys are dropped and the chunk is stored as a plain chunk |
| `parent_chunk_first` | an integer of 0 or more | the key is dropped |
| `parent_chunk_text` | a string of at most 2,000 characters (`MAX_PARENT_TEXT_CHARS`, the parent chunk size) | the key is dropped |

Nothing is refused: the document is still indexed, and one
`indexing_parent_chunk_fields_dropped` warning per document names the `document_id` and
the keys left out. A chunk stored earlier with a passage id that is not a string is
served as the plain chunk it is.

**Where the passage is stored.** In the payload of its first chunk, once; the others
point at it. So it needs no table or migration, works on Qdrant and pgvector alike, and
is deleted and isolated by tenant with the document. An index holds about twice the
vectors of the default one.

**What a caller sees.** One result per passage, with the rank, score and metadata of its
best chunk; `metadata["text"]` is the piece that matched. This applies to every
`VectorStoreService.search()`: the default RAG chat, the knowledge API, the workflow
`RETRIEVE` node and the MCP tool. The setting is not needed to read: a collection may mix
both kinds. The raw `query_points()` / `query_points_groups()` calls, and what is built
on them (the opt-in `RagWorkflowHandler` among them), see the small chunks alone.

**Reading.** A collection that holds passages is searched six chunks deep per result, so
that several matches in one passage do not leave the answer short, and passages not
already among the hits are read by id in one more request. With re-ranking on, the
cross-encoder scores the small chunks and passages are merged afterwards, so fewer than
the requested results can come back. If a passage cannot be read, or belongs to another
version of the document, the small chunk is served as it is and the result is not cached.

#### Composing it yourself

`baselith/core/services/vectorstore/chunking_hierarchical.py` offers the same idea as
building blocks for a pipeline of your own, with passages in an injected `ParentStore`
(`InMemoryParentStore` for tests; implement the two-method `put`/`get` Protocol for a
durable one). Nothing in the runtime uses it.

```python
from baselith.core.services.vectorstore import (
    HierarchicalChunker,
    InMemoryParentStore,
    expand_to_parents,
)

store = InMemoryParentStore()
chunker = HierarchicalChunker(store)   # sizes overridable per instance

children = await chunker.chunk("doc-1", full_text, {"category": "manual"})
# embed/index children (child.text + child.metadata), then at query time:
parents = await expand_to_parents(hits, store)
for parent in parents:                 # ExpandedParent: parent_id, text, score, metadata
    print(parent.score, parent.text[:80])
```

- `expand_to_parents(hits, store, dedupe=True)` accepts heterogeneous hits —
  mappings (top-level or nested under `payload`/`metadata`) or objects such
  as `SearchResult` (via `document.metadata`). With `dedupe=True` (default)
  each parent appears once, scored by its best child hit and ordered by that
  score descending; hits without a `parent_id` and unknown parents are
  skipped.
- `HierarchicalChunker` raises `ValueError` when `child_chunk_size` is not
  smaller than `parent_chunk_size`.

---

## Vision Service

Image analysis and OCR, plus native document (PDF) and audio analysis.

### Vision Structure

```text
baselith/core/services/vision/
├── __init__.py
├── service.py          # VisionService (routing, prompts, shared HTTP client)
├── backends.py         # Image provider calls (OpenAI, Anthropic, Google, Ollama)
├── _anthropic.py       # Anthropic output limits and answer text (thinking-aware)
├── _keys.py            # provider keys held as SecretStr, revealed per request
├── media_service.py    # MediaAnalysisMixin: analyze_document / analyze_audio
├── media_backends.py   # Document/audio provider calls + support matrix
├── media_models.py     # DocumentContent/AudioContent/UnsupportedContentError
├── models.py           # VisionRequest/VisionResponse/ImageContent
└── tools.py            # Vision tool adapters
```

### Vision Basic Usage

```python
from baselith.core.services.vision import (
    ImageContent,
    VisionRequest,
    VisionService,
)

vision = VisionService()  # keys resolved from env/config

# Image analysis: build a VisionRequest from one or more ImageContent
image = ImageContent.from_file("/path/to/image.png")
response = await vision.analyze(
    VisionRequest(prompt="Describe what you see", images=[image])
)
print(response.content)        # model's answer (str)
print(response.tokens_used)
print(response.response_model)  # the model the provider says answered, or None

# Convenience wrappers (each takes an ImageContent, returns str)
description = await vision.describe_image(image)
ocr_text = await vision.extract_text(image)
```

`VisionRequest.max_tokens` sizes the visible answer. The current Claude families
think before they answer and count that thinking in the same cap, so for them the
service adds head-room on top of it. For a short answer where latency matters, set
`effort="low"`; models without an effort setting ignore it. A refused or cut-short
answer raises a typed error (see *Reading the answer* below); a complete Anthropic
answer that carries no text raises `ValueError` naming the `stop_reason`.

**What it costs.** Every image, document and audio call counts in the run's
[`LoopBudget`](orchestration.md#loopbudget-iteration-cost-token-cap), in the tenant's spend and in
the usage reports, like a text call. A tenant over its budget is refused before the
call. The call is booked before the answer is read, so a refused or cut-short answer,
which the provider bills, is booked too. A run that goes over its budget raises
`BudgetExceededError`.

### Screenshot Analysis

```python
screenshot = ImageContent.from_base64(screenshot_b64)
answer = await vision.analyze_screenshot(
    screenshot, question="Which button submits the form?"
)
```

### Native documents & audio

`analyze_document` / `analyze_audio` pass PDFs and audio clips to providers
that accept them **natively**, instead of flattening to extracted text:

```python
from baselith.core.services.vision import AudioContent, DocumentContent, VisionService
from baselith.core.services.vision.models import VisionProvider

vision = VisionService()

# Documents: PDF as inline bytes, a local file, or a public URL
doc = DocumentContent.from_file("/path/to/report.pdf")
summary = await vision.analyze_document(
    doc, "Summarize the key findings.", provider=VisionProvider.ANTHROPIC
)

# Audio: WAV/MP3/OGG/FLAC bytes — media type sniffed when omitted
clip = AudioContent.from_file("/path/to/meeting.wav")
notes = await vision.analyze_audio(
    clip, "List the action items.", provider=VisionProvider.GOOGLE
)
```

Provider selection mirrors the image path exactly: explicit `provider=`
argument, else the service default.

**Reading the answer.** Image, document and audio backends never read the reply
by position: every Anthropic block that carries text is joined (a reply can open
with `thinking` blocks, which carry none), and every non-thought Gemini text part
is joined. The stop reason is checked
before the text is returned. A refusal (Anthropic `refusal`, an OpenAI
`refusal` field or `content_filter`, a Gemini safety-type finish reason or
blocked prompt) raises `LLMRefusalError`. An answer cut short (Anthropic
`max_tokens` / `model_context_window_exceeded`, OpenAI `length`, Gemini
`MAX_TOKENS`) raises `VisionTruncatedError` (in
`baselith/core/services/vision/backends.py`), which carries `stop_reason` and
the `partial_content`. Image requests take their cap from
`VisionRequest.max_tokens` (default `1024`); document and audio calls use a
fixed 1024-token cap. For an Anthropic family that thinks, both are caps on the
answer and the thinking head-room is added on top. The Gemini key is sent in the `x-goog-api-key` header, never as a `?key=`
query parameter, so URL logging cannot record it.

**Fail-closed content models.** `DocumentContent` takes exactly one of
`data` (raw bytes) or `uri` (publicly reachable URL); `AudioContent` is
bytes-only. Inline payloads are validated at construction against their own
**magic bytes** (`baselith/core/utils/media.py` — `sniff_document_type`,
`sniff_audio_type`): a mislabeled or unrecognisable payload raises
`ValueError` before it ever reaches a provider. Labels can lie, bytes
cannot. The same sniffers back the orchestration modality router, so the
signature knowledge lives in exactly one place.

**Support matrix.** Unsupported combinations raise
`UnsupportedContentError`, which names the provider and the content type:

| Provider  | PDF | Audio |
| --------- | --- | ----- |
| Anthropic | native | unsupported |
| Google    | native | native |
| OpenAI    | unsupported (chat-completions) | native — WAV and MP3 only, via `VISION_OPENAI_AUDIO_MODEL` |
| Ollama    | unsupported | unsupported |

OpenAI audio uses a **distinct model** (`VISION_OPENAI_AUDIO_MODEL`,
default `gpt-4o-audio-preview`) because the vision model (`gpt-4o`) cannot
take `input_audio` content parts; OGG/FLAC clips raise
`UnsupportedContentError` on that path. Documents reuse the existing
per-provider vision models — Anthropic and Google accept PDFs on the same
models.

!!! note "No in-core extraction fallback (Sacred Core)"
    Document text extraction lives in the `document_sources` plugin, and
    the Sacred Core boundary forbids `core -> plugins` imports — so when
    the selected provider has no native document path, `analyze_document`
    re-raises the `UnsupportedContentError` with a message pointing at that
    extraction pipeline (extract the text there and send it as a plain
    prompt, or select a document-capable provider). Audio has no extraction
    fallback at all: the error propagates untouched.

### Model Selection

Per-provider vision model identifiers are configuration-driven (no hardcoded model strings). Override them via environment variables; unset values fall back to the built-in defaults. Every default is a model that is still served and has a price row, so cost accounting never falls to `UNKNOWN_PRICE`; `VISION_GOOGLE_MODEL` is `gemini-3.8-flash` (it was `gemini-2.0-flash`, shut down on 2026-06-01).

| Env var | Default | Provider |
| ------- | ------- | -------- |
| `VISION_OPENAI_MODEL`    | `gpt-4o`                       | OpenAI |
| `VISION_OPENAI_AUDIO_MODEL` | `gpt-4o-audio-preview`      | OpenAI (native audio — `gpt-4o` cannot take `input_audio`) |
| `VISION_ANTHROPIC_MODEL` | `claude-opus-5`                | Anthropic |
| `VISION_GOOGLE_MODEL`    | `gemini-3.8-flash`             | Google |
| `VISION_OLLAMA_MODEL`    | `llava`                        | Ollama (local) |

`VisionService` resolves these into `service.models` at init, so the same instance honours whatever the deployment configures.

### Shared provider clients

`VisionService` keeps two lazily created, shared HTTP clients and reuses them
across `analyze()` calls: the raw `httpx` client, and an `AsyncOpenAI` client
built once with an explicit `timeout=60.0` and `max_retries=2`. Previously the
OpenAI backend constructed a fresh client per call, which leaked its httpx pool
and inherited the SDK's 600 s default timeout. `await service.close()` closes
both (a no-op if never used).

### Credentials

The three provider keys (`VISION_OPENAI_API_KEY` / `OPENAI_API_KEY`,
`VISION_ANTHROPIC_API_KEY` / `ANTHROPIC_API_KEY`, `VISION_GOOGLE_API_KEY` /
`GOOGLE_API_KEY`) are held on the service as `SecretStr`. The constructor
accepts a `str` or a `SecretStr` for each, and the same goes for a key returned
by a resolver registered with `register_api_key_resolver()`; precedence is
unchanged (explicit argument, then resolver, then configuration). A blank key
counts as no key. A service captured in a traceback, a debugger frame or a Sentry
local therefore shows `SecretStr('**********')`, never the key. The plaintext
is produced only where a request is built: the `x-api-key` header of the
Anthropic calls, the `x-goog-api-key` header of the Gemini calls (the key never
travels in the URL), and the `AsyncOpenAI(api_key=...)` constructor.

### Relation to the LLM service

Vision calls do **not** go through `LLMService`: they use their own provider
selection (`VISION_PROVIDER`), models and keys, so they get neither the shared
retry layer, the circuit breakers, the fallback chain nor the per-request and
tenant cost accounting that text, structured and message calls share. The
message API can carry an image (`ImageBlock`), but only on the Anthropic and
OpenAI providers, and only on their native message path; a degraded turn
renders the image as a text placeholder. Documents and audio have no neutral
content block at all. Until that gap closes, a deployment that must meter
vision spend does so from the `tokens_used` of each `VisionResponse`.

### OpenAI request shape

The OpenAI image and audio calls send the output cap as
`max_completion_tokens`: Chat Completions answers 400 ("Use
'max_completion_tokens' instead") to `max_tokens` on current models, which
used to break every OpenAI vision call, the browser agent's included. The
image path also runs the request through the same `apply_reasoning_defaults`
shaping the [OpenAI LLM provider](#llm-service) uses, so a reasoning model
(o-series, gpt-5 and later) gets its non-default `temperature` dropped rather
than refusing the call; other models keep theirs. No `reasoning_effort` is
sent on the vision path.

---

## Voice Service

Speech synthesis and recognition.

!!! note "Library API — not wired by default"
    No route or handler in the default app calls `VoiceService`, and the MCP
    tool adapters in `baselith/core/services/voice/tools.py` and
    `baselith/core/services/vision/tools.py` (`register_voice_tools(server)`,
    `register_vision_tools(server)`) are not registered on any server the app
    mounts. Call the service directly, or register the tools on your own
    `MCPServer`.

`VoiceService()` takes its default provider from `VOICE_PROVIDER`
(`openai` | `elevenlabs` | `google` | `openai_compatible`, default `openai`; any other value is
refused at startup), the same way `VisionService` reads `VISION_PROVIDER`; pass `default_provider=` to
override it per instance.

### Voice Structure

```text
baselith/core/services/voice/
├── __init__.py
├── service.py              # VoiceService
├── _elevenlabs.py          # ElevenLabs wire client (hardened, capped, retry on 429; whole and streamed speech)
├── _elevenlabs_catalog.py  # ElevenLabs voice list / key check / usage read
├── _elevenlabs_stt.py      # ElevenLabs Scribe speech-to-text
├── _elevenlabs_payload.py  # the request body per model capability (supports_* predicates)
├── _elevenlabs_calls.py    # ElevenLabs TTS (whole, stream) / STT / voice list / key check
├── _openai_sdk.py          # the OpenAI SDK paths (tts-1, whisper-1)
├── _openai_wire.py         # OpenAI-compatible wire client (sidecars, governed pin)
├── _routing.py             # which backend serves a call
├── _usage.py               # usage-seam reporting
├── errors.py               # typed VoiceError family with stable codes
└── models.py               # requests, responses, VoiceInfo, VoiceOverrides, VoiceProbe
```

### Text-to-Speech

```python
from baselith.core.services.voice import VoiceService

voice = VoiceService()  # keys resolved from env/config

# Full API: returns a VoiceResponse (audio bytes + metadata)
response = await voice.text_to_speech(
    "Hello, how can I help you?", voice="alloy", speed=1.0
)
with open("output.mp3", "wb") as f:
    f.write(response.content)

# Shorthand: bytes directly
audio_bytes = await voice.speak("Hello!", voice="alloy")
```

### Speech-to-Text

```python
# Full API: returns a VoiceResponse (transcript in .content)
response = await voice.speech_to_text(audio_file="/path/to/audio.mp3")
print(response.content)

# Shorthand: transcript string directly
text = await voice.transcribe("/path/to/audio.mp3")
```

### Governed seam and OpenAI-compatible sidecars

`VoiceService(plugin="my_plugin")` acts on behalf of a plugin. Each call resolves
the plugin's central LLM policy for the `voice` scope
(`resolve_governed_client_config(plugin, "voice")`): a pin to `openai` or `vllm`
makes the pin's endpoint and credential serve the call, ahead of any `VOICE_*`
key. A pin to a provider with no OpenAI audio API is ignored with a warning, and
the pinned *chat model* is never applied: audio models are `VOICE_STT_MODEL` and
`VOICE_TTS_MODEL`. Without a pin the `VOICE_*` configuration applies. The pin is
resolved again on every call, so a console change needs no restart.

`VOICE_PROVIDER=openai_compatible` (or the default `openai` provider with no
OpenAI key but a base URL set) talks to any server speaking the OpenAI audio API,
with **no external provider key**:

| Variable | Default | Meaning |
|---|---|---|
| `VOICE_STT_BASE_URL` / `VOICE_TTS_BASE_URL` | unset | API root **including `/v1`** |
| `VOICE_COMPAT_API_KEY` | unset | Bearer key, if the server wants one |
| `VOICE_STT_MODEL` / `VOICE_TTS_MODEL` / `VOICE_TTS_VOICE` | `whisper-1` / `tts-1` / `alloy` | Names sent to the server |
| `VOICE_ALLOW_INTERNAL_ENDPOINTS` | `false` | Allow private, loopback and link-local servers |
| `VOICE_MAX_AUDIO_BYTES` / `VOICE_MAX_RESPONSE_BYTES` | 10 MiB / 20 MiB | Request and response caps |
| `VOICE_MAX_TTS_CHARS` / `VOICE_TIMEOUT_SECONDS` | 4096 / 30 | Text cap and per-request deadline |

Calls go through the SSRF-hardened HTTP client: a sidecar on a private address
(the usual case) is refused until `VOICE_ALLOW_INTERNAL_ENDPOINTS=true`. Failures
are typed (`VoiceError` with a stable `code`: `not_configured`, `egress_blocked`,
`too_large`, `upstream_failed`, `timeout`, `invalid_input`) and never embed a
response body. `VoiceService.capabilities()` reports, without a network probe,
whether STT and TTS are configured.

**Caps on every provider.** `VOICE_MAX_TTS_CHARS` and `VOICE_MAX_AUDIO_BYTES` are
checked by `VoiceService` itself before any provider runs, so they hold for the
OpenAI SDK and Google paths as well as for the wire and ElevenLabs clients. Audio
passed as `audio_file=` is read once, in a worker thread, and an over-cap file is
refused from its size before a byte is read; the bytes are then reused by the
provider call and the usage report. An unreadable file raises `VoiceInputError`
without echoing the path.

**Google.** The Google Cloud TTS/STT calls carry the API key in the
`X-Goog-Api-Key` header, never in the URL, so it cannot surface in an HTTP error
message or a log line. They run under the same `VOICE_TIMEOUT_SECONDS` deadline,
stream the response and abandon it at `VOICE_MAX_RESPONSE_BYTES` (counted on
the decoded body as a gzip/deflate response is inflated; every voice provider
and the inference HTTP client read through
[bounded bodies](security.md#bounded-bodies)), and fail with
the typed `VoiceError` family (`upstream_failed`, `timeout`, `too_large`) without
embedding the response body.

**Usage.** Every call is reported through the same usage seam as LLM calls
(`report_external_usage`) as a token-equivalent estimate under the model labels
`stt:<model>` and `tts:<model>`: STT prompt = `ceil(seconds * 50)` (the
`duration_seconds` argument, else `bytes / 12000`), completion = `ceil(chars / 4)`;
TTS prompt = `ceil(chars / 4)`. They are attributed but never priced.

### ElevenLabs (native provider)

ElevenLabs is not OpenAI-compatible, so `VOICE_PROVIDER=elevenlabs` has its own adapter in
`baselith/core/services/voice/_elevenlabs*.py`. It serves **both directions**: text-to-speech
(ElevenLabs' `/v1/text-to-speech/{voice_id}`, whole or on its `/stream` twin) and speech-to-text with Scribe
(ElevenLabs' `/v1/speech-to-text`), and exposes `list_voices()` and `probe_elevenlabs()`.

| Variable | Default | Meaning |
|---|---|---|
| `VOICE_ELEVENLABS_API_KEY` (or `ELEVENLABS_API_KEY`) | unset | The API key (`SecretStr`) |
| `VOICE_ELEVENLABS_BASE_URL` | `https://api.elevenlabs.io` | API root; **https only** (a data-residency endpoint such as `https://api.eu.residency.elevenlabs.io` goes here). `http` is accepted only together with `VOICE_ALLOW_INTERNAL_ENDPOINTS=true`, for a local fake |
| `VOICE_ELEVENLABS_TTS_MODEL` (legacy `VOICE_ELEVENLABS_MODEL_ID`) | `eleven_flash_v2_5` | Synthesis model. Flash is the default for latency and cost (about half the credits per character), and is multilingual, Italian included. `eleven_v4_turbo` is the vendor's choice for conversational assistants (the most expressive delivery, about 100 ms) and `eleven_v4` its studio-quality sibling; `eleven_multilingual_v2` and `eleven_v3` are the previous generation. A host's per-call `SpeechTuning` may choose instead |
| `VOICE_ELEVENLABS_STT_MODEL` | `scribe_v2` | Scribe model (the current one; `scribe_v1` still works) |
| `VOICE_ELEVENLABS_VOICE_ID` | `21m00Tcm4TlvDq8ikWAM` | Default voice (the premade "Rachel"); a call may name another id |
| `VOICE_ELEVENLABS_OUTPUT_FORMAT` | `mp3_44100_128` | MP3 formats only (what browsers play), for a whole-body synthesis; a streamed one names its format per call |
| `VOICE_ELEVENLABS_STABILITY` / `_SIMILARITY_BOOST` / `_STYLE` | `0.5` / `0.75` / `0.0` | Voice settings |
| `VOICE_ELEVENLABS_RETRIES` | `2` | Retries after an HTTP 429, inside the request deadline |

Safety properties: the egress policy allows exactly the base URL's host and no redirect is
followed (a 3xx is an error, so the key can never be steered elsewhere); the voice id is
checked against `[A-Za-z0-9_-]{1,64}` before it enters the URL path; request and response
bodies are capped by `VOICE_MAX_AUDIO_BYTES` / `VOICE_MAX_RESPONSE_BYTES` and one
`VOICE_TIMEOUT_SECONDS` deadline covers the exchange, retries included. The holders that carry a key
to the wire (`ElevenLabsTarget`, `WireTarget`, and a per-call `VoiceOverrides.elevenlabs_api_key`)
exclude it from `repr`, so a logged or captured call target never prints it. A provider error body is read
only to choose a stable code and is never echoed or logged. The codes (all `VoiceUpstreamError`
subclasses, so `except VoiceUpstreamError` still works): `key_invalid` (401/403),
`permission_missing` (the key lacks a permission), `quota_exceeded`, `voice_not_found`,
`rate_limited` (429 after the retries), `provider_unavailable` (5xx, redirect, unreachable).

**Latency.** The adapter keeps its connection pool alive (idle connections are kept for 45 s), so a
voice assistant that speaks passage by passage does not pay a DNS lookup, a TCP handshake and a TLS
handshake for every passage. The hardened client disables keep-alive by default so that one pool never
coalesces two validated hostnames behind a shared pinned IP; this adapter's egress policy admits exactly
one host, so there is nothing to coalesce. For a smaller payload at the same cost per character set
`VOICE_ELEVENLABS_OUTPUT_FORMAT=mp3_24000_48`.

**Streaming.** `text_to_speech_stream(text, voice, speed, *, language, context, tuning, output_format)`
returns a `VoiceStream`: `chunks` (an async iterator of the audio as the provider generates it, under
`VOICE_MAX_RESPONSE_BYTES` and with `VOICE_TIMEOUT_SECONDS` as an idle deadline per chunk), `provider`,
`model`, `content_type`, `sample_rate` (for raw PCM) and `metadata` (`request_id`, `stitched`). With
ElevenLabs it is the `/stream` endpoint; `output_format` names the provider format for this call
(`pcm_24000`: 16-bit mono PCM a player can schedule chunk by chunk, available on every tier; `pcm_44100` needs
Pro), else `VOICE_ELEVENLABS_OUTPUT_FORMAT`. A refusal is raised before the stream exists (the status is
known), and a failure mid-stream ends the iterator with a `VoiceError`. Every other provider answers whole, as
one chunk, so a caller can always consume a `VoiceStream`. Iterate it to the end or `aclose()` it so the
connection returns to the pool. The model and the characters are billed at the request, whatever the stream
then does.

**Model capabilities.** What a model takes is decided once, in `_elevenlabs_payload.py`, and exported as
predicates a host can read for the model in force: `supports_stitching(model)` (false for the v3 family),
`supports_language(model)` (`language_code`: Flash, Turbo, the v3 and v4 families; `eleven_multilingual_v2`
infers it), `supports_speed(model)` (false for the v4 family, which takes only `stability` and
`similarity_boost`; `speed` and `style` are then not sent) and `supports_tags(model)` (audio tags such as
`[warmly]`: the v3 and v4 families).

**Continuity and tuning per call.** `text_to_speech(..., language=, context=, tuning=)` accepts three
optional, provider-neutral arguments that only the ElevenLabs path uses:

- `context=SpeechContext(previous_text, next_text, previous_request_ids, normalization)` is the
  neighbourhood of the passage. The adapter sends it as ElevenLabs request stitching: `previous_request_ids`
  (at most three, validated, taking precedence) else `previous_text`, `next_text` (each cut to 600
  characters) and `apply_text_normalization`. The v3 family has no stitching, so those fields are dropped
  silently; a caller can always ask for the best continuity. The provider's `request-id` response header comes
  back in `VoiceResponse.metadata["request_id"]` (with `stitched`), which is what the next passage chains to.
  Ids are valid for about two hours; the chain itself (who owns it, how long it lives) is the host's job.
- `language` becomes `language_code` for the models that take it (`eleven_flash_v2_5`, `eleven_turbo_v2_5`,
  the v3 and v4 families); `eleven_multilingual_v2` infers it and the field is not sent. `speed` is clamped to
  0.7-1.2 and not sent to the v4 family, which ignores it.
- `tuning=SpeechTuning(model, stability, similarity_boost, style)` states preferred values for this call. A
  value the operator set explicitly (`VOICE_ELEVENLABS_*` in the environment, or a host override's model)
  always wins; `VoiceService.elevenlabs_explicit()` says which ones those are, so a host can show the source.

Billing is unchanged by stitching: only the passage's own characters are reported.

A host that layers settings on top of `VOICE_*` at call time (an admin console) passes
`VoiceService(overrides=callable)`; the callable returns a `VoiceOverrides` (provider, key, default voice,
model) and is read on every call. **The environment's key always wins** over the override's.

**Usage.** ElevenLabs bills characters and audio seconds, which the token-shaped usage seam cannot
name, so they ride in the prompt field with the unit in the label: `tts:elevenlabs/<model>` reports
**characters**, `stt:elevenlabs/<model>` reports **audio seconds** (the length ElevenLabs returns, else
the caller's `duration_seconds`, else `bytes / 12000`). Unpriced, attributed to the plugin and scope bound
to the call. Never the text or the audio.

!!! warning "Privacy"
    With this provider the text to synthesize and the recorded audio are sent to ElevenLabs.

Reference sidecars (not started by the framework):

```yaml
services:
  stt:
    image: fedirz/faster-whisper-server:latest-cpu
    environment: { WHISPER__MODEL: Systran/faster-whisper-small }
    ports: ["127.0.0.1:8001:8000"]
  tts:
    image: ghcr.io/remsky/kokoro-fastapi-cpu:latest # or any Piper OpenAI wrapper
    ports: ["127.0.0.1:8002:8880"]
# VOICE_PROVIDER=openai_compatible
# VOICE_STT_BASE_URL=http://127.0.0.1:8001/v1  VOICE_STT_MODEL=Systran/faster-whisper-small
# VOICE_TTS_BASE_URL=http://127.0.0.1:8002/v1  VOICE_TTS_MODEL=kokoro  VOICE_TTS_VOICE=af_heart
# VOICE_ALLOW_INTERNAL_ENDPOINTS=true
```

**Browsers.** Capturing the microphone with `getUserMedia` needs HTTPS (or
`localhost`) and a `Permissions-Policy` that allows it: the framework default and
the reference nginx edge send `microphone=(self)` (own origin only; camera,
geolocation and the rest stay denied). A custom `PERMISSIONS_POLICY` or proxy
header of `microphone=()` blocks voice input.

### Shared OpenAI client

Like `VisionService`, `VoiceService` builds its `AsyncOpenAI` client lazily
**once** — explicit `timeout=60.0`, `max_retries=2` — and reuses it across
OpenAI TTS and STT calls instead of constructing a fresh client (with its own
httpx pool and the SDK's 600 s default timeout) per call. `await
service.aclose()` closes it together with the shared `httpx` client.

---

## Evaluation Service

!!! warning "Removed in 1.0 — `baselith.core.services.evaluation`"
    `baselith.core.services.evaluation` used to carry its own DeepEval wrapper, a
    duplicate of `baselith/core/evaluation/` that nothing in the runtime imported.
    It was deprecated in 0.40.0 and is removed in 1.0, together with its
    `EvaluationService` alias and `get_evaluation_service()`.

Use the live package instead — see [Evaluation](evaluation.md):

```python
from baselith.core.evaluation.metrics import AnswerRelevancyEvaluator, FaithfulnessEvaluator

faithfulness = FaithfulnessEvaluator(threshold=0.7).measure(
    "What is the capital of Italy?",
    "The capital of Italy is Rome.",
    ["Italy is a country in Europe. Its capital is Rome."],
)
relevancy = AnswerRelevancyEvaluator().measure(
    "What is the capital of Italy?", "The capital of Italy is Rome."
)
```

Both need `EVAL_ENABLED=true` and the `[evaluation]` extra (`deepeval`);
otherwise they score `0.0`. The shim's `evaluate_rag_response()` returns
`{"faithfulness": {...}, "answer_relevancy": {...}}` (each `{"score",
"reason", "passed"}`, or `{"error": ...}` when evaluation is unavailable); the
contextual precision/recall metrics of the retired wrapper are not carried
over.

---

## Sandbox Service

Secure code execution.

```python
from baselith.core.services.sandbox import SandboxService

sandbox = SandboxService()

# Execute Python code (defaults to config provider, e.g., 'docker' or 'sbx')
result = await sandbox.execute_code_async(
    code="print(2 + 2)",
    language="python",
    timeout=5,
)

print(result.stdout)           # "4\n"
print(result.stderr)           # ""
print(result.exit_code)        # 0
print(result.compute_seconds)  # metered wall-clock seconds
print(result.cost_usd)         # compute_seconds * SANDBOX_COST_PER_COMPUTE_SECOND
```

### Isolation & Security

BaselithCore supports two types of sandboxing for secure code execution:

1. **Docker (Standard)**: Uses standard Docker containers with `network_mode="none"` (unless `SANDBOX_ENABLE_NETWORK` opts in) and resource limits. It provides a good balance between performance and security for most tasks. Container stdout and stderr are read as a stream against a 1 MiB budget per stream (`sandbox/_logs.py`) and truncated with a notice beyond it, so code that prints until its timeout cannot hand the API process a buffer of its choosing. That stderr is the program's own; when the container runtime fails instead, `stderr` holds only the type of its error and the log has the text. The one-shot run path also asks the daemon for a `json-file` log capped at one 1 MiB file (`capped_log_config()`), bounding what a `print` loop can write to the host.
2. **Docker Sandbox (sbx)**: A premium, **MicroVM-based** isolation layer. It uses the `sbx` CLI to spin up lightweight microVMs for every agent session, providing the strongest possible security boundary against "jailbreak" attempts.

**Where the wait runs.** The one-shot Docker run blocks a thread for the whole container run, so it runs on a **dedicated sandbox pool** (`baselith.core.utils.concurrency.run_sandbox_call`, `ORCHESTRATOR_TOOL_THREADS` wide) instead of the interpreter's default executor that DNS resolution and audit appends share; a burst of slow sandbox runs cannot queue those short calls, and the caller's tenant and principal travel with the call. See [Agent › how a tool call runs](agent.md#how-a-tool-call-runs).

- **MicroVM Isolation (sbx)**: Unlike containers that share the host kernel, MicroVMs have their own kernel, offering hardware-level isolation.
- **Network Isolation**: All sandboxes are launched with networking disabled by default (or strictly limited via `sbx` profiles).
  For the Docker provider, `build_sandbox_runtime_kwargs(enable_network=None)`
  (`baselith/core/services/sandbox/policy.py`) returns `network_mode="none"` unless
  `SANDBOX_ENABLE_NETWORK=true`, which switches it to `"bridge"`, Docker's
  default network. Nothing else in the hardened policy changes: no
  capabilities, no privilege escalation, read-only root, non-root uid,
  resource ceilings. Passing `enable_network=` explicitly overrides the setting
  for one call.
- **Resource Limits**: Configurable memory and CPU quotas are enforced per execution.
  Memory (128 MiB) and the writable `/tmp` tmpfs (64 MiB) can be raised for one
  call within operator-set ceilings — see
  [Bounded per-call resources](#bounded-per-call-resources).
- **Host Protection**: Agents in "YOLO mode" (autonomous execution) are strictly confined to the sandbox environment.
- **Pre-execution static analysis**: Python payloads are AST-analyzed before
  any container spins up (`baselith/core/services/sandbox/static_analysis.py`, on by
  default via `SANDBOX_STATIC_ANALYSIS`). Syntax errors are rejected
  outright; imports on `SANDBOX_STATIC_ANALYSIS_DENIED_IMPORTS` (default
  `ctypes,socket,subprocess`, incl. `__import__`/`importlib` string
  literals) are logged in `warn` mode or rejected with
  `SANDBOX_STATIC_ANALYSIS_MODE=block`. The analysis only parses — it never
  executes the payload.
- **Reproducible image**: the bundled `baselith/core/services/sandbox/Dockerfile.sandbox`
  is built on the host the first time a sandbox is needed, so nothing about it
  is allowed to float. The base image is digest-pinned, and the data-science
  stack installs from `requirements.sandbox.txt` — a compiled closure where
  every package, transitive ones included, is pinned to a version *and* to the
  sha256 of each distribution that may satisfy it, under
  `pip install --require-hashes --only-binary=:all:`. Two hosts therefore build
  the same sandbox, and the one that runs agent-supplied code is the one that
  was reviewed. Edit the direct pins in `requirements.sandbox.in` and recompile
  with the `uv pip compile` line in its header; never hand-edit the `.txt`.
  Besides numpy, pandas, matplotlib and scikit-learn the image carries
  `pytest`, so a coding agent can run the tests it writes: write the code and the
  test file under `/tmp` (the only writable path) and call `pytest.main` with
  `-p no:cacheprovider`.
- **Office files**: the image also carries `openpyxl` (`.xlsx`), `python-docx`
  (`.docx`) and `python-pptx` (`.pptx`), so code run through
  [file transfer](#file-transfer-through-stdin-and-stdout) can read and write
  spreadsheets, Word documents and slide decks. File transfer is docker-provider
  only (`transfer.py` raises `ValueError` under `SANDBOX_PROVIDER=sbx`), so that
  workflow does not exist under `sbx`, though the libraries are importable by any
  code that runs in this image. `python-pptx` brings `lxml`,
  `Pillow` and `XlsxWriter`; all of them install as wheels on linux/amd64 and
  linux/arm64, so the image still compiles nothing. An image built before
  these libraries (or pytest) were added has to be rebuilt (from the
  repository root: `docker build -t agent-sandbox:latest -f
  baselith/core/services/sandbox/Dockerfile.sandbox baselith/core/services/sandbox`),
  or (docker provider only) removed so the first run builds it again, and
  `SANDBOX_IMAGE` must name it: `SANDBOX_IMAGE=agent-sandbox:latest`. The `sbx`
  provider runs `SANDBOX_IMAGE` exactly as named and never builds it, so there
  the image has to be built and present beforehand. The stock `python:3.12-slim`
  has none of these libraries, so `import openpyxl` fails there. Real files are
  larger than the defaults allow: for heavy file work raise the ceilings
  `SANDBOX_MAX_MEMORY_MB`, `SANDBOX_MAX_TMPFS_MB` and `SANDBOX_MAX_TIMEOUT`
  (see [Bounded per-call resources](#bounded-per-call-resources)) so a caller's
  `Resources(...)` request is not clamped back to 128 MiB / 64 MiB / 30 s.
- **Read-only mounts**: `execute_code_async(..., mounts=..., mounts_read_only=True)`
  binds every `mounts` entry read-only (docker provider; the sbx provider refuses
  it with `ValueError` before anything runs). A caller that hands the sandbox a
  directory of files to read, such as a coding agent staging a repository
  workspace, uses it so the code under test cannot write back to the host; it
  copies what it needs to `/tmp` first.
- **No toolchain in the image**: the wheels-only install above leaves nothing to
  compile, so the image installs no compiler — a C toolchain sitting in the one
  image that executes agent-supplied code is a capability handed to the payload.
- **The recipe ships**: `baselith/core/services/sandbox/Dockerfile.sandbox` and its
  `requirements.sandbox.txt` are package data, carried by the wheel and the
  sdist, so a `pip install baselith-core` can build the hardened image. They
  were absent from the distribution up to 0.37.0, which left installed
  deployments with the fail-closed `RuntimeError` (or, under
  `SANDBOX_ALLOW_UNHARDENED_BASE`, an unreviewed base image);
  `scripts/check_distribution_artifacts.py` now asserts both on the built
  artifacts.

### Bounded per-call resources

A caller that has to process something larger (an uploaded document, a big
dataframe) can ask for more memory, scratch space or time for a single run, but
only up to ceilings the operator sets:

```python
from baselith.core.services.sandbox import Resources, SandboxService

result = await SandboxService().execute_code_async(
    code,
    resources=Resources(memory_mb=1024, tmpfs_mb=512, timeout_s=120),
)
```

Each field is `min(requested or default, ceiling)`, where the defaults are
128 MiB / 64 MiB / `SANDBOX_TIMEOUT` and the ceilings are
`SANDBOX_MAX_MEMORY_MB` / `SANDBOX_MAX_TMPFS_MB` / `SANDBOX_MAX_TIMEOUT`
(`resources.clamp`, in `baselith/core/services/sandbox/resources.py`). The
ceilings default to **today's fixed limits** (128 / 64 / 30), so a request is
inert until an operator raises them; a request above a ceiling is silently
clamped, never refused. `build_sandbox_runtime_kwargs(resources=...)` applies the
clamped memory and tmpfs size; the timeout becomes the effective wait of
`execute_code_async`. Only those three values move per call: capabilities, the
read-only root, the `noexec` tmpfs, `pids_limit` and the ulimits (including the
64 MiB per-file `fsize` cap) stay fixed. Without `resources` the call behaves
exactly as before, and the streaming path and the warm pool keep the defaults.

### File transfer through stdin and stdout

A run can be handed files and give files back without a bind mount, so the same
call works against the local socket, a remote TCP daemon and Docker-in-Docker:

```python
from baselith.core.services.sandbox import FileTransfer, Resources, SandboxService

result = await SandboxService().execute_code_async(
    "import csv, os\n"
    "rows = list(csv.reader(open('/tmp/in/data.csv')))\n"
    "open('summary.csv', 'w').write(f'rows,{len(rows)}\\n')\n",
    files=FileTransfer(inputs={"data.csv": data}, max_output_files=5),
    resources=Resources(memory_mb=1024, tmpfs_mb=512, timeout_s=120),
)
result.outputs          # {"summary.csv": b"rows,42\n"}
result.output_refusals  # {"huge.bin": "too_large"}
```

The hardened container has a read-only root and a `/tmp` tmpfs, which neither
the Docker archive API (the daemon refuses uploads into it) nor `docker cp` reaches, so
the files travel through the container's own stdin and stdout
(`baselith/core/services/sandbox/transfer.py`). The container is created with
the usual `build_sandbox_runtime_kwargs(resources=...)` plus an open stdin and
the `none` logging driver, and runs a fixed, trusted bootstrap,
`python -c BOOTSTRAP` (`baselith/core/services/sandbox/bootstrap.py`; never
model-written):

1. Before starting the container the parent opens two attach streams, one for
   stdin and one for stdout and stderr. A reader thread demultiplexes the
   second into bounded windows from the first byte on. Nothing is read from
   the daemon's logs, so log rotation, retention limits and the logging driver
   cannot lose an archive. The parent then sends an 8-byte big-endian length
   followed by an uncompressed tar: the code as the member `__code__.py` (not
   argv, so the 128 KiB argument limit does not apply; the cap is 1 MiB), then
   the inputs (`pack_inputs`).
2. The bootstrap extracts **regular files with flat names only**
   (`[A-Za-z0-9._ -]{1,120}`, no separators, no leading `..`, at most 64 files,
   no more bytes than the parent announced) into `/tmp/in`. A link, a device, a
   directory or a path aborts the run with exit code 2 before any code runs.
3. It writes the code to `/tmp/run/main.py` and runs it in a **child**
   interpreter from `/tmp/out`, with stdin closed, stdout and stderr inherited
   and the bootstrap's environment keys removed. The child's own shutdown
   (flushing files left open, joining non-daemon threads, `atexit`) finishes
   before anything is collected. `sys.argv[0]` is the script path, and
   inputs or outputs named like a module (`csv.py`) are never importable,
   because the script's directory holds nothing else. The child's exit status
   is the run's. Past the bootstrap's deadline the child is killed with exit
   code 124; the deadline is the parent's timeout minus `max(2 s, 10 %)`, so a
   slow run still returns what it printed and wrote. Every process the code
   left behind is then killed.
4. The bootstrap then writes `\n<boundary>\n` and the base64 of a tar of
   `/tmp/out`: regular files only, no recursion, symlinks never followed, at
   most `max_output_files` (default 16) and `max_output_bytes` (default 64 MiB,
   a running total). Everything else is listed in `output_refusals` as
   `too_many`, `too_large`, `bad_name` or `not_a_file`. If `/tmp/out` holds
   more entries than the bootstrap scans (4096), the key `"*"` carries
   `listing_truncated`.

The boundary is `secrets.token_hex(16)`, new on every run, and the parent takes
its **last** occurrence: what comes before is the code's stdout (capped at
1 MiB before decoding), what follows is the archive. The code runs as the same
uid in the same container and can read the boundary from `/proc`, so the
archive is untrusted: the boundary only frames the output and is not a secret.
`unpack_outputs` parses the archive in memory and checks every member again
(name, type, count, bytes), keeping at most 64 refusals. When no usable
archive arrives (missing boundary, oversized or corrupt archive), the result
carries `output_refusals == {"*": "archive_missing"}` and a stderr note, and
the run counts as failed: `exit_code` is 1 if the code itself exited 0.
stderr keeps 256 KiB from each end. Outputs are collected even when the code
fails: `exit_code` tells the caller whether to keep them. If the parent's own
timeout expires first, the container is killed and the result has exit code
124, the output captured so far and no files.

File transfer is **docker-provider only**: with `SANDBOX_PROVIDER=sbx`,
`execute_code_async(files=...)` raises
`ValueError("file transfer needs the docker sandbox provider")`. It also refuses
`mounts`, languages other than python, a single input over the 64 MiB per-file
`fsize` limit and inputs larger than the run's `/tmp`. `BASELITH_SANDBOX_*`
environment keys belong to the bootstrap, so the parent drops any a caller
passes in `envs`. Static analysis, metering and `budget=` apply as on any other
run, and the container is always removed.

### Compute Metering & Budget Charging

Every `ExecutionResult` carries `compute_seconds` (metered wall-clock seconds;
`0.0` when execution never started, e.g. a static-analysis rejection) and
`cost_usd` = `compute_seconds × SandboxConfig.cost_per_compute_second` (env
`SANDBOX_COST_PER_COMPUTE_SECOND`, **default `0.0`** — the rate at 0 keeps
`cost_usd` at 0 while `compute_seconds` is still recorded). The timeout path
is metered too: a timed-out run charges the full timeout wall-clock.

`execute_code_async(..., budget=)` accepts a `LoopBudget`-shaped object with a
`charge(cost_usd)` method; the metered cost is charged after each execution,
and `BudgetExceededError` **propagates to the caller** — sandbox compute
counts against the same USD cap as LLM spend (see
[Orchestration › `LoopBudget`](orchestration.md#loopbudget-iteration-cost-token-cap)).
The MCP `execute_code` tool charges the ambient request budget
(`get_active_budget()`) the same way; a budget breach there surfaces as the
tool's structured error result.

### Streaming Execution

`execute_code_stream()` (same parameters as `execute_code_async`, including
`budget=`) yields output incrementally as plain-dict frames
(`baselith/core/services/sandbox/streaming.py`, `StreamFrame` exported from
`baselith.core.services.sandbox`):

```python
async for frame in sandbox.execute_code_stream("print('hi')"):
    if frame["stream"] in ("stdout", "stderr"):
        print(frame["stream"], frame["data"])
    else:  # terminal frame
        print(frame["exit_code"], frame["compute_seconds"], frame["cost_usd"])
```

- Output frames are `{"stream": "stdout"|"stderr", "data": str}`, terminated
  by exactly one `{"stream": "exit", "exit_code": int, "compute_seconds":
  float, "cost_usd": float}` frame.
- The same static-analysis pre-screen and timeout apply as on the blocking
  path; **on timeout the container is killed** and the exit frame reports
  `exit_code == -1` with `compute_seconds == timeout`.
- The Docker backend attaches to the container's demuxed output from a worker
  thread. The output is untrusted, so it is **bounded**: the hand-off queue
  holds at most `STREAM_QUEUE_MAXSIZE` (256) frames and the reader blocks while
  the consumer is slow (backpressure on the container's pipe), and at most
  `MAX_STREAM_OUTPUT_BYTES` (8 MiB) are forwarded — the rest is dropped behind
  one stderr frame carrying `"truncated": true`, while the container still
  runs to its exit frame.
- **A consumer that leaves kills the container.** Client disconnect,
  cancellation or `aclose()` releases the reader thread and kills the
  container, which the reader then removes — an abandoned stream no longer
  keeps either alive until the timeout.
- The **sbx CLI has no streaming primitive**, so that backend
  degrades to run-to-completion and emits the collected output as single
  stdout/stderr frames before the exit frame.
- With a `budget=`, the cost is charged just before the exit frame is
  yielded, so `BudgetExceededError` propagates through the generator.

### Sandbox Configuration

The sandbox behavior is controlled via environment variables:

```env
# Provider: 'docker' (default) or 'sbx'
SANDBOX_PROVIDER=sbx

# Docker specific
SANDBOX_IMAGE=python:3.12-slim
SANDBOX_DOCKER_SOCKET=/var/run/docker.sock   # honoured only when set explicitly
SANDBOX_ENABLE_NETWORK=false                 # true = bridge network (egress)

# Sbx specific
SANDBOX_SBX_PATH=sbx
SANDBOX_SBX_PROFILE=default

# General
SANDBOX_TIMEOUT=30

# Ceilings for per-call Resources requests (defaults = the historical limits)
SANDBOX_MAX_MEMORY_MB=128                    # MiB, 64..16384
SANDBOX_MAX_TMPFS_MB=64                      # MiB, 16..8192
SANDBOX_MAX_TIMEOUT=30                       # seconds, 1..3600

# Metering: USD per wall-clock compute second (0.0 = record time, charge nothing)
SANDBOX_COST_PER_COMPUTE_SECOND=0.0
```

The Docker client connects through `docker.from_env()` (`DOCKER_HOST`, the
TLS variables, the default socket). `SANDBOX_DOCKER_SOCKET` pins it to
`unix://<socket>` instead, but only when the variable is set explicitly and
`DOCKER_HOST` is unset: the field's default value alone changes nothing, and a
`DOCKER_HOST` pointing at a remote sandbox daemon always wins.

!!! warning "Network egress for untrusted code is opt-in"
    `SANDBOX_ENABLE_NETWORK=true` lets agent-supplied code reach anything the
    Docker bridge can route to: the internet, and possibly services on the
    host's networks. It applies to every Docker sandbox the process starts
    (one-shot, streaming and pooled). Leave it off unless the workload needs
    egress.

!!! note "Installation"
    To use the `sbx` provider, you must install the `sbx` CLI tool on your host. On macOS, use `brew install docker/tap/sbx`.

---

## Optimizer

LLM-driven prompt tuning for agents (`baselith/core/optimization/optimizer.py`).
`PromptOptimizer` takes the `FeedbackCollector` it mines for negative feedback
(the LLM service is resolved lazily through `get_llm_service()`) and an
optional `tune_evaluator` consulted by the auto-tune eval gate
(`BASELITH_OPTIMIZER_EVAL_GATE=true`; with the gate enabled and no evaluator,
applications are refused — fail closed).

```python
from baselith.core.optimization.optimizer import PromptOptimizer, TuneResult

optimizer = PromptOptimizer(feedback_collector=collector)

# Dry-run: get suggestion without applying.
# Returns None when the LLM service is unavailable or the agent has no
# negative feedback (score < 0.6) to learn from.
result: TuneResult | None = await optimizer.auto_tune(agent_id="summarizer-v2")
if result is not None:
    print(result.suggestion)   # refined system-prompt text (str)
    print(result.applied)      # False (dry_run=True by default)

# Auto-apply via callback: async (agent_id, new_prompt) -> bool
async def apply_prompt(agent_id: str, new_prompt: str) -> bool:
    await prompt_store.save(agent_id, new_prompt)   # your persistence
    return True

result = await optimizer.auto_tune(
    agent_id="summarizer-v2",
    apply_fn=apply_prompt,
    dry_run=False,
)
print(result.applied)            # True
print(optimizer.get_history())   # [{agent_id, suggestion, applied, dry_run}, ...]
```

### `TuneResult` Fields

| Field            | Type    | Description                            |
| ---------------- | ------- | -------------------------------------- |
| `agent_id`       | `str`   | Agent that was tuned                   |
| `suggestion`     | `str`   | LLM-generated system-prompt refinement |
| `applied`        | `bool`  | Whether the suggestion was applied     |
| `previous_score` | `float` | Performance score before tuning        |

### Optimization Loop (event-driven)

The `OptimizationLoop` subscribes to `EVALUATION_COMPLETED` events and triggers `auto_tune()` automatically when an agent's score drops below a threshold.

```python
from baselith.core.optimization import OptimizationLoop

loop = OptimizationLoop(
    feedback_collector=collector,
    apply_fn=apply_prompt,
    threshold=0.5,     # trigger when score < 0.5
    dry_run=False,     # actually apply suggestions
)
loop.start()   # subscribes to EventBus
# ... evaluation events flow in ...
loop.stop()
```

**Event flow**: `FLOW_COMPLETED` → `EvaluationService` (judged share of the sampled flows, `EVAL_ONLINE_JUDGE_RATE`) → `EVALUATION_COMPLETED` → `OptimizationLoop` → `auto_tune()` → `OPTIMIZATION_COMPLETED`

---

## Indexing Service

Incremental document indexing with fingerprint-based change detection.

```python
from baselith.core.services.indexing import get_indexing_service

indexing = get_indexing_service()

# Index all configured document sources (incremental)
stats = await indexing.index_documents(incremental=True)
print(f"New: {stats.new_documents}, Skipped: {stats.skipped_documents}, Deleted: {stats.deleted_documents}")

# Ingest a single file
stats = await indexing.ingest_file("/path/to/doc.pdf", collection="default")
```

`ingest_file()` validates paths against `DOCUMENTS_ROOT`:

- Absolute paths are allowed only if they stay inside the configured documents root.
- Relative paths are resolved relative to `DOCUMENTS_ROOT`.
- Paths outside that root are rejected to prevent path traversal and accidental indexing of arbitrary files.

Example with a relative path:

```python
# If DOCUMENTS_ROOT=documents, this resolves to ./documents/manuals/guide.pdf
stats = await indexing.ingest_file("manuals/guide.pdf")
```

### Batch Flush & Failure Isolation

Documents are accumulated up to `INDEX_BATCH_SIZE` (default 32) and flushed in a
single `vectorstore.index()` call — one embedding pass and one bulk upsert per
batch. If a batch fails, each document is retried on its own so one poison
document cannot drop the whole batch.

A batch counts as failed both when `index()` raises **and** when it reports
fewer written documents than were handed to it; the vector store turns
embedding/upsert errors into a reduced count rather than an exception, so the
count is what decides. A document is fingerprinted into the registry only after
the store confirms it was written — recording a document that never landed
would make every later incremental run skip it, losing it permanently. Documents
that could not be written are counted in `stats.failed_documents`, show up as the
run's `error` in `GET /index/status`, and are tried again by the next run.

That isolation is only as strong as the store's error reporting, which is why
the indexing path upserts durably (`wait=True`, see *Write Durability* above).

### PDF Reader Strategy

Filesystem ingestion keeps the legacy pypdf/OCR reader as the stable fallback,
and the `documents` extra / full Docker image now include Docling for richer PDF
structure. The selection is controlled by `DOCUMENTS_PDF_READER`:

- `auto` (default): try Docling first, then fall back to pypdf/OCR if Docling is
  unavailable or cannot parse the file.
- `pypdf`: force the previous reader path.
- `docling`: require Docling for PDFs and skip files that cannot be parsed by it.

The container image carries Docling's layout, table and OCR models, so it reads
PDFs and scans without network access. An image built with `ML_RUNTIME=remote`
has no Docling models and uses the fallback. Reading a PDF takes up to 2.4GB of
memory, or 2.8GB with the local embedder in the same process: see
[Deployment](../advanced/deployment.md).

On macOS the reader runs Docling's models on the CPU: its layout model does not
work on Apple's GPU, which Docling would pick on its own. Set `DOCLING_DEVICE`
(`auto`, `cpu`, `mps`, `cuda`, `cuda:N`) to choose the device yourself. On other
systems the choice stays with Docling.

When Docling is active, the reader sends structured chunks to the vector store
instead of only raw full-document text. Each chunk keeps page numbers, headings,
provenance, original text, and a compact same-page context window. The embedding
text remains compact and metadata-aware, while the stored payload keeps the
larger prompt context. This preserves the normal vectorstore indexing contract:
embeddings, tenant isolation, bulk upsert, and search all still happen in
`VectorStoreService`.

The default Docling budgets are intentionally close to the lab baseline:
`DOCLING_TARGET_CHUNK_TOKENS=240` for embedding-sized chunks and
`DOCLING_CONTEXT_TOKENS=520` for the retrieved prompt context. Tune them only
when the corpus shape requires it; the core fallback remains deterministic for
minimal installations that do not include the `documents` extra.

### Notion source

The `document_sources` plugin registers a `notion` source next to `filesystem` and
`web`. It is **inert until `NOTION_API_TOKEN` is set**: an integration token that
can read every Notion page shared with that integration.

| Variable | Meaning |
| -------- | ------- |
| `NOTION_API_TOKEN` | The integration token (a `SecretStr`: never in a repr, a log line or an error message) |
| `NOTION_ROOT_PAGE_IDS` | Comma-separated page ids to index **with their sub-pages**; empty indexes every page shared with the integration |
| `NOTION_MAX_PAGES` | Stop after this many pages (default 200) |

Each readable page becomes one markdown document: its title as the `#` heading,
then headings, paragraphs, bulleted, numbered and to-do lists, quotes, callouts,
code, tables, equations and bookmark links, with nested blocks indented and
followed up to six levels deep. Images, files, databases, and block types the
converter does not know are skipped, never guessed at. Archived pages and pages
with almost no text are skipped. The metadata carries `origin: notion`, the page
`url` as `source`, `title`, `page_id` and `last_edited`; the fingerprint is the
content hash, so an unchanged page is not re-embedded on the next incremental run.

The source is built to keep the token where it belongs:

- **Fixed egress.** The host is `api.notion.com` and is not configurable, so the
  token can only ever be sent there. Requests go through the SSRF-hardened client.
- **Ids are validated** (a UUID, dashes optional) before they are placed in an API
  path, including ids that come back from the API itself.
- **Rate limits are honoured**: about three requests a second, `429` is retried
  after `Retry-After` (capped at 30 s) and `5xx` with backoff, each three times.
  A client error is not retried.
- **Errors carry the status code only**, never the response body.
- A page that cannot be read (not shared with the integration, or the API keeps
  failing) is skipped with a warning, and the run then removes nothing from this
  source (see [Stale Document Cleanup](#stale-document-cleanup)); a rejected token
  stops the run, because no page can be read.

Share the pages with the integration in Notion (**Connections**) before indexing:
an integration sees nothing it was not explicitly given.

### Persistence

The index registry, which says what is indexed and from which version of each
document, is kept in Redis, so an incremental run after a restart only touches what
changed. There is one registry **per tenant, provider and collection**, under
`<CACHE_REDIS_PREFIX>:<tenant>:indexing-state:v2:<provider>:<collection>`: what one
tenant has indexed says nothing about another's copy, and erasing a tenant erases its
registry too. A run indexes for the tenant bound when it starts.

A document is skipped only when its content is unchanged **and** it was written with
the current settings. Changing any of these makes the next incremental run embed the
affected documents again, and a warning says how many:

- the embedding model, its dimension or the document prefix;
- the chunk sizes, or hierarchical chunking on or off;
- the collection, the provider or the tenant, because each has its own registry.

The registry is checked against the store at the start of a run. If Redis lost it, or
the store no longer holds anything for the tenant, every document is written again. A
missing collection is created.

Documents sent through the [knowledge API](knowledge-api.md) have no source to read
them from again: after a change of model or collection, send them again.

### Document ids

A file's id is its name plus a digest of its path under the documents root
(`readme-3f9c…`), so two files with the same name in different folders are two
documents. Moving or renaming a file makes it a new document, and the old one is
removed by the same run.

### Stale Document Cleanup

At the end of a run a document is deleted from the vector store only when **the
source it came from was read to the end and did not list it**. In every other case it
stays, and a warning says why:

| What happened | Effect |
| ------------- | ------ |
| One file deleted, the rest readable | Its document is removed |
| The root folder is missing, or a folder cannot be listed | Nothing from that source is removed |
| The source lists nothing at all, even if it can be read | Nothing from that source is removed: an unmounted volume looks the same as an empty folder |
| A file or page is there but gives no text | Its indexed version stays |
| A web page or the Notion API fails (timeout, 5xx, …) | Nothing from that source is removed |
| A linked web page answers 404 or 410 | Its document is removed |
| The source is switched off | Its documents stay |

There is no limit on how many documents one run may remove: a source that is read to
the end and lists only a few documents removes all the others.

**To empty the index on purpose**, empty or switch off the source, drop the collection
(through Qdrant's own API, or `DROP TABLE vs_<name>` with pgvector) and
restart or call `POST /reindex`: the collection is created again with what the sources
hold at that moment. This also drops what was sent through the knowledge API, for every
tenant. To empty one source while keeping the collection, leave one readable document
in it and reindex.

A custom source gets this protection by exposing two optional members. Without them,
a source that lists something is taken at its word.

- `listing`: an object with `incomplete` (why the last pass could not see everything,
  or `None`) and `unread` (ids of documents that are there but gave no text). The
  `document_sources` plugin ships `SourceListing` for it.
- `current_uid(document_id, metadata)`: the id the source gives today to a stored
  document that is its own, or `None`. It is what lets a run without a registry find
  the source's old documents.

---

### Background runs: `IndexBootstrapper`

`baselith/core/services/bootstrap.py` owns the one in-process indexing task slot the
HTTP surface shares. `schedule()` is the startup/bootstrap path (honours
`INDEX_BOOTSTRAP_ENABLED` and the change-detection shortcut);
`schedule_manual(mode)` is the operator path behind `POST /reindex` and
`POST /admin/reindex` — it ignores both, because an operator asked, but uses
the same slot, so it never overlaps a bootstrap and returns `False` (the routes
answer `409`) while one runs. Both start the run as a background task and
return at once; `status()` reports `running`, `mode`, `error`,
`last_completed` and `last_new_documents` (files indexed by the last finished
run), which is what `GET /index/status` — the routes' `status_url` — serves.

The start-up run has no request and so no tenant: it indexes for the platform tenant
(`PLATFORM_TENANT_ID`), the one whose credentials reach those routes. `error` is also
set when a run finished but was partial (a source not read to the end, documents that
could not be written); the next run is incremental and picks up what is missing.
`GET /health/ready` shows the same thing as `services.index`, without the reason.

## Human-in-the-Loop

Standard mechanisms for agents to request human intervention, approval, or clarification.

```python
from baselith.core.human import HumanIntervention

intervention = HumanIntervention(callback=my_ui_callback)

# Request approval (with timeout)
approved = await intervention.request_approval(
    "Deploy to production?",
    timeout=60,
    context={"environment": "prod"}
)

# Ask for input
name = await intervention.ask_input("What is the project name?")

# Present selection
env = await intervention.request_selection(
    "Choose deployment target:",
    options=["staging", "production"]
)
```

Timeouts are enforced via `asyncio.wait_for()`. If no response is received within `timeout` seconds, the request is auto-rejected with status `TIMEOUT`.

---

## Protocol Pattern

All services follow the protocol pattern:

```python
# baselith/core/interfaces/services.py
class LLMServiceProtocol(Protocol):
    async def generate_response(
        self, prompt: str, model: str | None = None, json: bool = False
    ) -> str: ...

    # A plain ``def``: the type of an async generator function.
    def generate_response_stream(
        self, prompt: str, model: str | None = None
    ) -> AsyncIterator[str]: ...


# Implementation (baselith/core/services/llm/service.py) — satisfies the protocol
# structurally and accepts additional optional tuning parameters
class LLMService:
    async def generate_response(
        self,
        prompt: str,
        model: str | None = None,
        json: bool = False,
        system_prompt: str | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        task_category: str | None = None,
        effort: str | None = None,
    ) -> str:
        # Concrete implementation
        ...
```

---

## Dependency Injection

Access services via DI:

```python
from baselith.core.di import ServiceRegistry
from baselith.core.interfaces import LLMServiceProtocol, VectorStoreProtocol

# In a handler
class MyHandler:
    def __init__(self):
        self.llm = ServiceRegistry.get(LLMServiceProtocol)
        self.vectorstore = ServiceRegistry.get(VectorStoreProtocol)
```

---

## Configuration

```env title=".env"
# LLM — LLM_API_BASE is the DEFAULT provider's endpoint; with
# LLM_PROVIDER=openai it reaches any OpenAI-compatible server
# (Azure OpenAI gateway, vLLM, LiteLLM, OpenRouter)
LLM_MODEL=llama3.2
LLM_API_BASE=http://localhost:11434
LLM_API_KEY=sk-...
LLM_REQUEST_TIMEOUT=120
LLM_CONNECT_TIMEOUT=5

# VectorStore
VECTORSTORE_HOST=localhost
VECTORSTORE_PORT=6333
VECTORSTORE_EMBEDDING_MODEL=BAAI/bge-m3
VECTORSTORE_EMBEDDING_DIM=1024
EMBEDDING_CACHE_TTL=604800   # 7 days
QDRANT_API_KEY=              # Managed/remote Qdrant only (SecretStr)
QDRANT_HTTPS=false           # TLS for the Qdrant REST endpoint
QDRANT_PREFER_GRPC=false     # gRPC (VECTORSTORE_GRPC_PORT) instead of REST
VECTORSTORE_TIMEOUT_SECONDS=30.0

# Vision — VISION_PROVIDER picks the provider; the model is per provider
VISION_PROVIDER=openai
VISION_OPENAI_MODEL=gpt-4o
VISION_ANTHROPIC_MODEL=claude-opus-5
VISION_GOOGLE_MODEL=gemini-3.8-flash
VISION_OLLAMA_MODEL=llava

# Voice — there is no language setting; pass language= per call to
# VoiceService.speech_to_text(audio_data=..., language="it")
VOICE_PROVIDER=google
VOICE_ELEVENLABS_MODEL_ID=eleven_multilingual_v2
VOICE_ELEVENLABS_STABILITY=0.5
VOICE_ELEVENLABS_SIMILARITY_BOOST=0.75
VOICE_EMBEDDING_MODEL=all-MiniLM-L6-v2
```

## Inference services

`baselith.core.services.inference` provides `EmbeddingService`, `RerankService` and a
tenant-scoped `ScopedVectorStore` over one server-mode Qdrant client, plus a
blocking bridge for synchronous plugins. Plugins call these instead of loading
models or opening Qdrant clients themselves. The wire protocol is pluggable
(`baselith/core/services/inference/_protocols.py`): TEI by default, or an
OpenAI-compatible `/embeddings` and a Cohere- or NIM-style rerank for a
customer's own servers. `EmbeddingService` refuses vectors whose size differs
from the configured `dim` before they reach a collection. Against vLLM, set
`*_TRUNCATE_PROMPT_TOKENS=-1` so an over-long input is cut as TEI cuts it,
instead of failing its whole batch with `400`. See
[Inference Services](../advanced/inference-services.md).

`baselith.core.services.retrieval.Reranker` follows the same rule: with the rerank
service configured it scores through TEI instead of loading a CrossEncoder.
