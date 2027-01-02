---
title: Upgrade Notes
description: Behaviour changes an operator must know before upgrading
---
<!-- markdownlint-disable MD046 -->

The generated [CHANGELOG](https://github.com/baselithcore/baselithcore/blob/main/CHANGELOG.md)
lists *what* changed, commit by commit. This page lists the changes that alter
how a **running deployment behaves** — a default that flipped, a call that now
refuses, a signature that moved. Read it before rolling a release forward.

For the policy that governs when a change is allowed to appear here at all, see
[Versioning & Deprecation](versioning-and-deprecation.md). For the v0.3.x →
v0.4.0 module moves, see the [Migration Guide](migration-guide.md).

---

## A run is explained from its id, and its traces, metrics and cost are complete

Items 1 to 5 may ask something of you.

1. **The production templates delete old runs.** `configs/.env.production` and the Helm
   values keep finished runs and completed tool-ledger rows for 90 days; `compose.yaml`
   reads the same file. Set `RETENTION_CHECKPOINT_DAYS=0` and
   `RETENTION_TOOL_LEDGER_DAYS=0` to keep them. Without the templates nothing expires,
   as before, and a destruction hold always wins.
2. **Vision, image and hosted-embedding calls cost money in the books too.** They count
   in the run budget, the tenant's spend and the usage reports, so a run can now reach a
   limit it never met. An embedding model without a price, your own OpenAI-compatible
   server on a public hostname included, is charged the dearest embedding rate we list
   ($0.13 per million tokens). Use its internal hostname, or
   `BASELITH_UNKNOWN_MODEL_COST_POLICY=zero`, to charge nothing.
3. **Prometheus signs in.** Both Compose files scrape as the user `metrics`: set the same
   `METRICS_PASSWORD` for the API and for Compose, and add `api` to `TRUSTED_HOSTS`.
   Without the password the target gets 401, then 429. Needs Compose 2.23.1 or later.
4. **Labels changed value.** `mas_chat_request_errors_total{reason="exception"}` is now
   one of `provider_unavailable`, `run_failed`, `budget_exceeded`, `input_blocked`,
   `invalid_request`, `conflict`. `mas_llm_errors_total{model}` names a local model
   `ollama/…` or `vllm/…`, as the `gen_ai_*` metrics do, and counts vision and image
   failures. `mas_tool_rate_limited_total` names at most 100 tools per process, then
   `other`.
5. **Span names changed.** `execute_tool tot:<hash>…` is now `step <name>`, with the rest
   in `baselith.step.scope`. Swarm agents a model named share `invoke_agent dynamic`;
   their name is in `gen_ai.agent.name`. Paths and queries of incoming requests are
   masked, so search by `http.route` or by `baselith.run.id`.
6. **A failed run marks its agent span** with an error code. The message and the stack
   trace stay in the log. The span now includes the output guard and the final save.
7. **`gen_ai.response.model` is only what the provider returned.** What it used to hold
   is in `gen_ai.baselith.serving_model`.
8. **Run events have a `schema_version`**, and `tool_result` is also sent for a refused
   or failed call: it carries `outcome`, `duration_ms` and `error_code`, and can arrive
   without a `tool_call` before it. A replica passes on event types it does not know,
   between replicas of this release or later.
9. **With Redis stalled, progress events past 2048 per process are dropped.** Outcomes
   are kept, and the run's next event says how many are missing in `missed_events`.
10. **Without a token cap**, and with `ORCHESTRATOR_CONTEXT_WINDOW_TOKENS` unset, token
    pressure is measured against the model's published context window.

11. **A queue worker serves its jobs' metrics** on port 9091, in the Helm chart when
    `serviceMonitor` and `worker` are enabled, and in Compose without publishing it. It
    takes only `METRICS_USERNAME` and `METRICS_PASSWORD`: a monitor that signs in as the
    administrator gets 401. `worker.metrics.enabled: false` turns it off.
12. **Crash recovery leaves alone the runs the orchestrator did not start.** If you keep
    your own `Checkpoint` in the store, resume it yourself, or give it the `intent` of a
    registered handler to have the sweep re-enter it.

See [Orchestration](../core-modules/orchestration.md) and
[Observability](../core-modules/observability-module.md).

## Every tool call passes one gate, and leaves a record of how it ended

What a running deployment can notice. Items 1 to 4 may ask something of you.

1. **MCP clients can be refused.** An inbound `tools/call` now meets the hooks and the
   rate limit an agent's own tools meet. So do TOOL, HTTP and CODE nodes of a workflow,
   each browser action and each sandbox run of the coding agent. For one minor release
   `MCP_GOVERNED_TOOL_CALLS=false` puts inbound calls back on the autonomy check alone.
2. **A contract that lists tools must list the new names**: the browser actions
   (`browser_click` and the like) and `execute_code` for the coding agent. Both count on
   the tool-call cap of the request.
3. **The audit trail says more.** The event that closes a call (`tool.invoke`, or
   `tool.blocked` when it was refused) carries `outcome` (`success`, `failure`, `refused`,
   `unknown`), `duration_ms` and `run_id`, and a tool that failed is no longer recorded
   as a success. A call that can change something also writes `tool.start` before it
   runs; the two share `details.call_id`. Do not count `tool.start` as a second call.
4. **Connector tools are audited as `<name>.<action>`.** A filter on
   `connector:<name>` should also match `details.connector`.
5. **`MCP_AUTONOMY_LEVEL` applies over HTTP too.** `fully_autonomous` now lets HTTP
   clients run tools with side effects.
6. **Two MCP tools with one name are an error.** The second used to replace the first.
   Call `unregister_tool` before registering a name again.

## Every execution loop ends a run the same way

A pending approval, a spent budget, a lost lease and an administrator's stop now leave
every loop as what they are. Some used to turn them into a failed step and carry on. If
you call these classes yourself:

1. **`EngineeredLoop.run` and `ParallelToolExecutor.execute_parallel` raise them**;
   `Colony.execute_batch` raises a pending approval after its other tasks have finished.
2. **A failed `SkillResult` is a failure**: `success=False` from the parallel executor,
   a failed node in a workflow.
3. **An answer nobody could check is not valid.** `SelfCorrector` returns
   `is_valid=False` when its review failed, `PersonaEnsemble` leaves out the personas that
   failed and raises when all did, `InternalDebate` raises when a whole round failed.
4. **In a workflow, a spent budget is never retried** nor passed over by
   `on_error: continue`, and `execute()` raises a lost lease or a stop.
5. **Prompts that quote outside text carry its envelope**: workflow LLM and agent nodes,
   lessons, graph relations. Their text changes, and so does a prompt cache built on it.

The guarantees are listed loop by loop in
[Execution Loop Contract](../architecture/execution-loop-contract.md).

## A cancel is confirmed, and everything can be stopped at once

1. **The run-events bridge is on by default** in the Helm chart and in both Compose
   files: cancels, emergency stops and run events cross the cache Redis. Set
   `BASELITH_RUN_EVENTS_BRIDGE=""` for a deployment without Redis.
2. **Cancelling a run in another process can take three seconds**, and answers **409
   `run_executing_elsewhere`** when that process does not confirm. It used to answer 202
   whatever happened. During a rolling upgrade a process of the older release gives this
   409 even when it did stop.
3. **A cancelled job gives up its remaining attempts.**
4. **`/run-stops` is new**: an administrator stops every run, a tenant's or an agent's,
   and the stop also holds for what starts later, until it is lifted. See
   [Orchestration](../core-modules/orchestration.md).

## A typo in a security setting stops the start

1. **An unknown `BASELITH_COMPLIANCE_PROFILE` in strict mode, or an unreadable value of
   the strict switch itself when a profile is set, stops the start.** Both used to leave the deployment without
   strict checks. Check the spelling before you upgrade.
2. **An unknown `BASELITH_PLUGIN_PERMISSIONS` means `enforce`**, and under `enforce` a
   declaration that cannot be read is refused, in the worker too.
3. **The text of an upstream error stays in the log.** Callers get `error_code`, the run
   id, the kind of error and its HTTP status. Code that reads the message must read
   `error_code` instead.
4. **A revision of a learned skill waits for a person**, as a new skill already did, and
   expires after seven days undecided; the live version stays in use. To publish on the
   score alone, pass `AutonomyPolicy(level=AutonomyLevel.FULLY_AUTONOMOUS)`.

## Long conversations keep what the user said

1. **The user's own turns are cut last.** When that happens the result says so
   (`history_shortened`, `user_text_cut`). A model may not notice the note left in the
   text: act on the field.
2. **Text ReAct and document answers shorten and retry** when the model says the request
   is too long, up to three times. They used to fail.
3. **An overflow on a stream raises `LLMContextOverflowError`**, not a generic streaming
   error.

## One policy for a run, in three profiles

Nothing changes until you choose a profile: the limits are the same as before.

1. **New with no profile set**: one `tool_without_category` warning for each tool that
   declares no category, and the policy's fingerprint in the audit trail, in job metadata
   and in checkpoints.
2. **Before `ORCHESTRATOR_RUN_PROFILE=enterprise-secure`**, give every tool its category:
   one without is refused. Inbound MCP calls with side effects are refused as well,
   because nobody can be asked to approve them.
3. **Install the tenant resolver in the worker too** (`set_run_policy_resolver`).
4. **A paused workflow keeps its approval gate when it is resumed.**

See [Run policy](../core-modules/orchestration.md#run-policy).

## The document index is rebuilt once

What a running deployment can notice. Items 1 and 5 may ask something of you.

1. **The first indexing run after the upgrade embeds every document again**, unchanged
   ones too, because the existing index may be incomplete. It costs one embedding pass
   over your documents and is announced once in the log (`No usable index registry for
   …`). It starts on its own at start-up; with `INDEX_BOOTSTRAP_ENABLED=false` it starts
   with your next `POST /reindex`. Other tenants' indexes are rebuilt by their own next
   run.
2. **The index is filled at start-up with the default settings.** The start-up run used to
   fail under strict tenant isolation, and the log was the only place that said so.
3. **Document ids of files change**, because files with the same name in different folders
   used to overwrite each other. The same run removes the old copies once the new ones are
   written. A document id you saved elsewhere (a citation, a link) no longer resolves.
   Documents sent through the knowledge API keep their ids and are not touched.
4. **Changing the embedding model, the chunking or the collection now rebuilds the index**
   at the next run. It used to leave the old vectors in place.
5. **A source that cannot be read, or that lists nothing, no longer empties the index.** If
   you relied on that to clear it, see
   [Stale Document Cleanup](../core-modules/services.md#stale-document-cleanup).
6. **Rolling back rebuilds the index again**, under the old ids, and the release you roll
   back to does not remove the documents written under the new ones. Drop the collection
   before you start it.

---

## The container image reads PDFs with Docling

What a deployment of the published image can notice. Item 1 may ask something of you.

1. **The API and the worker need more memory to read a PDF**: 2.4GB at the peak, 2.8GB with
   the local embedder in the same process. The compose files and the chart now allow 4GB.
   If you set your own limits, raise them, or set `DOCUMENTS_PDF_READER=pypdf` to keep the
   plain-text reader: under a lower limit the kernel kills the container.
2. **PDFs give tables, headings and the text of scans.** The image had Docling without its
   models and without a library it needs, so every PDF silently went to the plain-text
   reader. The next indexing run reads your PDFs again and replaces their chunks. It takes
   longer: about two seconds a page on two cores.
3. **The image is about 460MB larger**, 410MB of it to download. One built with `ML_RUNTIME=remote` is unchanged.

---

## A release can be rolled back without touching the database

What a running deployment can notice. Items 1 and 3 may ask something of you.

1. **Going back to 1.10.0 or earlier needs `DB_MIGRATIONS_ON_STARTUP=false`** (with Helm also
   `migrations.enabled=false`): those releases stop at a schema they do not know. Later ones
   start on it and say so in the log. **Remove the setting when you upgrade again.** See
   [Rolling back a release](runbooks.md#rolling-back-a-release).
2. **A process that waits for another one's migrations gives up after 30 minutes** with an
   error. During the upgrade itself, a process of 1.10.0 or earlier that is waiting for the
   lock can still make the new one fail: let the old ones finish starting first.
3. **`backup-db.sh` reads `configs/.env.production` and the postgres container.** **If a value
   is only exported in your shell, write it in that file**: cron does not see it, and the
   backup fails. Dumps made earlier can still be restored.
4. **`restore-db.sh` and `restore_graph_backup.py` refuse a target that holds data.** The
   runbook shows how to set the current database aside; the graph script has `--clear`.

---

## Images are drawn by another model when none is named

OpenAI shut down `gpt-image-1`, the former default, on 23 October 2026, so a call to
`generate_image` without `model=` failed. It now uses `gpt-image-2.5-sunburst`, one of
the two replacements OpenAI names. Prices differ: name a model with `model=` if you
depend on one.

## The `mineru` extra is gone

What a running deployment can notice. Item 2 may ask something of you.

1. **`PDF_OCR_BACKEND` is `auto` by default**: MinerU when it is installed, Tesseract
   otherwise. No published image contains MinerU, so there nothing changes except that the
   warning about the missing package is gone.
2. **`pip install "baselith-core[mineru]"` no longer installs MinerU.** Its 3.x line needs a
   `transformers` with known vulnerabilities that will not be fixed there. **If you use it,
   install it yourself**: see
   [Migration guide › MinerU is no longer an extra](migration-guide.md#mineru-is-no-longer-an-extra).

---

## Text stays in the deployment, and holds stop the sweeps

What a running deployment can notice. Items 1, 2 and 5 may ask something of you.

1. **Sentry events carry no free text.** Exception messages, log lines, local variables and
   request data used to reach Sentry with what users typed and, in some cases, credentials. An
   event now has the exception class, the file and line, the route and the ids. **Sentry rules
   that match the text of a message stop matching: match on the class or the location.**
   `SENTRY_SEND_CONTENT=true` sends the text, masked.
2. **`GET /agent/status/{task_id}` answers only the user who queued the run.** Anybody else, an
   administrator included, gets `404`. **A run queued before the upgrade has no recorded owner:
   it still runs, but it cannot be polled.**
3. **Retention keeps what a destruction hold covers.** Rows that name nobody (chat feedback,
   A2A tasks, webhook deliveries, online evaluations) wait while their tenant has any hold.
4. **Purging a tenant under a hold stops** before anything is deleted and names the holds.
5. **Holds that cannot be read delete nothing**, and the sweep reports a failure. A store of
   your own without the `held` argument fails its sweep while something is held: **add the
   argument**, see [Privacy](../core-modules/privacy.md).

---

## A fork waits to be resumed

What a running deployment can notice. Items 1 and 2 may ask something of you.

1. **`POST /runs/{id}/fork` returns `status: not_started`**, and nothing executes until you call
   `POST /approvals/{id}/resume` (`POST /workflows/runs/{id}/resume` for a workflow). Before,
   crash recovery picked the fork up within minutes. **If you relied on that, resume it.**
2. **Forks made before the upgrade are still `running`** and will be recovered. **Cancel the ones
   you do not want to run** before you upgrade.
3. Retention never removes a fork that was not started: cancel it when you are done with it.

---

## Alerts that hold at low traffic

1. **`HighErrorRate` is about the whole deployment**: it no longer has an `instance` label. An
   Alertmanager route that matches on it needs changing.
2. **The `route` label of a mounted app is `/<mount>/{path}`.** A dashboard that filters on a
   longer path below a mount finds nothing.
3. **`HighMemoryUsage` compares with 4 GiB**, the limit of the `api` service in
   `compose.prod.yaml`. Change the two together.

---

## A failed run says that it failed

What a running deployment can notice. Items 2 and 5 may ask something of you.

1. **`POST /chat` has two more fields, `error` and `error_code`.** A failed run used to look
   like an answer whose text was an error message. The codes are `budget_exceeded`,
   `provider_unavailable`, `run_failed`, `input_blocked` and `invalid_request`. Both SDKs
   carry the fields.
2. **The HTTP status is still `200`, and becomes an error status in 2.0**: `429` for a
   budget, `503` for a provider that is down, `500` for the rest. A refused request stays
   `200`. Set `CHAT_ERROR_STATUS_CODES=true` to have it now: `/chat/stream` then ends a failed
   run with `event: error`, and the WebSocket with an `error` frame. Check that your client
   retries a `503` and not a `429`.
3. **A failed run is recorded as failed.** Its checkpoint used to say `completed`, so a retry
   with the same `Idempotency-Key` got the error text back. Now the retry runs again. In
   `/runs` you will see more `failed` runs than before: they failed before too.
4. **The text of a failed or refused run no longer enters the conversation history or the
   memory**, for a stream too.
5. **A queued agent run that returns a failure fails its job.** It was `completed`, with the
   webhook `agent.completed` and the error text as the answer. It is now retried like any
   failed job, and ends `failed` with `agent.failed`. A refused request or a spent budget is
   not retried. **If you read `agent.completed` only, subscribe to `agent.failed` too.**
6. **A reasoning run whose model is down fails** instead of answering with the user's own
   question, and a collaborative task in which no agent succeeded fails instead of
   answering "No results".

See [REST API › `POST /chat`](../api/rest.md#post-chat-send-message).

---

## One token cap per request

What a running deployment can notice. Item 1 may ask something of you.

1. **A request may use 400,000 tokens instead of 10,000.** Two caps counted the same tokens,
   and the lower one, `AGENT_MAX_TOKENS=10000`, stopped agent runs after a few turns. Now
   `ORCHESTRATOR_LOOP_MAX_TOKENS` is the only one. **If your `.env` sets `AGENT_MAX_TOKENS` or
   `LLM_BUDGET_MAX_TOKENS`, that cap still applies: remove the line**, or keep it knowing that
   it goes away in 2.0. The limit in money did not change: a run still stops at $0.50.
2. **A model call made outside any run is held to the same cap.**
3. **A very long message in the history is shortened** to 12,000 characters, its start and its
   end, in the prompt only (`CHAT_HISTORY_MAX_MESSAGE_CHARS`, `0` for no limit). A history
   that would take more than half of the token cap loses its oldest turns. Before, such a
   conversation failed on every new message.

See [Middleware › Cost control](../core-modules/middleware.md).

---

## A caller reads its own memories, and only the exposed collections

What a running deployment can notice. Items 1 and 2 may ask something of you.

1. **`kb_label` in a chat request must name an exposed collection.** A client could name any
   collection of the vector store, the one with agent memories included. Now only the default
   collection and those in `KNOWLEDGE_COLLECTIONS` are accepted, and another answers `403`.
   **If your clients send `kb_label`, list those collections.**
2. **`recall()` without `scope=` is deprecated.** It returns the memories of every user of the
   tenant. It works as before, raises a `DeprecationWarning`, and the argument is required from
   2.0. In a plugin, pass the caller's scope or `SHARED_SCOPE`: see
   [Memory › Owner scoping](../core-modules/memory.md#owner-scoping-recallscope).
3. **The outcomes of a simulation belong to the user who ran it.** Earlier ones have no owner,
   so the whole tenant still recalls them. They carry `type: simulation_outcome` in their
   metadata: delete them if that matters to you.

---

## A call with effects is not repeated on a guess

What a running deployment can notice. Items 1 and 2 may change how some runs end.

1. **A tool call whose answer was lost is not made again.** When a tool with effects timed
   out, or its connection broke after the request went out, the next attempt made the call
   again, and a payment could be taken twice. The call is now recorded as `unknown`, and the
   same call is refused until somebody settles it with `baselith ledger`.
   **Run `baselith ledger list` from time to time, or after an incident.**
2. **Only a tool that may be repeated is retried automatically**: one declared `read_only`, or
   with the new `idempotent=True`. A tool that declares no category counts as one with effects.
   If yours only reads, say so, or a broken connection is no longer retried.
3. **A workflow run resumed after a crash does not send a `POST` or `PATCH` again**, nor does it
   call a tool node twice. Declare `idempotent: true` in the node's configuration where a repeat
   is harmless.
4. **An agent a handler builds inside a request records its steps in that request.** After an
   approval, such a run used to start from the top and repeat what it had done.
5. **A `ToolLedger` of your own is no longer told of a lost answer through `fail`.** The entry
   stays `in_flight`, so the call is still not repeated. Add `async mark_unknown(key, reason)`
   if your ledger records or reports such a call.
6. **No migration is needed.** During a rolling upgrade the earlier version reads `unknown` as
   a call in progress and does not repeat it either.

See [Orchestration › When the answer is lost](../core-modules/orchestration.md#when-the-answer-is-lost).

---

## The queue worker starts like the API

What a running deployment can notice. Items 1 to 3 may ask something of you.

1. **A queued agent run finds your plugins.** Before, it had none of their intents, tools or
   policies. **A plugin's `initialize()` now also runs in the worker, once per agent job.** If
   one of yours opens a port, or starts a poller or a scheduler there, add `worker: false` to its
   block in `configs/plugins.yaml`, or guard that part with `process_role()`: see [Creating plugins › Background tasks](../plugins/creating-plugins.md#background-tasks).
2. **A worker refuses to start where the API would**: `AUDIT_CHAIN_REQUIRE_KEY` is set and there
   is no key, or `BASELITH_COMPLIANCE_PROFILE_STRICT` is on and the configuration has a gap. Give the
   worker the same variables and secrets as the API before you upgrade it.
3. **The audit records, traces and log lines of a job are no longer lost.** With the durable
   audit trail on, the worker must be able to write its file.
4. **The worker logs at the configured level and format** (JSON at INFO in production), with
   secrets masked. A log filter written for its old lines needs a look.
5. **A worker loads the enabled plugins once, when it starts**, and keeps their code in memory
   so that no job has to import it. With the bundled plugins this took about 0.75 s in a local
   measurement.

See [Task queue › What a worker sets up](../core-modules/task-queue.md#what-a-worker-sets-up).

---

## A provider that hangs leaves time for the next one

What a running deployment can notice. Items 1 and 2 may ask something of you.

1. **With a fallback chain, a provider has a share of the time to begin its answer**: 60 s with
   one fallback behind it, 40 s with two, out of the default 120 s. Before, the first one could
   use it all. An answer that is arriving is not cut. **If a slow local model is your primary,
   set `LLM_FALLBACK_STAGE_TIMEOUT` to what it needs**, or raise `LLM_FALLBACK_TOTAL_TIMEOUT`.
   Without a chain nothing changes.
2. **The recorded spend of a tenant goes up.** An interrupted stream, and the turn that took a
   run over its budget, were billed by the provider and recorded nowhere. If a tenant is close to
   its monthly budget, it may reach it sooner.
3. **A provider that hangs opens its circuit breaker**, and a client that disconnects no longer
   counts for or against it. A half-open breaker always closes or opens again.
4. **Opening a stream is tried three times** when the provider answers `429` or `5xx`.
5. **Ollama honours `LLM_MAX_TOKENS`, `temperature` and `seed`**, which it ignored: a long answer may
   now stop at the limit. Ollama and HuggingFace report errors like the other providers, so a model
   that does not exist (`404`) fails at once instead of moving to the next stage. Hosted
   HuggingFace models are called through the chat-completion route.
6. **New warning `llm_parameter_not_supported`**, once for each provider, model and parameter that the
   provider has no field for.

See [Services › LLM](../core-modules/services.md#one-contract-for-every-provider).

---

## A run that crashes its process is given up

What a running deployment can notice. Item 1 may change how some runs end.

1. **Crash recovery resumes a run at most three times without progress.** A run that took its
   process down was resumed by every sweep and could take down one replica after another.
   Now the sweep counts, and when the run was resumed three times without completing a new
   step it is marked `failed` with `resume_attempts_exhausted`. A completed step starts the
   count again. Approvals, explicit resumes, retried requests and retried jobs are not
   counted. **A run whose same step is interrupted four times in a row, by crashes or
   deployments, now fails**: raise `ORCHESTRATOR_RECOVERY_MAX_RESUME_ATTEMPTS`, or set `0`
   for no limit, as before.
2. **A run that was already resumed without progress is resumed after the others, alone.**
   After a crash, recovering several of them takes longer than it did.
3. **New metric `mas_recovery_resume_exhausted_total`.** Any increase deserves a look.
4. **Migration `023_checkpoint_resume_attempts`** adds a column with a constant default to
   `agent_checkpoints`; no row is rewritten. Apply it before the new version starts. The
   previous version ignores the column, so a rollback needs no downgrade. SQLite files gain
   it when they are opened.

See [Orchestration › Crash recovery](../core-modules/orchestration.md#a-run-that-never-advances).

---

## A disabled plugin stops serving, and a faulty one no longer stops the boot

What a running deployment can notice. Items 1 and 2 may ask something of you.

1. **A plugin that does not support this core, or whose configuration breaks its own
   schema, is now reported, and will be refused in a later release.** Look for
   `gate_violations` in `GET /api/plugins/`, or for `will be refused in a later release`
   in the log, and correct the manifest or the configuration.
   `BASELITH_PLUGIN_LOAD_GATES=enforce` refuses such a plugin already.
   `BASELITH_ENFORCE_PLUGIN_COMPAT=false` and `BASELITH_ENFORCE_PLUGIN_CONFIG=false` keep
   the plugin running after the default changes.
2. **A plugin's `initialize()` has 60 seconds.** A plugin that needs longer is marked
   `failed` and the boot goes on without it. If one of yours does slow work there, such as
   downloading a model, raise `BASELITH_PLUGIN_INIT_TIMEOUT` (`0` removes the limit).
3. **After `disable`, the plugin's routes answer `503`**, with the code
   `plugin_unavailable`. Before, they went on answering from the stopped plugin. Static
   files, mounts and WebSockets stop too.
4. **A request or an intent no longer brings a disabled plugin back.** Only `enable` or
   `reload` does. The same holds for a plugin whose reload failed.
5. **`enable` and `reload` without a `config` use the block in `configs/plugins.yaml`**, and
   so does `reload-all`. Before, the plugin restarted with an empty configuration. The body
   is now optional. To start a plugin with an empty configuration, send
   `{"config": {}}`.
6. **`reload` answers `restart_required: true` when the plugin has routes**, or a
   `setup_app_middleware` hook: they run the old code until the process restarts. The state
   is still `active` and `success` is still `true`. The message no longer says "reloaded
   successfully" in that case.
7. **A plugin that calls `sys.exit()` while it loads or starts is marked `failed`.** Before,
   it ended the process.

See [Plugins › Load-time Admission Gates](../core-modules/plugins.md#load-time-admission-gates)
and [What a disabled plugin answers](../core-modules/plugins.md#what-a-disabled-plugin-answers).

---

## Tool calls that change something run in order

What a running deployment can notice. Item 1 may make some turns slower.

1. **In a turn with several tool calls, only read-only calls overlap.** A write and a read
   asked for in the same turn used to run together, so the read could return the old value.
   Now a call that can change something waits for the ones before it and holds back the
   ones after it. **A tool that declares no `category`, such as a plain function in
   `Agent(tools=[...])`, counts as one that can change something**, so several of them in one
   turn now take the sum of their times. If they only read, declare
   `category="read_only"`; if they are independent, `concurrent=True`.
   `ORCHESTRATOR_ORDERED_TOOL_CALLS=false` restores the earlier behaviour.
2. **A conversation too long for the model no longer ends the run.** The agent loops shorten
   it and send it again, at most three times. The new `LLMContextOverflowError` is a
   `LLMClientError`, so code that catches the latter keeps working.
3. **An agent can read the part of a tool output that was cut**, if you give it
   `tool_output_reader()`. Nothing changes without it.

See [Agent › How a tool call runs](../core-modules/agent.md#how-a-tool-call-runs).

---

## Long Anthropic answers are no longer cut off, the LLM cap covers agents

What a running deployment can notice. Only item 2 may ask something of you.

1. **An Anthropic answer may take longer than `LLM_REQUEST_TIMEOUT`.** A turn that needed
   more than 120 s to write was cut off, billed, and sent again, up to three times. The
   timeout now measures how long the API stays silent. A turn still being written after ten
   minutes is given up and not repeated. If a synchronous `POST /chat` can take that long,
   the read timeout of your proxy (180 s in ours) is now what ends it: raise it, or use
   `/chat/stream`.
2. **`LLM_MAX_CONCURRENT_REQUESTS` now counts tool calls and agent turns.** It covered only
   plain generation, so an agent run ignored it. It is off by default. **If you set it,
   check that the number is right for agents too**; when it is too low, calls queue, and a
   request whose time runs out in the queue ends with `BudgetExceededError`.
3. **A database connection probed less than a second ago is not probed again**
   (`DB_POOL_CHECK_SKIP_SECONDS`, was `0`, now `1`). That is one round trip less per
   checkout on a busy service. After a failover, a connection probed in the last second fails
   its first query instead of being replaced quietly. Set `0` for the earlier behaviour.
4. **`values-production.yaml` sets `database.poolMaxSize: 10`** (was the default, 20): the
   overlay asked PostgreSQL for 440 connections at full scale-out and now asks for 220.
   Your own value still wins.
5. **While Redis is down, a request with an `Idempotency-Key` no longer waits two seconds.**
   After three failures in a row the check is skipped for three seconds at a time. Such
   requests already ran without duplicate protection.
6. **A plugin's bundles with a content digest in their name are cached for a year** by the
   browser (`assets/index-Bx3kQ9_a.js`). Files without one are revalidated as before.
7. **Migration `022_outbox_dead_index`** adds an index on the dead-lettered webhook events. It
   is built without blocking writes.

---

## Short background jobs no longer hang after their work

A document, indexing or agent job that finished while the database pool was still opening its
connections stayed "running" until its timeout killed it, although its work was done. Such a job
now closes its pool and returns.

- Each job opens its own connections and closes them at the end; it no longer leaves them to
  the exit of its process.
- **If your own job calls `asyncio.run` and uses the database, replace it** with
  `baselith.core.task_queue.job_loop.run_in_job_loop`, which has the same behaviour otherwise.

See [Task queue › Running async code in a job](../core-modules/task-queue.md#running-async-code-in-a-job).

---

## Killed background jobs reach the dead-letter queue

A job whose process was killed (out of memory, a crash in native code) or whose worker died
with it was marked failed in rq and never appeared in the dead-letter queue. Now it does,
once its retries are used up, with the reason in `error`.

- **The dead-letter count can go up after the upgrade.** Those jobs failed before too. An
  alert on the count may need a new threshold.
- **Check a killed job before you replay it.** One that ran out of memory will do so again.
- **Jobs lost earlier are still in rq's failed registry** until `TASK_QUEUE_FAILURE_TTL`
  (7 days) runs out.
- **A killed `POST /agent/async` run now ends as `failed`**, with the `agent.failed` webhook,
  once neither the queue nor the recovery sweep will run it again. Its status used to stay
  `running`. Give the worker and the API the same `ORCHESTRATOR_CHECKPOINT_*` and
  `ORCHESTRATOR_RECOVERY_*` settings: the worker reads them to know whether a sweep exists.

See [Task queue › Dead-Letter Queue](../core-modules/task-queue.md#dead-letter-queue-dlq).

---

## New releases of rq, sentry-sdk and OpenTelemetry work again

**Only for installations that resolve their own dependencies** (`pip install baselith-core`).
The published image and `uv sync` use the lockfile and were not affected.

1. **rq 3: every background job failed before it started.** Jobs that failed this way are in
   rq's failed registry (`rq requeue --all --queue <name>`), not in the dead-letter queue.
2. **sentry-sdk 3: error tracking stayed off**, with one `Failed to initialize Sentry SDK`
   line in the log at start.
3. **opentelemetry-sdk 1.46 with `TELEMETRY_LOGS_ENABLED=true`: telemetry stopped starting**,
   traces and metrics included. The log handler now comes from
   `opentelemetry-instrumentation-logging`, a new dependency. If you install with
   `--no-deps`, add it.
4. **Sentry no longer loads its integrations for model SDKs.** With `SENTRY_DSN` set, a
   process saves about 90 MiB, and Sentry traces no longer hold spans for OpenAI, Anthropic
   or agent-library calls. The framework's own telemetry still traces them.

---

## Copy the FalkorDB data out before you recreate its container

**Every Compose deployment that runs FalkorDB.** Do this before anything that recreates the
container: this upgrade, `docker compose down`, a change to its environment.

The compose files mounted the volume on `/data`, but the image keeps its files in
`/var/lib/falkordb/data`. The volume stayed empty and the knowledge graph, the job queue
and the token revocations lived inside the container: a restart kept them, recreating the
container deleted them. The volume is now mounted where the data is. The new mount starts
empty, so carry the data over **with the old files still in place**:

```bash
export COMPOSE_FILE=compose.prod.yaml
alias stack='docker compose --env-file configs/.env.production'

# 1. Before updating the checkout: stop the writers, save, copy out
stack stop api worker
stack exec falkordb redis-cli DBSIZE          # write the numbers down
stack exec falkordb redis-cli GRAPH.LIST
stack exec falkordb redis-cli SAVE
stack cp falkordb:/var/lib/falkordb/data ./falkordb-backup
ls -l ./falkordb-backup/dump.rdb              # must exist, and not be empty

# 2. Update the checkout, set APP_BASE_URL (next section), then fill the new
#    volume before Redis starts
stack stop falkordb
stack create falkordb
stack cp ./falkordb-backup/. falkordb:/var/lib/falkordb/data/
stack up -d falkordb
stack exec falkordb redis-cli DBSIZE          # the same numbers
stack exec falkordb redis-cli GRAPH.LIST

# 3. Start the rest
stack up -d
```

With `compose.yaml` and `docker-compose.core.yml` the service is called `redis`, and the
steps are the same. In `compose.prod.yaml` the volume has a new name, `falkordb_state`.
**Check your backups**: a job that archived the old volume, or copied `/data/dump.rdb`,
saved nothing.

---

## The production stack needs a public URL, and the gateway starts

Only for `compose.prod.yaml` and the Helm chart.

1. **`APP_BASE_URL` is required by `compose.prod.yaml`.** With `AUTH_REQUIRED=true` the API
   already refused to start in production without a JWT issuer and audience; the stack now
   says so before it starts anything. Set it to the public URL (`https://host`, no trailing
   slash). Values you already have in `JWT_ISSUER` and `JWT_AUDIENCE` still win.
2. **The Helm chart sets `APP_BASE_URL` from the first ingress host**, only for
   `APP_ENV=production` with `AUTH_REQUIRED=true`. A release that starts today because
   `BASELITH_ALLOW_UNBOUND_JWT` is in its Secret or `extraEnv` now gets bound tokens, and
   its users sign in again once. Put that flag under `config` to keep the old behaviour.
3. **The nginx gateway gets the `CHOWN` capability**, without which it exits at startup, and
   resolves the API again after its container is recreated instead of answering 502.
4. **Do not set `REDIS_APPENDONLY=yes` on a volume that holds data** before reading
   [how to switch it on](redis-tiering.md#turning-on-the-append-only-file): restarted that
   way, Redis comes up empty.

---

## Scheduled workflows run on one replica

Only with `WORKFLOWS_SCHEDULER_ENABLED=true` and `CACHE_BACKEND=redis`. Each process with
the scheduler on ran every schedule, so it had to be on in one only. The processes now
agree through Redis and one of them runs each fire.

- You may turn the scheduler on in every replica. Do it after the roll-out: a process on
  the older release does not ask and still runs everything.
- While Redis cannot be reached, **no scheduled run starts**, also with a single replica.
  The workflow stays due and runs once when Redis is back.
- With `CACHE_BACKEND=local` nothing changes: keep it on in one process.

See [Scheduling](../core-modules/workflow-catalog.md#scheduling).

---

## Feedback on a long question is stored

Migration `021_drop_feedback_query_idx` drops two indexes on `chat_feedback` that refused
a question over about 2,700 bytes: the feedback passed validation and then failed. No
query of ours used them. Dropping them needs an exclusive lock for a moment and does not
depend on the size of the table. If a query **of yours** looks feedback up by its exact
text, give it an index on `md5(query)`. A downgrade does not put the two back.

---

## An MCP server that only reads must say so; a release needs its version in the tree

Changes a running deployment can notice. The first four ask something of some
operators; check them before the roll-out. Items 5 and 6 concern only a deployment
that ran a build of this release before it was tagged.

1. **A declared MCP server that states no `autonomy_category` is now `destructive`.**
   Before, an `MCP_SERVERS` entry without the key was `read_only`, so its tools ran
   unasked. Now they are gated like destructive tools: under a supervised or
   semi-autonomous policy every one needs approval. **Add `"autonomy_category": "read_only"` to each server whose
   tools only read.** A value that is not one of the five categories now fails when the
   configuration is loaded; before, it loaded and every call of that server's tools
   failed. See [MCP › `MCP_SERVERS`](../core-modules/mcp.md#declarative-external-server-registry-mcp_servers).
2. **An ambiguous MCP server name offers no tools to a `react` run.** The tools of the
   mounted servers are named `<server>__<tool>`. A server whose name, with `-` read as
   `_`, contains `__` or ends in `_` (`a__b`, `db-`) is refused, and a server whose name
   maps to the same prefix as an earlier one (`my-db` after `my_db`) is skipped; both
   log `mcp_mounted_server_skipped`. Before, such a pair could answer for each other's
   tools. **Rename the server in `MCP_SERVERS`.** See
   [MCP › Wire names](../core-modules/mcp.md#wire-names).
3. **An MCP tool name that a server lists more than once is withheld, every copy.** It
   is not listed, not pinned, not offered for approval, and a call to it is refused;
   `mcp_tool_name_ambiguous` is logged. Before, an unpinned duplicate was served.
   Nothing to do on a server that names each tool once. See
   [MCP › Tool metadata and pinning](../core-modules/mcp.md#tool-metadata-and-pinning).
4. **The built-in MCP knowledge tools reach only exposed collections.**
   `search_knowledge_base` and `index_document` accept `default` or a collection listed
   in `KNOWLEDGE_COLLECTIONS`; any other name returns an error and reads or writes
   nothing. Before, any name was used as given. **List in `KNOWLEDGE_COLLECTIONS` the
   collections your MCP clients name.** `top_k` is capped at 50, and `index_document`
   refuses metadata that carries a key the store owns (`tenant_id`, `document_id`,
   `ingestion_chunks`, …). See
   [MCP › The bundled tools](../core-modules/mcp.md#the-bundled-tools-call-the-real-services).
5. **Pre-release builds only — pgvector with hybrid search: run
   `baselith vectorstore enable-hybrid` once more per collection.** Keyword search on
   pgvector is new in this release, and its table stores each chunk's tenant, which
   every keyword query filters on. A table created by an earlier build of this release
   has no such column and is not used: the collection is searched by vector until the
   command has run. It adds the column, fills it from the stored payload, and indexes
   the chunks written meanwhile; nothing is embedded again. A chunk rewritten between
   the two runs keeps its earlier keywords until it is written again. Qdrant is not
   affected. See [Services › Hybrid Search](../core-modules/services.md#hybrid-search).
6. **Pre-release builds only — user memories saved with a link stay.** A candidate
   fact that contains a link is no longer kept (see
   [user memories](../core-modules/user-memories.md#what-is-kept)), but facts stored by
   an earlier build are not checked again; a user deletes them with `DELETE /memories`.
7. **A user may hold 8 run feeds open per replica.** One more
   `GET /agent/runs/{run_id}/events` answers `429` `too_many_feeds` with
   `Retry-After: 5`. A client that opens a feed per run should close the ones it no
   longer shows, and retry on `429`. The admin `GET /runs/{run_id}/events` is
   unchanged. See [REST › Stop or follow your own run](../api/rest.md#stop-or-follow-your-own-run).
8. **An A2UI `action` no longer accepts a URL.** `Button.action` and `Form.action` are
   event names: 1 to 128 characters of `A-Z a-z 0-9 _ . : - /`, no scheme, no leading
   `//`. Before, any string of up to 128 characters passed. A blueprint that carries
   `https://…` or `orders:refund` there now fails validation; use `orders.refund` or
   `orders/refund`. `id` is capped at 128 characters, `metadata` and `payload` at 16 KiB
   of JSON and 8 levels. See [A2A › A2UI](../core-modules/a2a.md#whitelisted-components).
9. **A nested agent answers to the request's tool contract.** A typed `Agent` built
   inside an orchestrated request, or run as an agent tool of another agent, inherits
   the `allowed_tools` / `must_not` of that request or of that agent, whatever
   autonomy policy it carries. Before, it had no contract and could call a tool
   the request itself would have been refused. A handler whose agent needs other tools
   lists them in the request's contract, or gives the agent a contract of its own. See
   [Agent › Inside an orchestrated request](../core-modules/agent.md#inside-an-orchestrated-request).
10. **A span that fails on a database error carries its class and SQLSTATE only**
    (`UniqueViolation (SQLSTATE 23505)`), with no exception event. Before, the driver's
    message, which quotes row values, and the stack trace were exported. An alert or a
    trace search on the message text of such spans needs the SQLSTATE instead; logs are
    unchanged. See
    [Observability › Database errors on a span](../core-modules/observability-module.md#database-errors-on-a-span).
11. **Releases, for whoever cuts them.** A release is refused unless the version it
    computes is already the one in `baselith/core/_version.py`: set it in a pull request
    first ([Publishing](publishing.md#1-versioning-is-automatic)). The release image is
    built without a layer cache, so each release is a cold build
    ([Deployment › Release pipeline](deployment.md#release-pipeline)).

---

## A tool-list reviewer sees the MCP tools whose contract changed

Only for a deployment that registers an MCP [tool-list
reviewer](../core-modules/mcp.md#tool-list-review). A tool that changed after it was
pinned was dropped before the reviewers ran, so the reviewer could not show the change
to anyone, and approving the new contract there did not bring the tool back until a
restart.

- The reviewers now receive the changed tool. It is **still withheld**, whatever they
  allow, and still refused by name.
- To bring it back, a reviewer that records a person's approval names the tool in the new
  `ToolListReview.approved`. A reviewer that does not set it changes nothing, and
  `client.approve_tool(name)` works as before.
- A name listed twice is now withheld whole when a reviewer is registered, also when one
  copy matches the pin. That copy was listed before, and its calls were refused.

---

## The assistant can remember what users say about themselves

Off by default, and off for every tenant until an administrator turns it on. Migration
`020_user_memories` creates two empty tables; it locks nothing. Before you turn it on:

1. **Tell the users of the tenant.** Personal data is kept for `USER_MEMORY_RETENTION_DAYS`
   (180) after it was last said. See [User Memories](../core-modules/user-memories.md).
2. **Expect one more model call per message**, after the answer. `USER_MEMORY_MODEL` picks
   a cheaper model for it.
3. **Finish the roll-out first**, and run the migration before it.
4. **With an identity provider, check how it marks machine tokens**, so that a client's
   messages are not taken for [a person's](../core-modules/user-memories.md#what-the-user-can-do).

Turning it on also starts the daily retention scheduler, if nothing else had.

---

## Documents can be searched in small pieces and answered from whole passages

Off by default. `VECTORSTORE_HIERARCHICAL_CHUNKS=true`, or `chunking: "hierarchical"`
for one document of the [knowledge API](../core-modules/knowledge-api.md). No migration
is involved. Before you turn it on:

1. **Finish the roll-out first.** A replica on the older release finds these chunks but
   serves the small piece alone.
2. **Lower `CHAT_FINAL_TOP_K`** (5 by default) to 2 or 3. A result is a passage of up to
   2,000 characters instead of a chunk of up to 800, so five of them send about 2.5
   times the text to the model.
3. **Documents already indexed stay as they are** until indexed again: run a full
   indexing, not an incremental one. Expect about twice the vectors.

Measurements: [Hierarchical
chunking](../core-modules/services.md#hierarchical-chunking-small-to-big-retrieval).

Three things change with the setting off too:

- **A source document that got shorter no longer keeps its old ending.** The indexing
  service overwrote the first chunks and left the others searchable. The leftovers of
  earlier runs go away when the document is indexed again after being removed from the
  sources, or with a rebuild of the collection.
- **Heading paths of `chunking=auto` are right when a document skips levels.** Two `##`
  sections with no `#` above them were recorded one inside the other.
- **Metadata may not use `parent_chunk_id`, `parent_chunk_first` or
  `parent_chunk_text`**: the knowledge API refuses them, other callers have them dropped.

---

## Agents can search for their tools instead of being shown them all

Off by default: a run is shown every tool, as before. To turn it on for orchestrated
`react` runs, set `ORCHESTRATOR_TOOL_SEARCH_ABOVE` (10 to 20 is reasonable with several
MCP servers mounted); an agent built in code uses `searchable(...)`. Before you do:

1. **Set `ORCHESTRATOR_TOOL_SEARCH_SEMANTIC=true` when people write in another language
   than the tool descriptions.** The keyword ranking finds little for them. The first
   such run in each process loads the vector store's embedding model.
2. **Add `search_tools` to the `allowed_tools` of your contracts.** Without it a run
   under such a contract keeps showing every tool, and says so in the log.
3. **A search spends one iteration and one tool call** of the run's budget.
4. **Finish the roll-out first.** A replica on the older release that resumes a run which
   has loaded tools does not find its recorded turns and asks the model again.

Details and measurements: [Tools found by
searching](../core-modules/agent.md#tools-found-by-searching).

---

## Document search can match words as well as meaning

Off by default (`VECTORSTORE_HYBRID_SEARCH=false`): a deployment that does not set it
searches as before. To turn it on:

1. **Roll this release out to every replica first**, then set the variable. A replica
   on the older release writes chunks without their keywords.
2. **Run `baselith vectorstore enable-hybrid` once per existing collection.** Nothing
   is embedded again. Until then the collection is searched by vector, with a warning
   in the log. Qdrant needs server 1.18 for this step (the shipped compose files run
   1.19), Postgres needs pgvector 0.7.
3. **Results are no longer sorted by `score`**, which stays the cosine similarity. A
   client of `POST /knowledge/search` that sorts or cuts by score itself undoes the
   merge; keep the order received.
4. **With pgvector a search uses two pool connections** and each collection gains a
   table, `lexical_v1_<collection>`, of about 1.6 kB per chunk of 110 words. Dropping a
   `vs_<collection>` table by hand now needs that one dropped first.

One more read reaches the vector store even with the setting off: before a write, and
at most every 30 seconds per collection, the process checks whether the collection has
a keyword index, so that the index stays current whichever replica writes.

---

## Users can send a message to a run while it works

1. **A new route for end users**, `POST /agent/runs/{run_id}/messages`
   (`chat:write`), mounted with the `/runs` routes when
   `ORCHESTRATOR_CHECKPOINT_ENABLED` is on (the default). It serves only the identity
   that started the run. Unlike the cancel it is metered: the message leads to work.
2. **An agent may take more turns than before**, within the same limits: an answer
   given while a message waits is held back for one more turn when the loop has an
   iteration left. A run nobody writes to behaves as it did.
3. **A new run event, `user_message`**, carries `message_id` and nothing else. A
   client that rejects unknown event types must learn it; the SDKs keep an unknown
   type as a plain event.
4. **The text is personal data at rest.** It is stored in the run's checkpoint, next
   to the query, and leaves with it (retention, erasure). It is not logged and not in
   the audit trail, which gains `run.message`.
5. **With `BASELITH_RUN_EVENTS_BRIDGE=redis` the text crosses Redis** once, on the
   pub/sub channel `control:run:<run_id>`, to reach the replica that executes the run;
   it is not kept there. Whatever can publish to that Redis could already cancel a
   run and can now speak to it as its user. Without the bridge a run on another
   replica answers `409`. During a rolling upgrade a replica on the older release
   ignores the message, and the sender gets the same `409`.

---

## A run's event feed catches up after a disconnect

Only a deployment with `BASELITH_RUN_EVENTS_BRIDGE=redis` is affected.

1. **Run progress is kept in Redis for 24 hours.** Each run gets one stream,
   `run:events:<run_id>`, of at most about 1000 small entries (tool names, step
   numbers and ids; never arguments, results, answers or error texts).
   `BASELITH_RUN_EVENTS_LOG_TTL_SECONDS` changes how long, and `0` restores the
   previous behaviour, with nothing stored.
2. **`GET /runs/{run_id}/events` and `GET /agent/runs/{run_id}/events` open with
   the progress frames that follow `Last-Event-ID`**, or with all those kept when
   it is absent. A client that attached late used to receive only what came next,
   and a finished run used to answer with a single frame. A consumer that counts
   frames, or assumes the first one is the outcome, must read until the terminal
   event.
3. **The outcome of a finished or paused run keeps the id of its live event** when
   the log still knows it, instead of `synthetic:<run_id>:<status>`.
   `replayed_from_checkpoint: true` marks it in both cases.
4. **Events reach Redis in the order they were published.** Two events of a run
   published back to back could arrive swapped.

---

## Users can stop and follow the runs they started

1. **Two routes for end users**, mounted with the `/runs` routes when
   `ORCHESTRATOR_CHECKPOINT_ENABLED` is on (the default):
   `POST /agent/runs/{run_id}/cancel` (`chat:write`) and
   `GET /agent/runs/{run_id}/events` (`chat:read`). They serve only the identity
   that started the run; everyone else gets the `404` of an unknown run. The admin
   `/runs` routes keep their credentials and answers. A deployment that shares one
   API key between people shares its runs between them.
2. **`POST /chat/stream` answers with `X-Baselith-Run-Id`** when checkpointing is
   on, and the header is exposed to browsers. A request without an
   `Idempotency-Key` is now checkpointed under a `chat-…` id chosen before it
   starts, instead of one generated later.
3. **Streamed runs publish `run_started` and their terminal event.** A client of
   `GET /runs/{run_id}/events` that followed a streamed run saw its tool steps and
   then keepalives for good.
4. **A quiet event feed re-reads the checkpoint** once per
   `SSE_HEARTBEAT_SECONDS`, one indexed read per open feed, so it ends when the run
   does even if another replica executed it.
5. **`ChatStream.run_id` and `StreamRun.run_id`** are set for a fresh run too, when
   a checkpoint store keeps it. `None` used to mean "no `Idempotency-Key`".

---

## SQL spans, webhook backlog, `models/` ids, and empty Claude vision answers

1. **A Gemini id with the API's `models/` prefix is priced as the bare id.**
   `models/gemini-3.8-flash` found no row and was charged at the punitive
   unknown-model rate (or refused under
   `BASELITH_UNKNOWN_MODEL_COST_POLICY=reject`). Recorded costs and budget use
   drop for a deployment that configures the prefixed form.
2. **A Claude vision answer that carries no text is an error.** A complete
   response made only of non-text blocks used to come back as `success=True`
   with empty `content`; `analyze()` now reports `success=False` and names the
   `stop_reason`.
3. **SQL statements can be traced.** `TELEMETRY_DB_SPANS_ENABLED=true` adds a span
   per statement to a sampled trace. It is off by default, and while it is on an
   installed `opentelemetry-instrumentation-psycopg` is not activated.
4. **The SDKs type run events.** Python yields subclasses of `RunEvent`, so a
   check on the exact class (`type(event) is RunEvent`) no longer matches; use
   `isinstance`. The frames on the wire are unchanged.
5. **New series `baselith_webhook_outbox_rows{state}`**, published by the outbox
   relay when `WEBHOOK_OUTBOX_ENABLED` is on. Nothing else changes.

---

## Online-evaluation lessons have an owner; credentials stay out of `repr`

1. **A lesson learned from online evaluation is owned by the exchange it came
   from.** The online-evaluation worker rebound the tenant but not the user, and
   `EVALUATION_COMPLETED` named no conversation, so the learning service stored
   its "lesson learned" and "best practice" items with no `memory_scope`. Each
   quotes the user's query or the answer, and every caller of the tenant could
   recall it. They are now stamped `user:<id>` (or `conversation:<id>` for an
   anonymous caller), so they stay out of other owners' recall, and for an
   authenticated caller a subject erasure request reaches them. Items stored
   before the upgrade keep no owner; nothing rewrites them.
2. **Two payloads gain a key.** `FLOW_COMPLETED` carries `user_id` when an
   authenticated caller owns the flow, and `EVALUATION_COMPLETED` carries
   `conversation_id`. A subscriber of either ignores a key it does not read.
3. **Four credential holders no longer print their key.** `VoiceOverrides`,
   the ElevenLabs and OpenAI-compatible voice call targets and
   `TokenExchangeRequest` showed an API key or a subject token in `repr()`, and so
   in a traceback, a log line or Sentry's captured variables. The field is hidden
   from `repr` and nothing else changes: the attribute, the constructor and
   equality are as before. A test now fails on any new credential-named `str`
   field in a dataclass or model under `baselith/core` that is neither a
   `SecretStr` nor hidden.

---

## OpenAI rows are priced, and cost figures for some models change

1. **The current OpenAI models have rows.** The table held four OpenAI rows, so
   `gpt-5.5`, `gpt-5.4`, the `gpt-6.x` families and the rest billed at
   `UNKNOWN_PRICE` (100 USD per million tokens), which under the default policy
   closes a tenant or per-run budget at once. They now price at OpenAI's
   Standard list; see [Models, Pricing](../core-modules/models.md#pricing) for
   the rows.
2. **`gpt-4o` and `gpt-4o-mini` cost more on a cached prompt.** Their cache read
   is half the input rate, and the table derived a tenth, so the cached part of
   a prompt was billed five-fold low. A turn of 200 fresh, 20,000 cached and 500
   output tokens now reports about three times the cost it did on `gpt-4o`, which
   is the real figure; a tenant cap on it is reached earlier. `gpt-4.1` was
   affected the same way, at 2.5-fold on the cached part.
3. **A prompt over 272,000 tokens bills the Long card** on the models that publish
   one (`gpt-5.4` and later, `gpt-6.x`): input about twice the short rate and
   output one and a half times. Short prompts are unchanged.
4. **Four dated OpenAI ids have rows.** `gpt-4o-2024-08-06`,
   `gpt-4o-mini-2024-07-18`, `gpt-4.1-2025-04-14` and `gpt-4.1-mini-2025-04-14`
   price as their alias; they used to bill at `UNKNOWN_PRICE`. Any other dated
   id (`gpt-4o-2024-11-20`, `gpt-5.5-2026-04-23`) still has no row, because
   snapshots of one family have been priced apart, so configure the alias; your
   own code can price a snapshot by passing `table=`. A fine-tuned `ft:` id has
   none either: it bills on its own card.
5. **`gemini-4-argon` carries the Carbon rates**, the rate Google bills its
   requests at since the 2026-12-15 shutdown. The other Google rows were read
   again and did not change. `PRICING_AS_OF` is now `2026-12-22`.
6. **What this does not cover:** Fast, Ultrafast and regional processing on
   OpenAI are dearer than the rows and are not modelled, so a call on them is
   under-estimated. No call was made to either vendor; the rows come from
   their published lists.

---

## The Gemini SDK range reaches google-genai 3.x

1. **`baselith-core[gemini]` accepts `google-genai>=1.16.0,<4.0`.** The upper
   bound was `<2.0`, which kept the extra from installing next to a package that
   needs a newer SDK. The lock does not move: it stays on 1.75.0, so an image
   or CI run built from `uv.lock` is unchanged. A deployment that installs from
   the range resolves the newest release inside it.
2. **The client names its API version.** google-genai 3.0 changed the SDK's
   default from `v1beta` to `v1`. The provider now sends `api_version="v1beta"`
   (`GEMINI_API_VERSION`), the version 1.x and 2.x used, so the API that answers
   does not change with the SDK release. Nothing changes for a deployment that
   stays on 1.x or 2.x. The provider was checked offline against 1.16, 1.30,
   1.75, 2.34 and 3.12; make one live call before moving production onto 2.x or
   3.x. See [Services](../core-modules/services.md).
3. **The `test` dependency group includes `google-genai`.** The test that checks
   the provider against the SDK's real types used to be skipped in CI because
   nothing installed the package; it now runs. A contributor who installs the
   group gets five more packages (`google-genai`, `google-auth`, `pyasn1`,
   `pyasn1-modules`, `tenacity`), all already in the lock.

---

## Follow-up questions can be rewritten by a model

1. **`CHAT_QUERY_CONDENSATION=llm`.** Off by default; `off` and `concat` behave
   as before. With `llm`, a short question asked in the middle of a conversation
   (at most `CHAT_QUERY_CONDENSATION_MAX_WORDS` words, with history) is
   rewritten by one small model call into a standalone search query, and that
   text is what is embedded and re-ranked. The answer prompt still carries the
   question as the user typed it. The value used to be refused at startup, so a
   deployment that set it to see what happens now starts, and makes one extra
   call per follow-up.
2. **Two settings bound the call.** `CHAT_QUERY_CONDENSATION_MODEL` (empty: the
   deployment default, or the `classification` tier with routing on) and
   `CHAT_QUERY_CONDENSATION_TIMEOUT_SECONDS` (default `5`, above `0` and at most
   `60`). The call is capped at 96 output tokens and runs at temperature 0. The
   history it reads is sealed as untrusted data like any replayed turn.
3. **It fails open.** A timeout, a provider or budget error, or a reply that is
   not one printable line of at most 512 characters leaves the question to be
   searched as typed. The counters `rag.condense_llm`, `rag.condense_rejected`
   and `rag.condense_failed` say which happened.
4. **Speculative retrieval skips these turns.** With `CHAT_SPECULATIVE_RETRIEVAL`
   on, a follow-up in `llm` mode is searched when the handler runs rather than
   ahead of the intent classifier, because a prefetch the request then cancels
   would have paid for the rewrite. First turns and long questions are still
   prefetched. Measure the added latency before enabling it. See
   [Orchestration](../core-modules/orchestration.md#retrieval-policy-relevance-floor-and-query-condensation).

---

## The Google vision default is a current, priced model

1. **`VISION_GOOGLE_MODEL` defaults to `gemini-3.8-flash`.** The default was
   `gemini-2.0-flash`, which Google shut down on 2026-06-01 and which has no
   price row, so a deployment that never set the variable either failed on the
   call or billed it at `UNKNOWN_PRICE`. A deployment that sets
   `VISION_GOOGLE_MODEL` is unaffected. One that relied on the default now
   calls `gemini-3.8-flash`; set the variable to keep a different model, and
   check `is_priced(model_id)` first so its calls are costed. The built-in
   Anthropic fallback in `VisionService.DEFAULT_MODELS` follows the configured
   default (`claude-opus-5`) instead of a retired Sonnet. See
   [Services](../core-modules/services.md).
2. **A tenant filter is merged into a copy.** `QdrantProvider.search`,
   `scroll`, `query_points` and `query_points_groups` used to add the
   `tenant_id` condition to the caller's own `Filter` object, so a filter reused
   across scroll pages, calls or retries grew one more condition each time.
   They now merge into a copy and the caller's filter is left as it was; the
   query that reaches Qdrant is the same. See
   [Services](../core-modules/services.md).
3. **`asyncio.iscoroutinefunction` is replaced by `inspect.iscoroutinefunction`**
   in the plugin and lifecycle hooks, the event bus, the retry decorators, the
   shutdown callbacks and the human-interaction callback. The first is
   deprecated from Python 3.14. A synchronous hook, an `async def` hook and a
   `functools.partial` of either are classified as before.

---

## A run can be cancelled and re-attached; a tool body can stop a run; the A2A wire follows spec 0.3.0; webhooks can carry the standard headers

1. **`POST /runs/{run_id}/cancel`.** An operator (admin Basic Auth, like
   `/approvals`) can now stop a run. It answers `200` with `cancelled` or
   `already_finished`, or `202` with `cancel_requested` when the run executes
   in this process or, with `BASELITH_RUN_EVENTS_BRIDGE=redis`, on another
   replica. Without the bridge a run executing elsewhere answers `409`. Other
   errors are `401`, `404`, `422` and `503`. A cancelled run is stored as
   `failed` with `error: cancelled`, so no store or SDK enum changes, and the
   call writes a `run.cancel` audit event. The stop is `asyncio` cancellation
   of the executing task: a tool running on a worker thread finishes and its
   result is discarded, and a remote MCP tool is not told to stop. See
   [Orchestration](../core-modules/orchestration.md#cancelling-a-live-run).
2. **`GET /runs/{run_id}/events` answers `404` for a run that does not
   exist.** It used to hold the connection open and wait. A finished or paused
   run now returns one synthetic frame with its state and closes; a live run is
   tailed as before. A client that attached to a run id before starting it must
   start it first. The Python and TypeScript SDK docstrings say so.
3. **A tool body that raises run control now stops the run.** An
   `ApprovalPendingError`, `BudgetExceededError` or `CheckpointConflictError`
   raised inside a tool, in the typed `Agent` and in `ReActAgent`, used to be
   turned into an error observation that the model could retry around. It now
   pauses or ends the run exactly as it does when the gate raises it: the
   checkpoint keeps `awaiting_approval`, the call is not recorded as a step and
   the idempotency claim is released. A tool that wants the old behaviour
   catches the exception and returns a failed `SkillResult`.
4. **Deferred-tool reveals survive a durable resume.** `reveal_tools` results
   are saved with the call's checkpoint step, so a resumed run offers the same
   tools it had. A run resumed from a checkpoint written before this release
   takes the old path once. The new opt-in `agent_tool()` exposes an agent as a
   tool of another; depth is capped by `ORCHESTRATOR_AGENT_TOOL_MAX_DEPTH`
   (default 3) and a cycle fails fast. See [Agent](../core-modules/agent.md).
5. **The A2A wire follows spec 0.3.0.** Error codes moved: `TaskNotFound` is
   `-32001` (was `-32003`), `TaskNotCancelable` `-32002` (was `-32004`),
   `PushNotificationNotSupportedError` `-32003` (was `-32007`), and the HTTP `401`
   body carries `-32010` (was `-32001`). `TaskStatus.timestamp` is an ISO 8601
   string instead of a number, and `Message` carries `kind`, `taskId` and
   `contextId`. The built-in client reads both the old and the new codes. A
   peer that parses the old codes or the numeric timestamp must be updated, and
   nodes that share a Postgres A2A task store must be upgraded together. The
   1.0 binding is not implemented yet. See [A2A](../core-modules/a2a.md).
6. **Webhooks can send the Standard Webhooks headers.** With
   `WEBHOOK_STANDARD_HEADERS=true` every delivery also carries `webhook-id`,
   `webhook-timestamp` and `webhook-signature`, which any Standard Webhooks
   library verifies. The default is `false`: the wire does not change. New
   endpoints get a `whsec_` secret that both headers accept; existing secrets
   keep working, and `standard_webhooks_secret()` converts one for an official
   library. The three `webhook-*` header names are reserved for the dispatcher
   whether or not the setting is on, so an endpoint whose static headers use
   one is refused at registration. A replayed delivery now keeps its original
   `created_at`. See
   [Webhooks](../core-modules/webhooks.md#standard-webhooks-headers).
7. **Retrieval has two opt-in controls and a CI gate.**
   `CHAT_MIN_RELEVANCE_SCORE` (default `0.0`, off) drops retrieved chunks
   scoring under the floor; when none reaches it the default RAG handler gives
   its fixed "no relevant documents" reply without calling the model.
   `CHAT_QUERY_CONDENSATION` (`off`, `concat` or `llm`, default `off`) searches
   a short follow-up together with the previous user question (`concat`) or with
   a query a model wrote ([below](#follow-up-questions-can-be-rewritten-by-a-model));
   `CHAT_QUERY_CONDENSATION_MAX_WORDS` (default 12) bounds what counts as
   short. Nothing changes until one is set, and a
   floor without condensation hurts follow-ups, so enable them together. The
   `evals` job also runs a retrieval corpus now, so a change that drops recall
   or precision below `evals/retrieval/floors.yaml` fails the build. See
   [Chat](../core-modules/chat.md#retrieval-policy-default-rag-handler).
8. **Erasure and export reach `agent_memory`.** With `PRIVACY_ENABLED` and
   `MEMORY_PERSISTENCE_ENABLED` both on, a data-subject request now covers the
   agent-memory vector collection, which it skipped. `VectorMemoryProvider.clear()`
   also empties the search cache, so a cleared memory no longer answers from it,
   and memory compaction refuses a batch that mixes owners (a summary inherits
   its batch's owner). See [Privacy](../core-modules/privacy.md).
9. **`/v1` operation ids and response titles changed.** The `/v1` routes are
   named `{tag}_{handler}`, 84 ids and 33 response titles in all, so a generated
   client gets stable method names. The deprecated unversioned routes keep their
   ids. A client generated from `openapi.json` renames those methods on its next
   generation. `RateLimit-*` headers are exposed to browsers through CORS, and
   the SDK `ChatResponse` gains `run_id`, `awaiting_approval` and
   `pending_approval`. See [REST API](../api/rest.md).
10. **Gemini usage is accounted.** Every Gemini call now publishes its usage to
    the caller's `usage_sink`; thinking tokens count as output and cached
    tokens are billed as cache reads. Before, thinking tokens were never counted
    and a cache read was billed at the full input rate, so a deployment on a
    thinking model sees its Gemini spend go up and well-cached prompts go down.
    Pricing rows for the current Gemini models were added. A forced
    `ToolChoice` sends mode `ANY` with the allowed function name, and an
    abnormal finish reason is logged as `llm_gemini_abnormal_finish`. See
    [Services](../core-modules/services.md).
11. **`LLM_OPENAI_API=responses` selects the OpenAI Responses API.** The default
    `chat` is unchanged. `responses` sends stateless calls (`store=false`),
    replays the returned reasoning items on the next turn and maps the per-call
    `effort` to `reasoning.effort`. A custom `LLM_API_BASE` must serve
    `/v1/responses`, and agent turns are not streamed in this mode. Make one live
    call before enabling it in production. See
    [Services](../core-modules/services.md).

---

## Declared MCP servers are mounted at startup; a stream can carry its sources; effort reaches every LLM path

1. **`MCP_SERVERS` now does something.** The variable was bound and documented,
   but nothing mounted it. When it is non-empty the lifespan now connects every
   declared server (stdio commands still pass the `MCP_ALLOWED_COMMANDS`
   allowlist) and keeps the pool on the app. A deployment that already had it
   set will start spawning those processes and connections at boot. The mount
   waits up to ten seconds so quick servers are ready for the first request; a
   slower one finishes in the background, and a server that is refused or fails
   to connect is logged and skipped. Empty (the default) changes nothing. A
   `strategy="react"` request that supplies no `react_tools` now falls back to
   the mounted servers' tools, named `<server>__<tool>` on the wire, under the
   autonomy category each server declares (an undeclared server's tools are
   `destructive`, so they wait for human approval). Remote servers that need an
   OAuth token cannot be mounted this way. See
   [MCP Integration](../core-modules/mcp.md).
2. **`/chat/stream` can send its sources.** A client that sends
   `X-Baselith-Stream-Events: sources` receives one `event: sources` frame
   (`{"sources": [...]}`) after the last chunk and before `event: done`, when
   documents were cited. Without the header the stream is byte-for-byte what it
   was, because the shipped clients read any frame they do not know as answer
   text. Browsers need the header in `Access-Control-Allow-Headers`, which the
   default CORS configuration now lists. See [Chat](../core-modules/chat.md).
3. **`effort` reaches the structured, message, stream and typed paths.** Only
   `generate_response` took it. Every `LLMService` text method now accepts
   `effort=` and passes it to a provider that supports it; the others ignore it
   as before. With `LLM_THINKING_ENABLED=true`, calls that carry a
   `task_category` now derive their effort on those paths too, not only on
   `generate_response`. A forced `tool_choice` (`any`/`tool`) drops `thinking`
   from the request, because the newest model families reject the combination.
4. **Anthropic beta flags and extra headers are settings.**
   `LLM_ANTHROPIC_BETAS` (comma-separated or a JSON array) and
   `LLM_ANTHROPIC_EXTRA_HEADERS` (a JSON object, held as a secret) default to
   empty, which keeps the stable endpoint and sends neither. Setting betas
   routes requests through the SDK's beta endpoint. See
   [Services](../core-modules/services.md).
5. **Evolution lessons follow the user.** A lesson recorded while a user or
   conversation is bound is now stored under that owner, so one user's lessons
   (including the first 200 characters of a graded answer) no longer reach the
   next user of the same tenant. With no owner bound the behaviour is as before.
   The online-evaluation worker binds only the tenant, so lessons from that
   path are still shared across the tenant.
6. **Pool, breaker and bridge gauges.** A scrape now reports
   `baselith_db_pool_{size,in_use,waiting,max_size}`,
   `baselith_circuit_breaker_state` (0 closed, 1 half-open, 2 open) and
   `baselith_event_bridge_{queued,oldest_queued_age_seconds,healthy}`, computed
   at scrape time from what the process already holds. They are not served when
   `PROMETHEUS_MULTIPROC_DIR` is set. See
   [Observability › Prometheus Metrics](../core-modules/observability-module.md#prometheus-metrics).
7. **Smaller changes.** `Bulkhead(max_concurrent=0)` (or less) raises
   `ValueError`; it used to build a semaphore nothing could acquire and hang
   every call. `VisionService` holds its API keys as `SecretStr` and accepts a
   plain string or a `SecretStr`. `MCPConnectionPool.close_all` keeps closing
   the remaining servers when one disconnect fails.

---

## The LLM alerts can fire; fourteen never-emitted metrics are deprecated; boolean flags read one way

1. **`BaselithcoreLlmErrorRatio` and `BaselithcoreLlmServedByFallback` now
   evaluate.** Both divided by `mas_llm_requests_total`, which nothing ever
   incremented, so neither could fire. They now read
   `gen_ai_client_operation_duration_seconds_count` (successful LLM calls,
   embeddings excluded) and `mas_llm_errors_total`, which the tracer now
   increments when an exception leaves an LLM call's `chat` span. Expect these
   alerts to start firing on deployments where the condition already held.
   Budget and quota refusals are left out of the error ratio. See
   [Observability › Prometheus Metrics](../core-modules/observability-module.md#prometheus-metrics).
2. **Fourteen `mas_*` metrics are deprecated (removal in 2.0) and no longer
   appear on a scrape**: the rerank, retrieval-latency, `mas_llm_requests`/
   `tokens`/`latency`, plugin load/call, agent step/tool-call and auth metrics.
   None was ever emitted; the label-less ones exported a constant `0`. Reading
   the Python constant still works, with a `DeprecationWarning`. A dashboard
   panel on one of them was already empty; point LLM panels at the
   `gen_ai_client_*` metrics.
3. **Boolean environment flags accept the same spellings everywhere.** `1`/
   `true`/`yes`/`on` and `0`/`false`/`no`/`off`, case-insensitive and trimmed;
   empty means the default; an unrecognised value means the default and logs a
   warning. What changes for an existing setting:
    - `API_V1_ENABLED=on` (and any unrecognised value, or an empty one) used to
      unmount `/v1`; it now keeps it mounted. Only `0`/`false`/`no`/`off`
      unmount it.
    - `BASELITH_IDEMPOTENCY_ENABLED` set to an empty or unrecognised value used
      to disable the idempotency middleware; it now keeps the default (on).
    - `on` now enables `BASELITH_OTEL_ASGI_SUB_SPANS` and
      `BASELITH_COMPLIANCE_PROFILE_STRICT`, which accepted only `1`/`true`/`yes`.
    - Surrounding whitespace is now ignored by `BASELITH_IDEMPOTENCY_ENABLED`,
      `BASELITH_IDEMPOTENCY_ALLOW_ANONYMOUS`, `BASELITH_LOCKOUT_FAIL_OPEN`,
      `BASELITH_ALLOW_RLS_BYPASS`, `BASELITH_ALLOW_UNVALIDATED_HOST`,
      `BASELITH_ALLOW_UNBOUND_JWT` and `BASELITH_COMPLIANCE_PROFILE_STRICT`.
    - `BASELITH_MEMORY_TTL_ENFORCE` set to an empty value used to switch TTL
      enforcement off; it now keeps the default (on). `BASELITH_MEMORY_RERANK`,
      `BASELITH_MEMORY_DECAY_PRUNE`, `BASELITH_MEMORY_HYBRID_RECALL` and
      `BASELITH_LLM_PROMPT_CACHE` now ignore surrounding whitespace, and an
      unrecognised value keeps their default instead of turning them off.

    See [Configuration › Boolean environment flags](../core-modules/config.md#boolean-environment-flags).

---

## A paused run is reported as paused; recovery ends what it cannot resume; workflow runs have a budget

1. **`ChatResponse` gains three fields.** `awaiting_approval` (default `false`),
   `run_id` and `pending_approval` (`tool_name`, `category`). A run that paused
   for human approval still answers `POST /chat` with `200`, but a client can now
   tell it from an answer instead of parsing the notice. The pause notice is no
   longer recorded as an assistant turn in the conversation history.
2. **A queued run that pauses is not `completed`.** `POST /agent/async` jobs whose
   run stops at an approval gate record the task status `awaiting_approval`
   (result carries `run_id` and `pending_approval`) and emit the new webhook
   event `agent.awaiting_approval`. They used to record `completed` with the
   notice as the answer and emit `agent.completed`. A poller that waits only for
   `completed` / `failed` / `cancelled` must also stop on `awaiting_approval`;
   an endpoint subscribed to `*` receives the new event.
3. **The recovery sweep no longer re-enters a workflow run as a chat query.** A
   checkpoint with intent `workflow:<id>` is resumed through the workflow
   runtime, or failed with a reason when it cannot be (workflow removed from the
   catalog, `WORKFLOWS_ENABLED` off). A resumed run that comes back as an error
   with its checkpoint still `running` (no handler for its intent, input guard
   refusal) is failed with `resume_unfinished: …` instead of being retried by
   every sweep.
4. **A streamed run that pauses is not marked failed.** `POST /chat/stream`
   used to treat the approval pause as an error: the checkpoint went to `failed`,
   so the run never appeared in `GET /approvals` for a reviewer to decide. The
   stream now ends on the pause notice,
   the checkpoint stays `awaiting_approval` with its budget counters saved, and
   `POST /approvals/{run_id}/resume` continues it.
5. **Resuming an approved run reports its outcome to the originator.** When a
   queued run that paused is resumed through `POST /approvals/{run_id}/resume`,
   the originator's completion notifier now runs, as it does after the
   crash-recovery sweep. The task leaves `awaiting_approval` and the matching
   `agent.completed` / `agent.failed` webhook is sent (or
   `agent.awaiting_approval` again if the run paused once more).
6. **Catalog workflow runs are charged against a loop budget.** Runs started
   through the workflows API, a trigger, the scheduler or an MCP tool now enforce
   the orchestrator's default dollar, token and wall-clock caps on their LLM
   calls; a run over a cap fails with `Loop budget exceeded`. A run inside a chat
   request keeps charging that request.

---

## `orjson` is gone: JSON runs on the standard library, four memory-safety advisories closed

**What changes.** `baselith-core` no longer depends on `orjson`. Every JSON encode and decode
in the framework goes through `baselith.core.utils.jsoncodec` (`dumps`, `loads`,
`JSONDecodeError`), which sits on the stdlib C encoder and scanner.

**Why.** `orjson` 3.13.0, the newest release, carries four advisories with no fixed version
anywhere in its history: a heap overflow in `dumps` (a list of strings followed by numbers), an
out-of-bounds write in `dumps` when nested arrays close, a use-after-free in `loads` on a released
`memoryview`, and a key cache in `loads` that lets a colliding key overwrite another field. A
dependency audit failed on them, and no version could be pinned to avoid them.

1. **A dependency you can drop.** `orjson` leaves `pyproject.toml`, `requirements.txt` and
   `uv.lock`. Code of your own that imports `orjson` is not affected, but must now depend on it
   itself.
2. **Output is the same JSON, with one visible difference.** `dumps` still returns compact UTF-8
   `bytes`, writes `datetime`/`date`/`time` as RFC 3339, `UUID` as text, `Enum` as its value and a
   dataclass as an object, and a non-finite float as `null`. A float with a small or large
   exponent is spelled the stdlib way (`1e-07`, not `1e-7`). Every entry already stored (Redis
   cache values, idempotency replays, checkpoints, pgvector payloads) still parses.
3. **Two keys change once.** The `RedisTTLCache` key digest and the Backstage exporter's `ETag`
   are computed over the encoded bytes, so they change at the first request after the upgrade:
   the cache starts cold for one TTL, and pollers re-sync once.
4. **`loads` refuses what `orjson` refused.** `NaN`/`Infinity`, invalid UTF-8 and a document
   nested past the recursion limit raise `JSONDecodeError` (a `ValueError`), as does an integer
   past the interpreter's digit limit. A `memoryview` or `bytearray` is copied before it is read.
5. **It is slower, by microseconds.** A typical response payload encodes in about 2.5 µs (it was
   0.4 µs); a 1024-float embedding vector in about 160 µs (it was 8.5 µs) and decodes in about
   100 µs (it was 13 µs). The vector paths (pgvector upserts, the Redis embedding cache) are
   where it shows; the checkpoint store still moves a dump over 256 KB off the event loop.

---

## Webhook delivery: one deadline per attempt, the response body is not read, transport errors store their class

**What changes.** See [Webhooks › Delivery, retries & dead-lettering](../core-modules/webhooks.md#delivery-retries-dead-lettering).

1. **`WEBHOOK_TIMEOUT_SECONDS` is the whole attempt.** It used to be handed to the
   HTTP client as a per-read timeout, so an endpoint that answered one byte at a
   time never ran out. It now bounds connect, TLS, the request and the response
   headers together (default 10 s), and an attempt that runs past it is recorded
   with `last_error = "timeout"`. A receiver that legitimately needs longer than
   that to send its status line must be given a larger value.
2. **The response body is never read, and no cookie is kept.** Only the status line
   is used; the connection is closed with whatever the receiver was still sending,
   so a receiver can no longer make the relay buffer a large or endless body. The
   relay's client used to store every `Set-Cookie` and send it to the next receiver
   at the same address; it now keeps none.
3. **`last_error` of a transport failure is the exception class** (`ConnectError`,
   `ReadError`), no longer `ConnectError: <message>`. The message named the
   address that was tried and why it failed; it is in the operator log
   (`webhook_delivery_attempt_failed`). A consumer that matched on the text after
   the colon must match the class, or read the log.

**Restore the old behaviour.** For 1, raise `WEBHOOK_TIMEOUT_SECONDS` (it is also the
bound that sizes `WEBHOOK_OUTBOX_LEASE_SECONDS`). Items 2 and 3 have no switch: reading
a receiver's body was never used, a cookie between tenants was never intended, and
the message is a leak of the network layout.

---

## Logs and traces: every line correlated, the file sink writes JSON, responses name their trace

**What changes.** Log lines, error bodies and responses now carry the ids that join
them to a trace. See
[Observability › Log ↔ trace correlation](../core-modules/observability-module.md).

1. **Library lines carry the trace and the request id.** uvicorn's access line,
   `httpx` and any third-party logger used to be written with no `trace_id`,
   `span_id` or `request_id`, because the console pipeline rendered them on the
   listener thread. They now carry the context they were logged in. Every line made
   inside a span also gains `trace_flags` (`01` sampled, `00` not).
2. **`app.log` is JSON lines.** The file sink `ensure_logging_configured()` installs
   under `BASELITH_LOG_DIR` writes one JSON object per line (it wrote the event dict's
   Python `repr`), and no longer writes on the event loop. A shipper that parsed the
   old format needs a JSON parser instead. On that path every structlog line used to
   be lost with `--- Logging error ---`; it is written now.
3. **OTLP log records have a body and attributes.** With `TELEMETRY_LOGS_ENABLED=true`
   the body is the event text and each bound field is its own attribute (cut at 4096
   characters), instead of one body holding the whole event dict. A collector query
   that matched inside the body string must match the attribute.
4. **Responses and errors name their trace.** A traced request is answered with a
   `traceresponse` header (`00-<trace-id>-<span-id>-<flags>`, exposed to CORS
   clients), its server span carries the `baselith.request_id` attribute, and an
   RFC 9457 error body gains a `trace_id` member. Untraced requests are unchanged.

---

## Storage and data access: migrations that do not lock, bounded deletes, opt-in retention, grouped audit commits

**What changes.** Operator-visible changes of the data layer's performance pass.

1. **Three migrations, one head change.** `017_checkpoint_history_tenant` no longer
   holds an `ACCESS EXCLUSIVE` lock on `agent_checkpoint_history` through its backfill
   and index build: the column is added, the lock released, the backfill runs in
   2,000-row ranges, and the index is built `CONCURRENTLY` (writers carry on; measured,
   the lock was held 1.5 s of a 2 s migration on 400,000 rows, now for an instant).
   `018_live_run_partial_indexes` adds two small partial indexes
   (`ix_agent_checkpoints_live`, `ix_a2a_tasks_live`) over the runs and tasks that are
   still live, and `019_checkpoint_data_lz4` sets `lz4` compression on the checkpoint
   `data` columns where PostgreSQL 14+ built with lz4 allows it (a no-op elsewhere; new
   values only, nothing rewritten). The head was then `019_checkpoint_data_lz4`. To make
   this possible `migrations/env.py` ends the transaction its timeout `SET`s start, so
   Alembic owns the transaction; the migrations run in one transaction otherwise. If a
   `CREATE INDEX CONCURRENTLY` fails (for instance on `BASELITH_MIGRATION_LOCK_TIMEOUT`
   behind a long transaction), the next run drops the invalid index it left and rebuilds
   it. A deployment with `DB_MIGRATIONS_ON_STARTUP=false` runs `baselith db migrate`
   before rolling pods, as always. Downgrade: `alembic downgrade 017_checkpoint_history_tenant`
   drops the two indexes and resets the compression.
2. **Retention deletes are bounded batches.** The privacy sweep, the tenant purge,
   webhook-delivery, online-evaluation and tool-ledger purges used to be single
   statements that a large backlog ran past `DB_STATEMENT_TIMEOUT_MS`. They now delete
   `RETENTION_DELETE_BATCH_ROWS` (5,000) rows per statement, one commit each. The
   result is the same; a sweep that is cancelled or fails keeps what it deleted.
3. **Runtime-state retention exists, off.** `RETENTION_CHECKPOINT_DAYS`,
   `RETENTION_TOOL_LEDGER_DAYS`, `RETENTION_WEBHOOK_DELIVERY_DAYS`,
   `RETENTION_A2A_TASK_DAYS` and `RETENTION_WEBHOOK_OUTBOX_DAYS` default to `0` (keep
   forever, as before), and the app now logs a `runtime_state_grows_without_bound`
   **warning at boot** naming the tables that nothing trims. When set, one daily sweep
   deletes only terminal rows (never a `running` / `awaiting_approval` run, a live A2A
   task, a pending delivery or outbox entry, an in-flight ledger row). **One behaviour
   change for a deployment that already sets `PRIVACY_RETENTION_DAYS`:** the run-state
   DSR provider is now part of that sweep, so finished runs, their history and
   completed ledger rows older than that horizon are deleted along with the
   interactions (a run's query and answer are personal data). Deployments with
   `PRIVACY_RETENTION_DAYS=0` are unaffected.
4. **A saturated pool sheds load instead of queueing for 30 s.** `DB_POOL_MAX_WAITING`
   defaults to `4 x DB_POOL_MAX_SIZE`: the request that would be queued beyond that is
   answered `503` with `Retry-After` at once (it used to wait `DB_POOL_TIMEOUT` and then
   fail the same way). `DB_POOL_MAX_WAITING=0` restores the unbounded queue.
   `DB_POOL_CHECK_SKIP_SECONDS` (default `0`, off) can skip the per-checkout liveness
   probe for a connection returned in the last second or two.
5. **Audit events share commits.** The durable audit sink commits the events that arrive
   together in one transaction (`AUDIT_BATCH_SIZE` 64, `AUDIT_BATCH_LINGER_MS` 0,
   `AUDIT_QUEUE_SIZE` 10,000). `write` still returns only after the event's batch is
   committed, the chain and the checkpoint are unchanged, and a full queue makes callers
   wait (back-pressure) rather than drop evidence. Throughput under concurrent load
   rose from 3.3k to 20.7k events/s (default `fsync`), 229 to 7.5k with a hard barrier.
6. **The embedding cache restarts cold once.** With `CACHE_BACKEND=redis` the embedder
   stores vectors as raw `float32` bytes (a fifth of the size) under
   `<CACHE_REDIS_PREFIX>:embed:v2:<dim>`; the JSON entries under the old prefix are
   never read and expire on their TTL, so the first requests after the upgrade
   re-embed. Cached vectors now come back as `float32` arrays, as freshly computed ones
   always did.
7. **Reads that tolerate lag use the replica.** With `DB_REPLICA_URL` set, the operator
   run listing, feedback analytics, webhook-delivery and online-evaluation listings and
   the subject-access export are served from it (they were all on the primary even with
   a replica configured). Approvals, claims, recovery and erasure never are. Unset, nothing changes.
8. **Crash recovery drains a backlog faster.** A cycle reads the liveness of the
   resumable runs in one statement, resumes four runs at a time, and starts the next
   cycle at once while a backlog remains (up to 20 in a row) instead of waiting the full
   `ORCHESTRATOR_RECOVERY_SWEEP_INTERVAL_SECONDS`.
9. **Opt-in Qdrant options.** `VECTORSTORE_QDRANT_QUANTIZATION=scalar` (new collections
   only) and `VECTORSTORE_QDRANT_HNSW_EF`; both default to off.

---

## Smaller changes of the performance pass: the prompt's retrieval cap and the in-progress gauge

1. **The prompt carries at most `CHAT_FINAL_TOP_K` retrieved chunks, reranker or not.**
   With `CHAT_ENABLE_RERANKING=false` the answer used to be generated from
   `CHAT_INITIAL_SEARCH_K` chunks (20 by default), about four times the context of the
   reranked path. The handler now asks the store for `CHAT_FINAL_TOP_K` (5) and cuts to
   that count, so an unreranked deployment sends a quarter of the retrieved text and
   its answers may cite fewer sources. With reranking on, the vector store widens its
   own candidate pool (`max(k * 3, 20)`); `CHAT_INITIAL_SEARCH_K` sizes nothing and is
   deprecated (no effect). To keep the old context, raise `CHAT_FINAL_TOP_K`.
2. **`http_requests_in_progress` loses its `pid` label under several workers.**
   In multiprocess mode the gauge is now a live sum (`livesum`), so a scrape reports
   one series per `method` for the whole pod and the files of workers that exited are
   dropped when the next worker starts. A dashboard or alert that grouped by `pid`
   sees one series instead of one per worker; `sum(http_requests_in_progress)` still
   gives the same total.

---

## Request path: fewer Redis round trips, with a stated revocation staleness bound

**What changes.** The authenticated request path asks Redis less often. Four of the
changes are visible to an operator.

1. **A revocation made on another worker takes up to `AUTH_REVOCATION_CACHE_SECONDS`
   (new, default `5`, maximum `5`) to reach this one.** The API-key denylist answer
   "not revoked" and a verified OIDC token are now remembered in process for that
   long, like a verified local JWT always was (that window was a fixed 5 s and now
   follows the same variable). A revocation on the same worker evicts at once; a failed
   read is never remembered, so the fail modes are unchanged; nothing is served past a
   token's `exp`. `AUTH_REVOCATION_CACHE_SECONDS=0` restores "ask Redis on every
   request". See [Auth › Revocation staleness bound](../core-modules/auth.md#revocation-staleness-bound).
2. **The audit trail's logger sink writes fields, not a JSON document.** The
   `audit` logger's INFO line used to carry one pre-rendered JSON string as its
   message; it now carries the message `audit_event` and one field per attribute
   (`event_id`, `event_type`, `user_id`, `tenant_id`, `session_id`, `resource`,
   `action`, `details`, `success`, `ip_address`, and `event_timestamp` for the event's
   own instant). A log shipper that parsed the `event` field as JSON must read the
   fields instead. File and database sinks are unchanged. A secret-named field that
   holds `None` or `""` is no longer rewritten to `[REDACTED]`.
3. **The rate limiter uses Redis only when it is declared.** With `CACHE_BACKEND` other
   than `redis`, the limiter counts in the process (it used to dial the cache URL on
   every check, fail, log, and then count in the process). A deployment that ran
   `CACHE_BACKEND=local` beside a reachable Redis and relied on the limiter sharing it
   must set `CACHE_BACKEND=redis`. After a Redis failure the limiter also stops asking
   for 3 s; under `RATE_LIMIT_FAIL_MODE=closed` that is up to 3 s of extra `503` after
   Redis comes back.
4. **Gzip is cheaper and starts later.** Responses are compressed at level 3 (was 6)
   and only from 1000 bytes (was 500).

Not visible on the wire: the app no longer forces `ORJSONResponse` as the default
response class (the framework serialises a modelled route's return value straight to
JSON bytes; OpenAPI is unchanged), `page_params` is an `async` dependency, SSE streams
use one reader task, and replay guards have awaitable twins.

---

## A bad hand-off setting is refused, a skill is judged before the catalog sees it, MCP tools are pinned, prompt versions are immutable

**What changes.** Four places where text someone else wrote could reach every caller
unreviewed, or a security setting could quietly mean nothing.

1. **Crew hand-off.** `ORCHESTRATOR_CREW_HANDOFF` set to a value that names no mode
   (`stict`, `on`, `true`) used to resolve to `raw` with one warning. A `Crew` or an
   `LLMManagerSelector` built without a `handoff=` of its own now raises
   `HandoffConfigError` (a `ValueError`) at construction, and the reader raises it again.
   An unset or blank variable is the default, `raw`, which does not change before 2.0.
   Under `strict`, a hierarchical crew also scans the manager's delegation brief and
   review feedback and replaces a flagged paragraph by a marker; `raw` and `protected`
   are byte-identical to before. The indirect-injection scan now reads HTML tags as it
   reads markdown: an `<img>`, `<iframe>`, `<script src>`, `<link>`, `<embed>`, `<source>`,
   `<audio>`, `<video>` or `<object>` whose URL is absolute (or `//host`) and carries a
   query string, and an `<a>` whose query names `secret=`, `token=`, `conversation=` and the
   like, are reported as `exfil_link`. Anything that scans external content (tool output,
   MCP results, hand-offs, scraped pages) flags them.
2. **Skill evolution** (library-only: nothing in the runtime calls it yet, so this changes
   what you get when you wire it). The proposer **stages** a generated skill outside the
   catalog (a hidden sibling of the managed root) and the gate publishes it only on
   acceptance, by one rename. A rejected, denied or failed candidate is deleted: a first
   version used to stay on disk, hash-valid and listed to every tenant, and was live for the
   whole wait. A first version must score at least `min_first_score` (default `0.5`; `0.0`
   was accepted), a non-finite score is refused, and `evolve()` holds a **new** skill for a
   person unless you pass an `autonomy_policy`. Pattern text reaches the generator inside the
   untrusted envelope; a generation carrying an instruction, an exfiltrating link, an HTML
   comment, a multi-line description or more than 32 KiB is dropped; a revision is bounded
   in bytes (`max_changed_bytes`, 4 096) as well as lines. `InMemoryPatternStore` is now
   tenant-aware like the Postgres store. A root added with `register_skill_root` now ranks
   **after** the plugin roots, so a managed skill can no longer replace a plugin's skill of
   the same name. A managed root on a different filesystem than the staging root (a mounted
   volume) publishes through a digest-verified copy instead of failing on the rename, and a
   candidate waiting for a person is kept for up to seven days instead of being purged after
   six hours.
3. **MCP client.** The first `list_tools()` of a server pins each tool's `spec_hash`; a later
   listing whose hash differs for a pinned tool **withholds** the tool (from `list_tools`
   and from `call_tool`) until an operator calls `client.approve_tool(name)` or
   `pool.approve_tool(server, name)`. `call_tool` also refuses a tool the listing withheld
   (a reviewer's veto, an ambiguous name) and a name no listing named. A tool's
   `inputSchema` is reduced to an allowlist before the model reads it: unknown and `x-*`
   keywords dropped, `pattern`, `format`, `$ref`, `type` and property names validated
   (a name is at most 64 word characters, `-` or `.`; `$filter`, `filter[status]` and
   `Content Type` are dropped, with a warning when the property was `required`, because the
   model provider would reject the whole request), `if`/`then`/`else`,
   `dependentRequired`, `dependentSchemas` and `propertyNames` kept, and depth, nodes,
   properties and total size capped (32 KiB). A schema over the budget is cut to fit, not
   emptied.
4. **Prompt registry.** A version is immutable. `PromptRegistry.register` and
   `PromptSynchronizer.push_version` raise `PromptConflictError` when `name@version` exists
   with a different template (the Postgres backend enforces it across replicas: its upsert no
   longer replaces `template`), and the attempt is audited. Labels pushed with a version are
   now written to the backend. A refresh that replaces the text behind a labelled version is
   audited.

**What you will see.**

- **Startup / construction**: `HandoffConfigError: ORCHESTRATOR_CREW_HANDOFF='stict' is not a
  hand-off mode. Use one of raw, protected, strict ...`.
- **MCP**: `mcp_tool_spec_changed` at WARNING with the server identity and the tool name (once
  per change, never the content); `MCPToolError: Tool 'x' is not available from this server`
  on a call to a withheld tool; `mcp_tool_call_refused`; `mcp_schema_cleaned` (the count of
  dropped keys), `mcp_schema_over_budget` (WARNING: the schema was cut to fit the byte
  budget) and `mcp_schema_required_dropped` (WARNING: a required parameter did not survive
  the allowlist; the server and tool, never the name).
- **Skill evolution**: `Generated skill '...' dropped: <reason>` (the reason, never the text);
  an approval request carrying `args_digest` and `args_preview`; `evolve()` returning a
  rejected decision for a new skill when no approval channel is wired.
- **Prompts**: `409 conflict` from `POST /prompts/{name}/versions` for a same-version re-post
  with other text (the identical re-post is still `201`); `self_modify.reject` and
  `self_modify.apply` records with `action="prompt.content"` carrying checksums;
  `prompt_content_changed`.

**Action:**

- Fix any `ORCHESTRATOR_CREW_HANDOFF` that is not `raw`, `protected` or `strict`, or unset it.
- If you wire skill evolution: provide an approval channel (`human_intervention=`), or pass
  `autonomy_policy=AutonomyPolicy(level=AutonomyLevel.FULLY_AUTONOMOUS)` to opt out of the
  review of new skills; point a validator that must run the candidate at
  `writer.staged_path(name)` or an isolated catalog over `writer.staging_root`.
- For an MCP server whose descriptions legitimately change (a date in a description, a new
  version), approve the change after reading it: `pool.approve_tool("server", "tool")`. To keep
  pins across restarts, persist `client.tool_pins.snapshot()` and `restore()` it before the
  first listing.
- Register a changed prompt under a new version, then move the label with
  `POST /prompts/{name}/labels/{label}`. The admin route should pass the admin identity as
  `actor=`; until it does, the audit record carries the request's user.
- **Restore paths**: `MCPClient(..., pin_tools=False)` turns pinning off for a client;
  `ORCHESTRATOR_CREW_HANDOFF` unset restores the default `raw`;
  `SkillGate(writer, min_first_score=...)` sets the first-version bar; a version written
  straight into the catalog with `ManagedSkillWriter.write()` is still reviewed by the gate;
  there is no switch for the schema allowlist, the prompt immutability or the HTML scan.

---

## Token lifecycle: refresh rotation is atomic and bounded, OIDC keys expire and can be revoked, replay guards are shared

**What changes.** Four places where a credential, or the key that verifies it, stayed
trusted after the reason for trusting it had gone.

1. **Refresh-token rotation.** A refresh token now carries the user's token epoch (`tv`)
   and the time its lineage began (`family_iat`, both reserved claims), and so does every
   token a rotation mints. Rotation consumes the presented `jti` with one atomic
   `SET NX EX` (two concurrent rotations of one token could both succeed before; the loser
   is now a replay and revokes the family), is never answered from the verify cache,
   and is refused once the lineage is `JWT_REFRESH_ABSOLUTE_LIFETIME_DAYS` old (new, default
   `30`, `0` disables). `revoke_user_tokens` therefore ends a stolen refresh token as well,
   and the access tokens a rotation mints no longer escape later bumps. A refresh token
   minted before this change has no `tv`: it keeps working until it expires only while the
   user's epoch has never been bumped. After a bump it is refused when the bump has a recorded
   time later than its issue time; a bump made before this release has no recorded time, so a
   token minted before this release is refused for a user bumped before it (one forced re-login
   for that cohort, never a mass logout).
   `bump_user_epoch` now also records *when* it ran, and reports failure (`False` from
   `revoke_user_tokens`) if it cannot.
2. **OIDC relying party.** The JWKS is refreshed after `OIDC_JWKS_MAX_AGE_SECONDS`
   (new, default `3600`) instead of living for the process, in the background and while
   the old set keeps serving, so a slow provider stalls no request; `OIDC_ISSUER`, `OIDC_JWKS_URL`
   and the discovered `jwks_uri` must be `https` (loopback `http` is the only exemption);
   the discovery document's `issuer` must equal `OIDC_ISSUER`; discovery and JWKS bodies are
   capped at 1 MiB; a federated token can be revoked (`OIDCVerifier.revoke_token`,
   `revoke_user`, and `revoke_user_tokens` through the shared per-user timestamp; a token is
   denied by its `jti`, else its `uti`, else a digest of its signed header and payload, never
   by anything the holder can rewrite); a token
   that carries `at_hash`/`c_hash`, an `id_token` `typ` header or `typ: ID` is refused as an
   ID token; and with `OIDC_TENANT_CLAIM` set, a token lacking it is refused instead of
   landing in the `default` tenant.
3. **HMAC key ring.** `JWT_ACCEPT_LEGACY_SECRET_KEY` (new, default `true`, today's
   behaviour) decides whether kid-less tokens are still verified against `SECRET_KEY` while
   `JWT_KEYS` is configured; every HMAC ring entry must now be at least 32 characters.
4. **Replay guards.** With `CACHE_BACKEND=redis` the TOTP guard and the signed workflow
   trigger remember used codes and signatures in Redis (atomic `SET NX EX`), so they hold
   across workers instead of once per process. The in-memory TOTP guard no longer evicts an
   identity still inside its window to make room, and the trigger's in-memory memory now
   keeps a signature for `2 x tolerance + 1` seconds (it forgot one stamped up to
   `tolerance` ahead after `tolerance + 1`).

**What you will see.**

- **Rotation errors**: `Token has been invalidated` for a refresh token older than a bump,
  `Refresh token has reached its maximum lifetime` (a `TokenExpiredError`) past the cap.
  A lineage that began more than 30 days ago (a refresh token minted before this change counts
  from its own issue time) is asked to sign in again at its next refresh.
- **Startup**: a ring entry under 32 characters raises `ValueError` naming the `kid` (never
  the value). In production, a ring with `JWT_ACCEPT_LEGACY_SECRET_KEY` still `true` logs
  `jwt_ring_accepts_legacy_secret_key`.
- **OIDC**: an `http` issuer or JWKS URL logs `oidc_disabled_insecure_configuration` at
  ERROR and leaves OIDC unconfigured (local auth is unaffected). Tokens refused for the new
  reasons log `oidc_id_token_refused`, `oidc_tenant_claim_missing` (naming the claim) or
  `oidc_token_revoked_locally`; the client always sees the generic `Invalid OIDC token` /
  `OIDC token has been revoked`. A provider outage when the JWKS is due logs
  `oidc_jwks_refresh_failed_serving_stale` and keeps the last set serving, for up to 24 h
  after the last good fetch; beyond that `oidc_jwks_past_ceiling_refusing` is logged and
  federated tokens are refused until the provider answers. A key the provider withdrew is
  honoured from the first request after a refresh lands.
- **OIDC verification now reads the revocation store on every request.** With
  `CACHE_BACKEND=redis` that is Redis (an unreachable Redis refuses the token, like the local
  blacklist); otherwise a process-local store and, in production, the
  `oidc_revocation_store_per_process` warning.
- **Redis keys**: `baselith:replay:totp-*` and `baselith:replay:workflow-trigger:*` (hashed),
  `{cache_prefix}:jwt_user_revoked_at:{user_id}` and `{cache_prefix}:oidc_denied:*`.

**Action:**

- Create the lineage's refresh token with `await handler.issue_refresh_token(...)` instead of
  `create_refresh_token(...)`: the latter still works but leaves the token covered only by the
  weaker legacy rule, and after a bump a token minted without `tv` before the bump is refused.
- Replace any `JWT_KEYS` entry shorter than 32 characters (add a strong key, point
  `JWT_ACTIVE_KID` at it, drop the weak one). Once the tokens minted before the ring have
  expired, set `JWT_ACCEPT_LEGACY_SECRET_KEY=false` to retire `SECRET_KEY`.
- Serve the OIDC issuer and JWKS over `https`; make the IdP emit the `OIDC_TENANT_CLAIM`
  claim for every user, or unset the variable for a single-tenant deployment; present access
  tokens, not ID tokens (there is no switch for the last two, nor for the https rule).
- Set `CACHE_BACKEND=redis` where you run more than one worker or replica, so TOTP codes,
  trigger signatures and federated revocations are single-use fleet-wide.
- **Restore paths**: `JWT_REFRESH_ABSOLUTE_LIFETIME_DAYS=0` removes the lineage cap;
  `OIDC_JWKS_MAX_AGE_SECONDS=31536000` makes the cached JWKS effectively process-long
  again; unsetting `OIDC_TENANT_CLAIM` restores the `default` tenant for every federated
  identity; `JWT_ACCEPT_LEGACY_SECRET_KEY` already defaults to today's behaviour;
  `TOTPProvider(guard=InMemoryTOTPGuard())` keeps the TOTP guard per process.

---

## The data layer: checkpoint history is tenant-isolated, audit truncation is detected, erasure reaches run state

**What changes.** Four gaps in how tenant data is isolated, retained and erased.

1. **`agent_checkpoint_history` gets a tenant.** The table holds a full copy of the run
   state per saved version and had no `tenant_id` column, so no row-level-security
   policy covered it and the tenant purge never found it. Migration
   `017_checkpoint_history_tenant` adds the column, an index on `(tenant_id, run_id)`
   and the same `tenant_isolation` policy as the other tables; the Postgres store
   writes the tenant on every snapshot. It joins `RLS_PROTECTED_TABLES`.
2. **The RLS posture check says more, and a check that could not run is remembered.**
   Besides the existing bypass verdict it now lists tenant tables outside the protected
   list that no policy covers, policy-bearing tables the role owns without `FORCE`,
   and the pgvector `vs_<collection>` tables (tenant only in a JSONB payload, which no
   policy can read). In production with `DB_RLS_ENABLED=true`, a check that could not
   run because the database was unreachable at boot leaves the pod *unverified* until
   the first working checkout re-probes and finds the posture sound.
3. **The audit chain notices truncation.** `verify_chain()` anchored on the first
   surviving record, so deleting the newest records, or the whole table, still verified
   (an empty table returned `ok=True, checked=0`). A keyed checkpoint in a second file,
   `<AUDIT_DB_PATH>.checkpoint`, now records the count, oldest and newest sequence
   number and head hash; every append and every retention purge keeps it current.
   Verification is also single-flight and cached while the trail is unchanged. The
   compliance profiles report `AUDIT_CHAIN_HMAC_KEY` when auditing is on.
4. **Erasure reaches durable run state.** `POST /privacy/erase` removed only
   interactions, feedback and the consent log. A `run_state` provider now also erases a
   subject's checkpoints, their history snapshots and the tool-ledger rows of those
   runs, and `purge_tenant_data()` returns a result that names the stores it did not read.

**What you will see.**

- **Migration 017** runs at boot (or `baselith db migrate` where
  `DB_MIGRATIONS_ON_STARTUP=false`). Existing snapshots take their tenant from the parent
  checkpoint, then from their own document, else `default`; on a very large history
  table raise `BASELITH_MIGRATION_STATEMENT_TIMEOUT` for the backfill. **Run it before
  the new code serves** when the runtime role is a least-privilege one with
  `DB_RLS_ENABLED=true` in production: until the policy exists the startup check refuses
  ("row-level security is not enabled on agent_checkpoint_history"), like for any
  protected table. The Helm chart's pre-upgrade Job already orders it that way.
- **Coverage lines in the log**: `Row-level security does not cover all tenant data: …`
  at `ERROR` in production, `WARNING` elsewhere. Informational: it never refuses a boot.
- **Unverified pods** log `Row-level-security posture is UNVERIFIED (…)` at `ERROR` and
  `GET /health/ready` answers `503` until `Row-level-security posture verified on a live
  connection` is logged. Nothing is recorded with `DB_RLS_ENABLED=false` or outside
  production.
- **A second file next to the audit database**, mode `0600`, created by the first
  append or the first verification. Its directory must be writable by the audit user.
  `GET /compliance/audit/verify` (and `ChainVerification.to_dict()`) gain
  `truncated`, `checkpoint` and `observed`; a trail that lost records, an emptied table
  or an older backup restored over a live trail now answers `ok: false, truncated: true`
  with both sets of numbers. A database that predates the checkpoint keeps verifying and
  has its baseline written on first use; whatever was removed before that is unknowable.
  A crash between the chain's commit and the checkpoint's no longer reads as truncation
  (and no longer leaves the count one short for good): the next append or verification
  re-derives the checkpoint from the chain. A retention purge also writes a small
  authenticated receipt (table `audit_purge`, created in the chain database on open)
  that tells a purge whose checkpoint update was lost from the oldest records being
  deleted by hand, which stays `truncated: true`. One state still reads as a wipe: a
  purge that removed every record and lost its update; delete the `.checkpoint` file
  once you have confirmed it.
- **Profiles**: `BASELITH_COMPLIANCE_PROFILE` evaluates a new `AUDIT_CHAIN_HMAC_KEY`
  requirement whenever `AUDIT_ENABLED=true`. It reports a gap for an unkeyed chain, and
  under `BASELITH_COMPLIANCE_PROFILE_STRICT=true` that gap fails the boot.
- **Erasure reports** list `run_state` under `erased` (or `failed`). The tenant purge's
  return value is still the `{table: rows}` map (now a `dict` subclass,
  `TenantPurgeResult`) with `.unreachable`: `{store: reason}` for each store the
  deployment runs that the purge does not read (SQLite checkpoint file, consent log,
  request register, audit trail, per-process caches). What is and is not covered:
  [Privacy › Erasure coverage](../core-modules/privacy.md#erasure-coverage).

**Action.**

- Apply migration 017 before rolling the new code onto a least-privilege runtime role.
- Where the audit trail is evidence, set `AUDIT_CHAIN_HMAC_KEY` (and
  `AUDIT_CHAIN_REQUIRE_KEY=true`). An unkeyed checkpoint can be recomputed by anyone who
  can write the files. Setting a key on an existing chain invalidates its older rows:
  rotate at a chain boundary, as [Audit trail](../core-modules/audit-trail.md) describes.
- Keep `<AUDIT_DB_PATH>` and `<AUDIT_DB_PATH>.checkpoint` on one volume and back them up
  together. After a **deliberate** restore, delete the `.checkpoint` file: the next append
  or verification writes a fresh baseline from the restored chain.
- A readiness probe that goes `503` after a database outage on a production RLS
  deployment is the unverified state: check the log line above, and fix the role
  (least-privilege, see [Multi-tenancy](multi-tenancy.md#defense-in-depth-row-level-security))
  rather than reaching for `BASELITH_ALLOW_RLS_BYPASS=true`.

**Restoring the previous behaviour.** Migration 017 is reversible
(`alembic downgrade 016_webhook_outbox` drops the policy, index and column), but only
together with the previous release, whose store does not write the column. The audit
checkpoint is removed by deleting the file (the chain itself is untouched). The coverage
advice and the unverified state are inert with `DB_RLS_ENABLED=false`. The `run_state`
provider is additive and has no switch; it exists only while `PRIVACY_ENABLED=true`.

---

## A nested agent follows the request's approval policy; failed-tool text is sealed

**What changes.** Four things in the approval and tool-call path.

1. **A typed `Agent` built inside an orchestrated request is gated by that request's
   policy.** A plugin handler that built `Agent(tools=[...])` inside
   `Orchestrator.process` got no policy at all: the standalone destructive-tool guard stood
   down because the request was "orchestrated", and the agent's gate context carried
   nothing, so a tool declared `destructive` ran with nobody asked, where the same agent
   standalone would have refused it. The request now publishes its autonomy policy,
   approval channel and checkpoint (`activate_request_gate`), and an agent left at the
   default `autonomy_policy` takes them. With no request, or a request that published no
   policy, the guard stays armed.
2. **Workflow `HTTP` writes and `CODE` nodes can be held for approval, opt-in.** A catalog
   run passed no gate context and these nodes never reached the chokepoint. The new
   `WORKFLOWS_AUTONOMY_LEVEL` (empty by default) gives a catalog run an approval policy at
   that level, with its durable checkpoint as the channel.
3. **A redaction a hook asked for is now stored.** The checkpoint step and the trajectory
   kept the arguments the model asked for after a pre-hook had them masked; they now hold
   the masked copy. The step key and the approval digest are unchanged.
4. **What a failed tool says is sealed as data.** `Error executing '<tool>': <message>`
   and `Error: tool <tool> failed: <message>` carried the tool's message unbounded and
   unscanned in the part of the observation the system prompt tells the model to believe.

**What you will see.**

- A nested agent's tool **declared** with a category that needs approval at the request's
  level (everything but `read_only` at the default `SUPERVISED`) is asked about on the
  request's channel; with a checkpoint and no channel the run pauses `awaiting_approval`
  (decide through `/approvals`, then resume); with neither, the model receives an
  `is_error` result saying approval is required. A tool left at the default category (a
  plain callable) keeps running, as it did, and `agent_tool_undeclared_category_not_gated`
  is logged once per tool name: the request's policy gates the categories authors wrote
  down. An agent given its own `autonomy_policy` (an `AutonomyPolicy`, or an explicit
  `None`) keeps governing itself.
- With `WORKFLOWS_AUTONOMY_LEVEL=supervised`, a workflow run holds an `HTTP` node whose
  method is not `GET`/`HEAD`/`OPTIONS` (`external_side_effect`) and a `CODE` node (`mutating`,
  or `external_side_effect` when `SANDBOX_ENABLE_NETWORK` is on) as `awaiting_approval`,
  named `workflow_http` / `workflow_code` in `/approvals`, with the node's own call as the
  preview (masked by field name; the operator's credential appears by name only). `TOOL`
  nodes are gated as before. At `semi_autonomous` the sandboxed `CODE` node passes and the
  `HTTP` write is still held; `fully_autonomous` asks for nothing. With no checkpoint store
  there is no channel, and the node fails with "no human-approval channel". Such a run is
  durable, so its node outputs must be JSON-serialisable. A value that is not one of the
  three levels is read as `supervised`, never as "off".
- Checkpoint steps and trajectory entries of a call a hook redacted show `[IBAN_REDACTED]`
  (or the kind's token) where they used to show the value.
- A failed tool call reads
  `Error executing 'fetch': <untrusted_tool_output tool="fetch">…</untrusted_tool_output>`:
  the prefix and the tool name outside, the tool's words inside, bounded to 300 characters
  (head and tail kept, the cut announced) and scanned like a success. An exception with no
  message reads `Error executing 'fetch': ValueError`. The failure flag is unchanged. When a
  ReAct loop runs out of iterations after a failing tool, the fallback answer shows that
  envelope markup too.

**Action:**

- **Nested agents.** Declare the real category on each tool that does something
  (`ToolDefinition(category="mutating")`, `"external_side_effect"`, `"destructive"`), so the
  request's policy gates it; `"read_only"` for the rest. To restore the old behaviour for a deployment,
  run the orchestrator at a looser level (`Orchestrator(autonomy_policy=AutonomyPolicy(level=AutonomyLevel.FULLY_AUTONOMOUS))`);
  for one agent, construct it with `autonomy_policy=None` or its own `AutonomyPolicy`.
- **Workflows.** Nothing, unless you want the gate: set `WORKFLOWS_AUTONOMY_LEVEL`
  (`supervised` is the one to start with). To go back, unset it. Under the orchestrator's
  flow handler the same variable also puts `HTTP` writes and `CODE` nodes under the request's
  own policy.
- **Stored arguments.** A consumer that read the unmasked value from a checkpoint step or
  trajectory must read it from its own record; there is no switch back, by design.
- **Failure text.** A tool that wants the model to read its failure plainly should return a
  `SkillResult` with a short `message`, or raise with a short one; there is no switch back.

---

## Tool calls get thread pools of their own, a failed branch no longer leaves its siblings running, the scheduler starts runs together

**What changes.** Three behaviours an operator can observe; two settings are new and
both are off.

1. **Blocking tool calls run on dedicated thread pools.** A synchronous tool of the
   typed `Agent` or the ReAct loop, a workflow `TOOL` node's callable and a blocking
   sandbox run each used to take a thread of the interpreter's default executor, the
   one DNS resolution and audit appends also use (eight agents running eight
   one-second tools made an unrelated `to_thread` wait 3.8 s). They now run on a
   tool pool and a sandbox pool, each `ORCHESTRATOR_TOOL_THREADS` wide (new; unset:
   `cpu_count + 4`, at most 32, what the default executor had), with the caller's
   tenant and principal copied across the hop. **A workflow `TOOL` node's synchronous
   callable used to run inline on the event loop**; it now runs on the tool pool, so
   a callable that needs the loop thread (it touches a loop-bound object) must be a
   coroutine function.
2. **A failed `PARALLEL` branch, tool call or `ITERATION` item cancels the others.**
   `asyncio.gather` left the siblings of a failed unit running after the run was
   reported failed (still calling tools, spending budget); the siblings are now
   cancelled and awaited before the failure is reported. A synchronous tool thread
   already running cannot be interrupted, only abandoned.
3. **The workflow scheduler starts due runs together.** `run_due` used to run due
   workflows one after the other and `run_forever` awaited the whole pass. Runs now
   start as tasks (`start_due`), `run_forever` only starts them, a workflow whose
   previous scheduled run is still going is not started again (it stays due, once
   however many fire times passed), and **a full runtime
   (`WORKFLOWS_MAX_CONCURRENT_RUNS`) defers a run to the next pass instead of
   recording it as a failure and emitting `on_failure`.** `WorkflowScheduler._run_one`
   (private) changed signature.

**Opt-in, off by default.** `ORCHESTRATOR_DURABLE_PARALLEL=true` overlaps the branches,
tool calls and iteration items of a *durable* run; it becomes the default in 2.0, and a
run recorded under either setting resumes under the other
([Workflows › concurrent durable fan-out](../core-modules/workflows.md#concurrent-durable-fan-out)).
`TASK_QUEUE_MAX_QUEUE_DEPTH` and `TASK_QUEUE_MAX_TENANT_INFLIGHT` (both `0`, off) refuse
an enqueue with `503` / `429` plus `Retry-After`
([Task Queue › Admission control](../core-modules/task-queue.md#admission-control-task_queue_max_queue_depth-task_queue_max_tenant_inflight)).

**No change of verdict.** The indirect-injection scan skips patterns that cannot match
and remembers its verdicts, a structured MCP payload scans each distinct string once,
a tool's argument validator is built once, and the approval preview is built only when a
person is asked; every one of them gives the answer it gave. The signed workflow trigger
claims its replay slot in a worker thread instead of on the event loop
(`TriggerVerifier.verify_async`).

| Variable | Default | Meaning |
|---|---|---|
| `ORCHESTRATOR_TOOL_THREADS` | unset | Width of each blocking-work pool (tool calls, sandbox runs). |
| `ORCHESTRATOR_DURABLE_PARALLEL` | `false` | Overlap the independent units of a durable run. |
| `TASK_QUEUE_MAX_QUEUE_DEPTH` | `0` | Refuse an enqueue while the queue holds this many waiting jobs. `0` disables. |
| `TASK_QUEUE_MAX_TENANT_INFLIGHT` | `0` | Refuse an enqueue while the tenant has this many jobs queued or running. `0` disables. |

---

## Deployment-wide routes are limited to the platform tenant

**What changes.** An admin token bound to a tenant (`roles: ["admin"]`,
`tenant_id: "acme"`) passed `require_admin` and `require_admin_or_job` on routes that act
on the whole deployment, because the gate checked the role only. Those routes now also
require the credential to belong to the **platform tenant**, which is `default` unless the
new `PLATFORM_TENANT_ID` names another: plugin management and updates
(`/api/plugins/*`, including `reload-all` and the metrics reset), the Backstage export
(`/api/backstage/*`, including `POST /api/backstage/publish`), indexing (`/index/*`,
`/reindex`) and `GET /status`. The compliance registers and the retention sweep already
worked this way; they now follow the same setting.

**What you will see.**

- A single-tenant deployment, every API key and every token without a tenant claim are
  bound to `default`: nothing changes for them.
- A token bound to another tenant gets `403` on those routes: `plugin management spans
  every tenant; it is limited to platform-level credentials`. The message names the
  surface, never a tenant. Each refusal is counted
  (`security_events_total{reason="platform_only"}`) and logged, and on those routes
  audited (`AUTH_FAILED`, action `platform_only`). Tenant admins keep managing their own tenant through the
  tenant-scoped routes; only the deployment-wide ones are closed to them.
- With `PLATFORM_TENANT_ID` set to a dedicated id (for example `platform`), a token without
  a tenant claim falls back to `default` and is an ordinary tenant with no platform power;
  only a credential whose tenant equals the id passes. Configured `API_KEYS_ADMIN` and
  `API_KEYS_JOB` keys are the operator's own credentials and follow the id, so they keep
  reaching these routes; `API_KEYS_USER` and scoped keys stay in `default`. The setting is trimmed, must be non-empty and may not be `system`.
- A multi-tenant deployment (`OIDC_TENANT_CLAIM` set, or `DB_RLS_ENABLED=true`) that keeps
  `PLATFORM_TENANT_ID=default` gets one warning at startup, never a refusal.
- An application that replaces `require_admin` / `require_admin_or_job` through
  `app.dependency_overrides` and binds no principal is trusted to have decided: the tenant
  check is skipped for it.

**Action:**

- A deployment whose tenant admins drove plugin management, the Backstage export, indexing
  or `/status` must call them with a platform credential instead.
- In a multi-tenant deployment set `PLATFORM_TENANT_ID` to a dedicated tenant and issue
  operator tokens that carry it before relying on tenant isolation of those routes.
- To restore the previous behaviour for a route you own, depend on `require_admin` /
  `require_admin_or_job` rather than `platform_admin` / `platform_admin_or_job`; the core
  routes above have no switch back.

## Production refuses a short plaintext admin password; admin failures have a global ceiling

**What changes.** Two changes to HTTP Basic admin credentials (`/admin`, `/metrics`).

- **A short plaintext `ADMIN_PASS` is refused in production.** `ADMIN_PASS` is compared
  with no key-derivation function. In production (or any environment the framework cannot
  classify), `SecurityConfig` now refuses to build when `ADMIN_PASS` is shorter than 16
  characters and `ADMIN_PASS_HASHED` is not set. A plaintext password of 16 or more
  characters still starts, with one `ERROR` log recommending `ADMIN_PASS_HASHED`. With a
  hash set, the hash governs and `ADMIN_PASS` is not checked. Outside production nothing
  changes.
- **A global ceiling on admin Basic failures.** The per-source lockout (5 failures lock an
  address for 15 minutes) gave a guesser with many addresses a fresh budget per address.
  Failed verifications from every source now also feed one shared window; past 50 in 60
  seconds (the per-source threshold times 10, not configurable) it trips for one window.

**What you will see.**

- A production start with a short plaintext `ADMIN_PASS` fails with a `ValueError` naming
  `ADMIN_PASS_HASHED` (never the password).
- While the ceiling is tripped, a source that has not authenticated as admin within the
  last 12 hours gets the lockout's `429` (`Account temporarily locked. Try again later.`)
  before its credential is compared, so even the right password is refused until the
  window passes. A source that signed in within 12 hours is unaffected and keeps its own
  per-source lock. The `/metrics` scrape credential shares the check, so a scraper on an
  address that never signed in as admin is refused too while it is tripped. Correct
  credentials never move the counter. The trip is one `ERROR` log and
  `security_events_total{reason="admin_global_ceiling"}`; each refusal counts as
  `admin_global_throttle`.
- API keys and bearer tokens never pass through it.

**Action:**

- Set `ADMIN_PASS_HASHED` (Argon2id: `python -c "from argon2 import PasswordHasher;
  print(PasswordHasher().hash(input()))"`) and remove `ADMIN_PASS`; or lengthen the
  plaintext password to 16 characters or more. There is no switch to accept a short
  plaintext password in production: a short password is the thing the refusal exists for.
- If an operator is told to retry during a distributed attack, they sign in again once the
  window has passed (a minute); an address that has signed in is remembered for 12 hours.
  There is no setting to widen the ceiling.

## Each API key is its own principal, field encryption binds and always encrypts, and credentials read `_FILE`

**What changes.** Three corrections to how a credential is identified, stored and supplied.

- **One principal per API key.** A key configured in `API_KEYS_USER`, `_ADMIN`, `_JOB` or
  `_SCOPED` authenticated as one `user_id` shared by its whole class (`user-api`,
  `admin-api`, `job-service`, `scoped-api`). It now authenticates as `<class>:<fingerprint>`,
  for example `user-api:3fa9c0b1d2e4`: the first 12 hex characters of the key's SHA-256
  digest, the digest the rate limiter already keys on, never the key. Role, tenant and
  scopes are unchanged, and a key registered at runtime with
  `register_key(key, user_id="...")` keeps the id it was given. No authorization decision
  compared those four literals.
- **`FieldEncryptor.encrypt()` always encrypts.** It returned an input that began with `enc:`
  unchanged, so a user value such as `enc:hello` was stored in clear and a later read raised
  `DecryptionError`. The string API also bound no associated data, so a ciphertext copied
  from another row decrypted for the caller. `encrypt`, `decrypt` and `rewrap` now take an
  optional `context=` (build one with `field_context(tenant, table, column, row_id)`);
  a token written with it is labelled `enc:v2:` and only opens when the same context is
  supplied. Every `enc:v1:` token written by an earlier release still decrypts, and
  nothing is bound unless the caller passes a context. The only framework caller, the
  Postgres webhook store, uses the bytes API with its own AAD and is untouched.
- **`<NAME>_FILE` supplies the framework's own credentials.** `SECRETS_BACKEND` only ever
  reached connector credentials (`get_secret`); `SecurityConfig` and `StorageConfig` bound
  `SECRET_KEY`, `DB_PASSWORD` and the rest from the environment, so mounting them as files
  under `SECRETS_DIR` left them unset. `SECRET_KEY_FILE`, `ADMIN_PASS_FILE`,
  `ADMIN_PASS_HASHED_FILE`, `API_KEYS_USER_FILE`, `API_KEYS_ADMIN_FILE`,
  `API_KEYS_JOB_FILE`, `API_KEYS_SCOPED_FILE`, `JWT_SIGNING_KEY_FILE`, `JWT_KEYS_FILE`,
  `METRICS_PASSWORD_FILE`, `DATA_ENCRYPTION_KEYS_FILE` and `DB_PASSWORD_FILE` now read the
  value from the named file. The documentation and `.env.example` had said
  `SECRETS_BACKEND=file` did this; they now say what it does.

**What you will see.**

- **Per-key identity.** Audit rows, `AUDIT | AUTH` lines, conversation-history keys, quota
  buckets and MCP session owners separate per key. A quota budget that every user key
  shared (`QUOTAS_ENABLED`) becomes one budget **per key**, so N keys of a class can now
  spend N times what the class could. A conversation history written under the shared id
  (`user-api:<conversation_id>`) is orphaned: the same `conversation_id` starts a fresh
  history under the new id, and the old one expires with its TTL. A SIEM rule or dashboard
  that matches `user_id = "user-api"` must match the `user-api:` prefix.
- **Weak encryption keys.** A `DATA_ENCRYPTION_KEYS` entry that is not a base64 32-byte key
  and is shorter than 32 characters logs `SECURITY: DATA_ENCRYPTION_KEYS entry '<id>' is a
  passphrase shorter than 32 characters` at `ERROR` in production and `WARNING` elsewhere.
  It names the id, never the value. Nothing else changes: the key derives and decrypts
  exactly as before and the configuration still builds.
- **`_FILE` errors.** A `*_FILE` that names a file the framework will not read stops
  startup with `SECRET_KEY_FILE=<path>: <reason>` (missing, not a regular file,
  world-writable, over 64 KiB, not UTF-8, empty). It never falls back to the variable.
  `X` and `X_FILE` both set logs a warning and uses `X`; an empty `X` counts as unset.

**Action:**

- To keep the shared per-class identity (and with it the old quota buckets and
  conversation histories), set `API_KEY_PER_KEY_PRINCIPAL=false`; the histories orphaned by
  the change are readable again.
- Re-budget quotas if one key per integrator is now the unit you meant; a key that must
  keep sharing a budget with another should stay on the opt-out.
- A caller that relied on `encrypt()` being idempotent calls `encrypt_if_plain()` instead.
  A row stored in clear because its value started with `enc:` has to be repaired by hand;
  `decrypt` raises on it.
- To adopt context binding on an existing column, `rewrap(token, context=...)` each row
  (it re-binds a `v1` token on the way), then pass `require_context=True` when reading.
  **Rolling the framework back after binding rows** leaves the `enc:v2:` tokens unreadable
  to the older release (`Unsupported token scheme enc:v2`); unbound writes stay `v1` and
  roll back freely.
- To leave a weak key, add a `openssl rand -base64 32` key under a new id, make it
  `DATA_ENCRYPTION_ACTIVE_KEY_ID`, `rewrap` every token that `needs_rotation`, then drop
  the old entry ([Security & Encryption](../core-modules/security.md#weak-keys)).
- To feed the framework from mounted secrets, point the `*_FILE` variables at the files and
  unset the plain ones. To restore the previous behaviour, set the variables again; an unset
  `*_FILE` is ignored.

## Production refuses a template credential; the quickstart stays on loopback

**What changes.** Four defaults move toward fail-closed, and the release workflow stops
trusting a bare tag name.

- **Template placeholders.** `SecurityConfig` raises at construction in production (and in
  any environment the framework cannot classify) when `SECRET_KEY`, `JWT_KEYS`,
  `JWT_SIGNING_KEY`, `API_KEYS_USER`/`_ADMIN`/`_JOB`/`_SCOPED`, `ADMIN_PASS`,
  `ADMIN_PASS_HASHED`, `METRICS_PASSWORD` or `DATA_ENCRYPTION_KEYS` still holds the
  `__CHANGE_ME__` token (or `changeme`, `change_me`, `todo`, `dummy`). The message names the
  setting, never the value. Elsewhere it logs a warning, so `cp .env.example .env` keeps
  working. A failed `SecurityConfig` validation no longer prints its input either, so a real
  credential next to a bad one stays out of the logs.
- **Quickstart bind.** `docker-compose.core.yml`, `compose.yaml` and the project template
  `baselith init` writes publish the API on `127.0.0.1` (`BASELITH_BIND_ADDRESS`, default
  `127.0.0.1`). They run with `AUTH_REQUIRED=false`; Docker would otherwise publish them on
  every interface and bypass the host firewall.
- **Strict plugin integrity in the production assets.** `configs/.env.production` and
  `values-production.yaml` set `BASELITH_REQUIRE_SIGNED_PLUGINS=true`. Production already
  refused an unsigned plugin; strict mode also refuses one whose digest matches only a
  superseded hash surface.
- **Redis eviction.** Startup reads the cache Redis's `maxmemory-policy` and logs an ERROR in
  production (INFO elsewhere) when the server caps memory and evicts: revocation tombstones
  and replay nonces are keys in it. A server that denies `CONFIG GET` is not reported.
- **Accepted-risk register.** An entry of `.trivyignore.yaml` with a missing or unreadable
  `expired_at` is treated as expired by `scripts/audit_ignores.py` (it was kept forever).
- **Request rate limit.** The per-minute bucket follows the credential that authenticated.
  Before, it was keyed on the `X-API-Key` header whenever one was present, so a holder of a
  valid key sending `Authorization: ApiKey <key>` plus a different throwaway `X-API-Key` on
  each request got a new bucket every time; and `Authorization: ApiKey <key>` alone was
  limited per client address instead of per key. Clients that send only `X-API-Key` keep
  their bucket.
- **Release image.** The workflow resolves the tag to one commit that must already be on
  `main`, builds that commit in every job, and moves `latest` and the major and minor tags
  only forward.

**Action:**

- A deployment running on the template values stops starting in production: generate real
  ones (`python -c "import secrets; print(secrets.token_urlsafe(48))"`).
- To expose the quickstart API to the network, set `BASELITH_BIND_ADDRESS=0.0.0.0` in
  `configs/.env.docker.core` and put authentication in front first.
- A marketplace plugin refused under strict mode is re-signed (`python
  scripts/sign_changed_plugins.py baselith/plugins/<name>`); to restore the previous
  behaviour set `BASELITH_REQUIRE_SIGNED_PLUGINS=false`.
- If the startup ERROR names an evicting policy, move to `maxmemory-policy noeviction` (or no
  `maxmemory`) on that Redis, or give security state a Redis of its own.

## The chat WebSocket is metered like a request

**What changes.** `QuotaMiddleware` and `CostControlMiddleware` only ever saw HTTP, so a
caller who had spent a daily or monthly quota could keep chatting on `/v1/chat/ws`, every
turn running with no token, graph-query or hop ceiling. Each turn now takes a quota unit
(identity and tenant, when `QUOTAS_ENABLED`) and opens a cost context.

**What you will see.**

- With quotas on, a turn over budget answers an `error` frame
  (`"Quota exceeded for the daily window"`, with `retry_after`) and the socket stays open;
  a quota store that is down refuses the turn (`"Quota service unavailable"`). The unit is
  given back when the chat service failed before it streamed, and kept otherwise.
- A turn that breaches `AGENT_MAX_TOKENS` or a graph limit ends with
  `"Request budget exceeded for this deployment."`.
- A frame over 128 K characters closes the socket with code `1009` before it is parsed, and
  a frame that is not a JSON object (or is binary) costs an `error` frame; both used to be
  an unhandled error that dropped the connection.

**Action:** a client that kept one socket open past its quota must now handle those
`error` frames (none is followed by `final`). Nothing changes with quotas off, except the
cost ceilings now apply.

## `POST /feedback` bounds `sources`

`sources` takes at most 50 references, each within per-field limits (`document_id` and
`origin` 256 characters, `title` 512, `url`, `path` and any other text field 2048, a
free-form object at most 32 fields), on the typed branch and on the legacy fallback branch
alike. A payload over a limit is a `422` (it was accepted and fanned out to one graph write
per distinct `document_id`); the `422` no longer echoes the submitted values. The graph
writes themselves run at most 8 at a time. A conforming payload is unaffected.

## A queued agent run keeps its own conversation history

A run submitted to `POST /agent/async` filed its conversation history under
`anonymous:<conversation_id>`, so two users who sent the same `conversation_id` read and
appended to one history. It is now keyed by the enqueuing user (the bound agent
principal's user), the same key that user's `POST /chat` turns use. A history a queued run
wrote before the upgrade stays under `anonymous:` and is no longer continued.

## Rejection audit rows are budgeted, a failed retention sweep fails, and tool arguments leave the logs

**What changes.** Four small corrections to what a deployment writes down.

**What you will see.**

- **`auth.failed` rows are capped per source.** A request with no credential, and an
  authenticated principal refused with `403`, used to write one audit row each, without
  limit. Per client bucket (per credential for a `403`) and window the first
  `AUTH_FAILURE_LIMIT_PER_MINUTE` rows (five times that for a `403`) are written as
  before; the rest become one summary row per window, `action` `unauthorized_suppressed` /
  `invalid_credential_suppressed` / `forbidden_suppressed` with `details.suppressed`, and
  each is counted in `security_events_total{reason="audit_suppressed"}`. A request with no
  credential and one whose credential did not verify have separate budgets, a `403` is
  budgeted per credential (two API keys of one role class do not share one), and a ceiling
  of ten times the per-source budget bounds the rows per outcome across all sources
  (`details.scope = "all_sources"`). The budget check does not move
  `security_events_total{reason="rate_limited"}`. A query that counted `auth.failed`
  rows to measure attack volume must add `details.suppressed`. The responses are
  unchanged. See [Middleware › Audit rows are budgeted](../core-modules/middleware.md#audit-rows-are-budgeted).
- **The retention sweep reaches every tenant and says when it failed.** The scheduler
  and `POST /privacy/retention/sweep` now run as the `system` tenant (the route after
  its platform-credential check), so under `DB_RLS_ENABLED=true` they purge every
  tenant's expired rows instead of none or one tenant's. A provider that raises is a
  failed sweep: `RetentionReport.failed`, an error-level log, a `privacy.retention`
  audit event with `success=false`, `mas_privacy_retention_sweeps_total{outcome="failed"}`,
  and `500` (`code: retention_sweep_failed`) from the route instead of `202` with
  `purged: 0`. A deployment that has been running RLS with retention enabled may now
  purge a backlog on its first sweep. The sweep's audit record carries tenant `system`.
- **Log fields.** `mcp_tool_call` (was an unstructured `MCP tool call: tool=…,
  arguments={…}` line) carries `tool_name`, `argument_count` and `arguments_digest` (a keyed HMAC,
  comparable within one process only), no value; the `mcp_client_connecting` record of a stdio server carries `executable`,
  `arg_count` and `server` instead of `command`; `mcp_tool_output_schema_violation`
  carries `keyword` and `path` instead of `error`. A log query or alert reading the old
  fields has to read the new ones.
- **`TaskQueueConfig` redacts the broker password.** `repr()`, `str()`, `model_dump()` and
  `model_dump_json()` no longer print `user:password@` of `QUEUE_REDIS_URL` /
  `TASK_QUEUE_REDIS_URL`; `get_redis_url()` still returns the real URL.

## Work carries the identity it was started under

**What changes.** `baselith.core.auth` exports `AgentPrincipal`, `current_principal`,
`bind_principal`, `reset_principal` and `principal_from_user`: who acts, through which
client and with which granted scopes (see [The agent principal](../core-modules/auth.md#the-agent-principal)).
It is bound by the HTTP and MCP gates, carried in a queued job's metadata, recorded with a
durable run and bound again when it resumes, and a verified A2A peer becomes its client.

**What you will see.**

- A `tool.invoke` / `tool.blocked` audit record gains `details.client_id` (and, for a
  delegation, `details.delegated` and `details.on_behalf_of`); its `user_id` comes from the
  principal when no request bound one (a queued job, a resumed run). `ToolHookEvent` gains
  `user_id` and `client_id`; an approval request gains `requested_by` and its description
  names the user and the client. Every one of these is absent when nothing is bound, and a
  hook that does not read them is unaffected.
- A job enqueued under a principal carries `meta["principal"]`. It is not `user_id`: that key
  rebinds the user context, which decides where a `personal` plugin keeps its data. A caller's
  own `meta` cannot replace it, a record the worker cannot read binds a principal that holds
  nothing, and a dead-lettered job keeps it, so a replay runs under it again.
- A durable run started under a delegation resumes under it: it no longer finishes with the
  owner's whole authority after a restart. A run recorded before this, or started with
  nothing bound, resumes as it did; a record that cannot be read, or that names another
  tenant than the checkpoint's, resumes as a principal that holds nothing.
- `baselith.core.context` is now a recorded **stable** module in the [stability
  tiers](api-stability.md); nothing about its behaviour changes.

**What does not change.** The core makes no authorization decision on the principal: it is
evidence, and a consumer that enforces scopes reads it.
A per-tool required scope, a per-client rate limit and per-peer grants stay for a later
release and will be announced here first.

## A crew result says whether the manager reviewed a task

`TaskResult` gains `reviewed: bool | None`. In the hierarchical process it is `True` when the
manager judged the output and `False` when the review could not be obtained or read (the
manager failed, or answered something that is not the expected JSON) and the task was
approved by default. Nothing else changes: the review stays fail-open, `review` still reads
`"approved"` in that case, and the field is `None` outside the hierarchical process.

## Crews: the hand-off default becomes `protected` in 2.0

**Nothing changes in this release.** A crew still pastes each task's output into the
next task's prompt unchanged, and a group-chat moderator still reads the transcript
unchanged. From `2.0` the default is `protected`: each output is cut to the
tool-output budget (8000 characters unless `BASELITH_TOOL_OUTPUT_MAX_CHARS` says
otherwise, keeping the head and the tail), scanned, and wrapped in the
untrusted-content envelope that marks it as data. A task that relied on receiving a
long output whole would receive its head and tail.

A process that never chose logs one warning, and raises one `DeprecationWarning`,
the first time a hand-off is resolved from the unset setting. To keep today's
behaviour when the default moves, or to remove the warning now, choose:

```bash
ORCHESTRATOR_CREW_HANDOFF=raw        # the behaviour of every release so far
ORCHESTRATOR_CREW_HANDOFF=protected  # the behaviour of 2.0, available now
```

One crew chooses for itself with `Crew(..., handoff=RAW_HANDOFF)` and one moderator
with `LLMManagerSelector(..., handoff=RAW_HANDOFF)`; an argument always wins over the
setting. Under `protected` an output that is cut is logged
(`handoff_output_truncated`, with the source and the sizes), so a deployment can find
the crews a smaller budget would affect before the default moves.

**Durable crews.** A step of a durable crew is keyed by a hash of its prompt, so a
crew that resumed under a different hand-off than it started under used to run every
task after the first one again, tool effects included. A durable crew now records the
mode it starts under, as a step of its own (category `crew_handoff`, before its first
task), and resumes under it, so changing the setting, or the default moving in 2.0,
never changes a run in flight. A run recorded before this release has no such step; it
keeps the behaviour it had: the setting if an operator set one (changing an explicit
setting by hand with such a run in flight still re-runs the tasks after its first), and
`raw` otherwise. A crew given a `handoff=` argument is never recorded: the argument is
the developer's decision. A parallel crew hands nothing over and records nothing.

## An approval decision answers the request the reviewer saw, and the reviewer can read it

**What changes.** `POST /approvals/{run_id}/decision` used to record the decision on whatever
the run held pending when it arrived and to replace one already there, so a retried POST or
a stale listing could approve a later, different call unseen, and a denial could be turned
into an approval before the resume. The route now takes the `tool_name` and `args_digest`
that `GET /approvals` returns under `pending_approval`, always refuses to overwrite a
decision, and answers **409** when the request does not match or is already decided. Separately,
the argument preview a reviewer is shown no longer hides data without saying so, and a
synchronous approval channel is now shown the arguments too.

**What you will see.**

- The two body fields are optional. A client that sends neither keeps working, is recorded as
  before and gets `"bound": false` in the response (new field; `true` otherwise) plus an
  `approval_decision_unbound` warning in the server log. **Sending neither is deprecated**:
  echo the listing's values. The first-party SDKs take them as `decide_approval(...,
  tool_name=, args_digest=)` and `decideApproval(runId, { approved, tool_name, args_digest })`,
  and report `bound` on the result.
- A second decision on one request is a `409` with code `approval_already_decided`; a decision
  for a request the run no longer holds is a `409` with code `approval_mismatch` and records
  nothing. A client that retried a decision on purpose now has to treat `approval_already_decided`
  as "someone answered first".
- `args_preview` is rebuilt: strings are masked one by one by the name they sit under instead
  of over the serialised JSON, so a field named exactly `code` (the Tree-of-Thoughts
  `execute_code` gate) is shown as code instead of `[REDACTED]` unless its value is a
  credential (a verification code, a long unbroken token). Every other credential name keeps
  blanking its string whatever it holds, `key`, `pin`, `otp`, `totp`, `sig`, `signature`,
  `session`, `session_id` and `sid` included, and a mapping or list under one is blanked
  whole; only a bare number under them or under a count name such as `token_count` is shown.
  The preview shows no more than the one it replaced, except for that source text and for
  numbers. A long field keeps its head and tail with
  `[N of M chars omitted]` between them, so a few long fields no longer push a recipient or a
  URL out of view, and a container that is cut says how many fields or items are not shown.
  The text is still at most 1000 characters and the digest is unchanged, so a pause persisted
  by an earlier release is matched as before.
- `enforce_approval` passes `args_preview` and `args_digest` in the `context` of a synchronous
  `human_intervention.request_approval` call, each only when the caller supplied it. A channel
  adapter has to render them; the description is unchanged. When a requester or a reason is
  put in front of a stored preview, it is the lead that is shortened, not the arguments.

See [REST API](../api/rest.md) and
[Orchestration › What the reviewer reads of the arguments](../core-modules/orchestration.md#approval-preview).

## A credential no longer travels over plain http to a public host

**What changes.** The rule the inference client already applied (a bearer token goes over
`https`, or over `http` only to loopback or a cluster-internal host) now covers the MCP
Streamable HTTP client, the connector HTTP path and the webhook dispatcher. Each refuses
before a byte is sent.

**What you will see.**

- An `MCPClient`/`HTTPClientTransport` with `Authorization`-style `headers` or an `auth`
  provider for an `http://` URL on a dotted public name raises `MCPBlockedError` at
  construction; a credential an `auth` provider or the 401 hook returns later is refused
  the same way.
- Names that point at the local machine (`host.docker.internal`, `host.containers.internal`,
  `*.localhost`) count as private; a URL that embeds `user:password@`
  counts as a credential, and a single label that is really a number (`134744072`) as an address.
- A `ConnectorHttp` request carrying a credential header to an `http://` public host raises
  `ConnectorEgressError`.
- `POST /webhooks` with a credential header (`Authorization`, `X-Api-Key`, anything named
  `*token*`/`*key*`/`*secret*`, a cookie) and a plain-`http` public URL answers `422`. A
  stored endpoint like that now fails each delivery with `last_error` =
  `insecure_credential_transport` and sends nothing.

**Action:** move such endpoints to `https`, a cluster-internal name or loopback. There is no
setting to turn the check off. See
[credentials in the clear](../core-modules/security.md#credentials-in-the-clear).

## Webhook delivery records and endpoint views show less

`GET /webhooks/deliveries` and the replay route no longer return the SSRF guard's sentence
(`resolves to a blocked address (10.0.0.5)`) in `last_error`: a blocked dispatch is stored
as `ssrf_blocked`, and a record an older build wrote is cut back to that code when shown.
`POST /webhooks` and `GET /webhooks` return each custom header with its value masked as
`***` (the names stay); delivery still uses the real values. A client that read a header
value back from the API must keep its own copy.

## Child processes no longer inherit the application's secrets

The marketplace installer's `git clone`, `pip install` and `pip uninstall`, and the
`run_skill_script` tool, started their child with the full process environment, which holds
every `.env` secret. They now get an allowlisted environment
([`scrubbed_env`](../core-modules/security.md#child-process-environment)): installs keep
`PATH`, `HOME`, proxy and CA variables and `PIP_*`; a skill script gets `PATH`, `HOME`, the
locale, the temp directory and the interpreter's encoding switches only.

**Action:** a bundled skill script that read a credential from `os.environ` must get it
another way (a file next to it, an argument). An installer behind a proxy or private CA
needs nothing: those variables are kept.

## AP2: intents are bounded and a consumed intent stays consumed

Nothing in the runtime calls `verify_chain` or `execute_payment` yet, so this reaches only
code that does. `sign_intent` and `verify_chain` now refuse an intent that stays valid for
more than 7 days (`MAX_INTENT_LIFETIME_SECONDS`, the time the replay ledger remembers it)
and any mandate holding `nan` or `inf`. The ledger key is the signer's key fingerprint plus
the intent id (an id consumed under the old bare key is not recognised). A configured Redis
whose client cannot be built now raises `ReplayLedgerUnavailableError` instead of falling
back to a per-process ledger. See [AP2](../core-modules/ap2.md#intent-lifetime-and-finite-numbers).

## The AP2 payment chain has its own package

`baselith.core.world_model` held two unrelated things: a predictive simulation, and
the signed-mandate payment chain (`mandates`, `mandate_conditions`, `payments`,
`delegated`, `replay_guard`). The chain is now [`baselith.core.ap2`](../core-modules/ap2.md),
a `beta` package of its own, so a protocol with money behind it no longer shares a
compatibility promise with a research sketch.

**Nothing has to change.** Every module path under `baselith.core.world_model` and every
name `baselith.core.world_model` exported still imports, and is the same object as the
one in `baselith.core.ap2`, so `isinstance` checks and the process-wide replay guard are
shared. New code should import from `baselith.core.ap2`. The old paths are
re-exports, so a test that patches a name through one (`mock.patch(
"baselith.core.world_model.payments.<name>")`) no longer reaches the code that
uses it: patch `baselith.core.ap2.payments.<name>` instead. Private names and
imported helpers that were never part of a module's public surface are not
re-exported. The logger names of those modules
changed with their module path (`baselith.core.ap2.payments`), which matters only to a
logging configuration that targets them by name.

## Crews can protect the hand-off between tasks

A crew pastes each task's output into the next task's prompt, and a group-chat moderator
reads the transcript. The default behaviour is unchanged (see the entry above for
when that changes). Set
`ORCHESTRATOR_CREW_HANDOFF=protected` to bound those outputs, scan them and wrap them in
the untrusted-content envelope for every crew and moderator in the deployment (a crew's
`handoff=` argument always wins). Check on your own model that a downstream task still
follows its description when the previous output is marked as data before you switch a
planner-and-executor crew over. `ORCHESTRATOR_CREW_HANDOFF=strict` also withholds each
paragraph the scan flags as an instruction to the model; a legitimate paragraph that
quotes an injection phrase is withheld too, so try it on your own traffic first. A durable crew started before the entry above
resumed after an explicit setting changes replays its first task and runs the rest again; one started after it keeps its mode.

## Skills generated by `skill_evolution` need three sections

`SkillProposer` now drops a generated skill whose body lacks a clarification, a
rationalizations or a verification section, and revises an existing skill within bounds
instead of replacing it with a fresh document. Pass
`SkillProposer(require_sections=False)` for the previous acceptance rule. The declarative
loader only logs a warning for a hand-written skill that lacks them; it still loads it.

---

## 1.0: one top-level package

The `baselith-core` wheel now installs a single top-level package, `baselith`.
`core.*` is `baselith.core.*` and `plugins.*` is `baselith.plugins.*`; the
facade (`from baselith import Agent`) is unchanged. A project with its own
`core` package (a Django app, typically) can now install the framework.

**What can break:**

- Deep imports. Rewrite them with the codemod (`--no-move` on your own
  project), or install `baselith-core-compat` while you migrate.
- Jobs queued by 0.x. Their function paths name the old modules, and the
  dead-letter replay allowlist now defaults to `baselith.core.,baselith.plugins.`.
  Drain the queues before upgrading.
- Log filters, dashboards and alerts keyed on the old logger names.
- Third-party plugins written for 0.x. They need the compat package or a 1.0
  release that declares `min_core_version: 1.0.0`.
- Container paths (`/app/baselith/core`), volume mounts of the repository's
  plugins, a custom `alembic.ini`, and direct `python -m` calls to framework
  modules.

The full procedure, with the codemod, the compat package and the operator
checklist, is in [Migrating to 1.0](migrating-to-1-0.md).

### The `agents` and `goals` shims are gone

`core.agents` and `core.goals` were deprecated in 0.39 with removal announced
for 1.0, and every import has warned since. They are removed: neither
`baselith.core.agents` / `baselith.core.goals` nor, through
`baselith-core-compat`, `core.agents` / `core.goals` resolves any more.

| Removed | Import instead |
| --- | --- |
| `core.agents.BrowserAgent`, `core.agents.browser_agent`, `browser_tools`, `browser_types` | `baselith.plugins.browser_agent` |
| `core.agents.CodingAgent`, `core.agents.coding`, `coding_tools` | `baselith.plugins.coding_agent` |
| `core.goals.Goal`, `GoalStatus`, `GoalTracker` | `baselith.plugins.goals` |

The classes are the same objects the shims re-exported, so the import is the
only change. The other three frozen shims (`doc_sources`, `routers`,
`scraper`) stay, still `deprecated`, with no removal date announced.

### Consent records are tenant-scoped

The consent log was keyed by subject id alone, so two tenants sharing a
subject id shared its consent chain, and its DSR export and erasure. Records
now carry `tenant_id`; reads, withdrawals, exports and erasures see only the
current tenant. Records written before the upgrade belong to the `default`
tenant. A deployment that recorded consent for other tenants before the
upgrade finds those records under `default`; re-record them, or re-file them
with `subject_key(subject_id, tenant_id)` in a custom `ConsentStore`. Subject
ids with control characters are refused.

### Overdue deprecations are removed

Two APIs announced for removal in 0.41.0 outlived their date; 1.0 removes
them:

- `InputGuard.validate_async()`: use the orchestrator's `guard_input_async`,
  or `InputGuard.classify()` for an LLM verdict.
- `baselith.core.services.evaluation` (its `EvaluationService` alias and
  `get_evaluation_service()`): use `baselith.core.evaluation.EvaluationService`
  and `baselith.core.evaluation.metrics.FaithfulnessEvaluator` /
  `AnswerRelevancyEvaluator`.

### Settings built in code honour aliased fields set by name

`VoiceConfig(openai_api_key=...)`, `WebhookConfig(allow_internal=...)` and every
other keyword named after an aliased field used to be dropped without an error:
the instance silently took the environment's value (or the default) instead.
They are now applied, and they win over the environment. Code that passed such
a keyword and relied, unknowingly, on the environment value will now get the
value it passed. Environment variables are unchanged: no new names bind. See
[Configuration › Building a settings object in code](../core-modules/config.md#settings-in-code).

### Deprecations announced in 1.0 (removed in 2.0)

Both keep working through 1.x; both name their removal version when used.

- **`baselith.core.webhooks.ssrf`** — `validate_webhook_url()`,
  `resolve_pinned_target(url, allow_internal=...)` and `WebhookSSRFError`, also
  re-exported by `baselith.core.webhooks`. No framework module uses them any
  more; the two functions warn (`DeprecationWarning`) on every call. Import
  from `baselith.core.security.ssrf` instead:
  `assert_url_safe(url, SsrfPolicy(allow_internal=x))`,
  `resolve_pinned_target(url, SsrfPolicy(allow_internal=x))` and `SsrfError`.
  `WebhookSSRFError` is the same class as `SsrfError` (so existing `except`
  clauses keep working) and cannot warn — search for the name. See
  [Security › Deprecated shims](../core-modules/security.md#deprecated-shims).
- **`BASELITH_PLUGIN_ENV_LEGACY_DENYLIST`** — the opt-out that exports a plugin
  `.env`'s out-of-namespace keys to `os.environ`. Setting it now logs a
  deprecation warning naming 2.0, once per process; from 2.0 it is ignored.
  Rename each key the plugin-env warnings list into the plugin namespace, or
  declare it in the manifest's `environment_variables`. See
  [Plugins › Plugin-specific environment variables](../core-modules/plugins.md#plugin-specific-environment-variables-env).

---

## Security postures that are now fail-closed

### MCP tokens are bound to the MCP resource (RFC 8707)

A bearer token whose `aud` claim is neither this MCP endpoint's URL nor its bare
origin is **rejected** (`401`, JSON-RPC `-32001`). A token carrying no `aud` at
all is rejected the same way. API keys are exempt — they have no issuer and no
audience to bind.

| Setting | Default | Effect |
|---|---|---|
| `MCP_REQUIRE_TOKEN_AUDIENCE` | unset | Resolves **at request time**: enforced in production, off elsewhere. `false` stands the whole check down. |
| `MCP_RESOURCE_URL` | `""` | Pins the canonical resource identifier. Unset, it is derived from `request.base_url` — i.e. from the `Host` header. |

**What can break:** `JWT_AUDIENCE` is pinned once per deployment, so the outcome
is binary. If your tokens carry an audience that is not the MCP resource URL,
*every* token mismatches and the endpoint becomes unreachable. Before upgrading a
production deployment, either request the MCP resource URL via the RFC 8707
`resource` parameter when obtaining tokens, or set `MCP_RESOURCE_URL` to the
audience your tokens already carry. `MCP_REQUIRE_TOKEN_AUDIENCE=false` is the
lever if you cannot reissue today.

See [MCP › Audience binding](../core-modules/mcp.md#audience-binding).

### Plugin admission gates refuse instead of warning

`BASELITH_ENFORCE_PLUGIN_COMPAT` and `BASELITH_ENFORCE_PLUGIN_CONFIG` are now
**on by default**. A plugin whose declared `min_core_version` /
`max_core_version` / `plugin_dependencies` are unsatisfied, or whose config
violates its own declared JSON Schema, is **skipped** rather than loaded with a
warning. Both variables survive only as explicit downgrade flags:
`false`/`0`/`no`/`off` restores warn-only while a manifest is corrected.

**What can break:** `plugin_dependencies` are part of the compat gate, so
**disabling a plugin now disables its dependents**. Turning `browser_agent` off
in `configs/plugins.yaml` skips every plugin that declares it as a dependency, where it
previously logged a warning and loaded anyway. Either disable the dependents explicitly, or set the
downgrade flag for the duration.

See [Plugin System › Load-time Admission Gates](../core-modules/plugins.md#load-time-admission-gates).

### A manifest that is present but invalid is refused

The manifest schema is now `extra="forbid"`. An unknown key fails validation with
a did-you-mean hint, and the plugin is refused **in every environment**. A plugin
with *no* manifest at all still loads — that is the documented legacy shape.

The previous behaviour loaded a broken-manifest plugin with no declared
`permissions`, no `min_core_version` and no declared `environment_variables` —
strictly *more* authority than its author asked for, granted because of a typo.

See [Packaging › Manifest Fields](../plugins/packaging.md#manifest-fields).

### An approval decision must name an authenticated approver

`record_approval_decision(..., approver=None)` now raises `ValueError`, resolved
**before** the checkpoint store is touched. Pass an `ApprovalPrincipal` built
from the authenticated identity on an HTTP surface, or a bare reviewer id for an
in-process caller (recorded as `auth_method="programmatic"`). Every decision now
also emits an `AuditEventType.APPROVAL_DECISION` audit event.

See [Orchestration › Durable human-in-the-loop approvals](../core-modules/orchestration.md#durable-human-in-the-loop-approvals-pause-decide-resume).

### `AUDIT_CHAIN_REQUIRE_KEY=true` makes a bad audit config a boot failure

Setting it asks for a *tamper-evident* trail, and "boots fine, audit silently
off" is the one outcome that setting exists to prevent. With it on, an absent
`AUDIT_CHAIN_HMAC_KEY` — or any audit configuration that will not validate —
raises `AuditChainKeyError` out of `configure_audit_logging()` /
`start_audit_trail()` and stops startup. Every other audit misconfiguration still
degrades to a logged warning.

Leaving it off keeps the previous behaviour, with one loud startup warning when a
chained sink opens unkeyed.

See [Audit Trail › Tamper evidence](../core-modules/audit-trail.md#tamper-evidence).

### The indirect-injection scan of tool output is on by default

`BASELITH_INDIRECT_SCAN_TOOL_OUTPUT` changed from an opt-in to a **kill switch**.
Every tool observation is scanned and sanitized before it re-enters the context
window unless the variable is set to `0`/`false`/`no`/`off`.

Tool observations are additionally wrapped in the
[untrusted-output envelope](../core-modules/orchestration.md#untrusted-output-envelope),
and the matching system-prompt sentence (`UNTRUSTED_OUTPUT_SYSTEM_RULE`) is
appended once when an agent has tools.

!!! danger "`wrap_untrusted` is not idempotent"
    If you wrap observations yourself, call it at **exactly one seam**. There is
    deliberately no "already wrapped, return unchanged" shortcut — that shortcut
    let a crafted payload place text outside every envelope under a forged `tool=`
    attribute. Double-wrapping is the safe outcome, so calling it twice nests.

### Retrieved documents and recalled memories are enveloped

The built-in RAG handlers (`qa_docs`, streaming and not) now scan every
retrieved chunk and wrap it in the untrusted envelope, and `RAG_SYSTEM_PROMPT`
says the context is data, not instructions. `context["memory_context"]` is now
one enveloped, scanned bullet list instead of plain `- …` lines. Code that
parsed either string must strip the envelope (`unwrap_untrusted`) first; see
[Orchestration › Streaming pipeline](../core-modules/orchestration.md#streaming-pipeline).
MCP results now scan **every** text part, not only a lone text item.

### A standalone `Agent` refuses declared-destructive tools and has a budget

Outside an orchestrated request, a typed `Agent` (and so a `Crew`) now refuses
a tool explicitly declared `category="destructive"` unless it was given an
`autonomy_policy`; plain callables, tools left at the default category and
connector actions left at their default category run as before, and an `Agent`
built inside an orchestrated request (by a plugin handler) is not guarded.
Pass `autonomy_policy=None` to restore the old behaviour. A standalone run now
binds a default `LoopBudget` (the orchestrator's dollar, token and wall-clock
caps) when none is ambient; `GroupChat` and a swarm `Colony.execute_batch` bind
one **shared** budget whose iteration and tool-call counters are lifted, since
every participant's ticks land on it. Pass `loop_limits=None` (`budget=None`
for `GroupChat`) to opt out. Tools whose schema fits the strict dialect are
sent with `strict=True`. Details:
[Agent › Safe defaults for a standalone run](../core-modules/agent.md#safe-defaults-for-a-standalone-run).

### Replayed conversation history is enveloped

The prior turns the RAG prompt replays (`history_text`, rendered by
`build_rag_user_prompt`) and `context["recent_history"]` are now scanned and
sealed in one `<untrusted_tool_output tool="conversation_history">` envelope
(`render_history_context`), and `RAG_CONTEXT_IS_DATA_RULE` names the
conversation as data. Code that parsed `recent_history` must strip the
envelope (`unwrap_untrusted`) first, and must not wrap it again. See
[Orchestration › Streaming pipeline](../core-modules/orchestration.md#streaming-pipeline).

### MCP `structuredContent` is scanned

`MCPClient.call_tool()` now scans every string leaf (and key) of a tool's
`structuredContent` under the same `BASELITH_SANITIZE_EXTERNAL_CONTENT` policy
as text parts; non-string values and the object's shape are unchanged. A
payload deeper than 32 levels or wider than 10 000 containers has its
remainder scanned for detection as one block; when that is flagged under the
sanitize policy its strings are sanitized in place without recursion, and the
shape is never changed. A sanitized key that would collide with an existing
key keeps its original text, so no value is dropped. See
[MCP](../core-modules/mcp.md).

### A `Crew` run shares one crew-wide budget

With no ambient budget, `Crew.run()` now binds one shared `LoopBudget` for the
whole run (`shared_loop_limits()`: the orchestrator's dollar, token and
wall-clock caps, counters lifted), so a crew can no longer spend the default
cap once **per task**. A breach aborts the crew with `BudgetExceededError`.
`Crew(loop_limits=None)` restores the per-task default; an explicit
`LoopLimits` replaces the caps. An agent's own explicit `loop_limits` (e.g.
`LoopLimits(budget_usd=0.05)`) are still enforced for its task — and under any
ambient budget (group chat, swarm batch, orchestrated request) — through a
nested child budget that also charges the enclosing one, once. See
[Agent › Multi-agent crews](../core-modules/agent.md#multi-agent-crews-crew-task).

### Async agent runs report `retrying` between attempts

`run_agent_task` is enqueued with RQ retries (`TASK_QUEUE_DEFAULT_RETRY_COUNT`,
default `3`). An attempt that fails while retries remain now records the
non-terminal status `retrying` and emits no webhook; only the final attempt
marks `failed` and emits `agent.failed`. A poller must stop on `completed`,
`failed` or `cancelled` only. See
[Task Queue › Async Agent Runs](../core-modules/task-queue.md#async-agent-runs-agentasync).

### MCP stdio servers launch only from what the operator allows

The MCP client now treats every server it launches as untrusted. A stdio
server that started under 0.x will most likely **not start** after the upgrade
until you opt in:

| Setting | Default | Effect |
|---|---|---|
| `MCP_STDIO_ALLOWED_DIRS` | `""` | Absolute directories a `python`/`node`/`deno`/`bun`/`uv` server script must live in. Empty: no script runs. |
| `MCP_STDIO_TRUSTED_BIN_DIRS` | system dirs + active venv | Where a command name is resolved. `PATH` is never consulted. |
| `MCP_STDIO_ALLOWED_MODULES` | `""` | Modules `python -m` may run. Empty: `-m` is refused. |
| `MCP_ALLOW_PACKAGE_RUNNERS` | `false` | `npx`, `uvx`, `bunx` and friends, even when listed in `MCP_ALLOWED_COMMANDS`. |
| `MCP_STDIO_ENV_PASSTHROUGH` | `""` | Extra parent variables a server may inherit (a trailing `*` matches a prefix). |
| `MCP_STDIO_ALLOWED_ENV_KEYS` | `""` | Loader variables (`PATH`, `LD_*`, `PYTHON*`, `NODE_*`, proxies) a spec's `env` may set. |

**What can break:**

- A server run through an interpreter (`python server.py`, `node index.js`)
  is refused until its directory is in `MCP_STDIO_ALLOWED_DIRS`; inline code
  (`python -c`, `node -e`) and remote scripts are refused for good.
- Shells and exec-wrappers (`sh`, `bash`, `env`, `xargs`, ...) are refused
  whatever `MCP_ALLOWED_COMMANDS` says, and allowlist names now match exactly:
  list `python3.12` to allow `python3.12`.
- The server no longer inherits the parent environment. Only a short built-in
  list (`PATH`, `HOME`, locale, temp and time-zone variables) passes; a server
  that read an API key from the inherited environment must get it through its
  spec's `env` or `MCP_STDIO_ENV_PASSTHROUGH`.
- Server-initiated requests (`sampling/createMessage`, `elicitation/create`,
  `roots/list`) are answered with a JSON-RPC error unless the `MCPClient` was
  given an `input_provider`.

See [MCP](../core-modules/mcp.md).

### The MCP client refuses compressed responses

The HTTP transport and `OAuthClient` send `Accept-Encoding: identity`, and a
response with any other `Content-Encoding` fails with `MCPTransportError`
before its body is read: the body caps count uncompressed bytes, and a
compressed body would be inflated in memory before any cap could see it.
`MCP_CLIENT_MAX_RESPONSE_BYTES` (4 MiB), `MCP_CLIENT_TOTAL_DEADLINE_SECONDS`
(60) and a bounded `tools/list` pagination apply to every server.

**What can break:** a remote MCP or OAuth server that compresses regardless of
`Accept-Encoding`, or a tool listing past `MCP_CLIENT_MAX_PAGES` /
`MCP_CLIENT_MAX_ITEMS`. `baselith.core.mcp.bounded_http.check_declared_length`
is now `check_response_headers`.

### Other capped HTTP readers refuse brotli and zstd

The connector client, the plugin-update source, the inference HTTP client,
the voice providers and the `web_scraper` / `document_sources` fetchers read
bodies through `baselith.core.security.bounded_body`: they send
`Accept-Encoding: gzip, deflate`, inflate gzip/deflate under their size cap
(a compressed body used to be expanded whole before the cap saw it), and
refuse any other `Content-Encoding` before reading the body.

**What can break:** a server that answers with `br` or `zstd` regardless of
`Accept-Encoding` — the call now fails (`ConnectorError`, `SourceError`,
`InferenceError`, `VoiceUpstreamError`, `FetchError` 415, or a skipped page)
instead of succeeding.

---

### Vector point ids are tenant-scoped

A chunk's point id used to be derived from the document id and the chunk
position only. The id is the point's primary key, and an upsert on an existing id
replaces the stored payload, tenant included, so two tenants that used the same
document id (a file name, an id a client chose) wrote over each other's chunks,
and the later writer then owned them.

The id now includes the tenant for every tenant other than `default`. The
`default` tenant keeps the original derivation byte for byte, so a single-tenant
deployment is unaffected and re-indexing lands on the points it already has.

**What changes for a multi-tenant deployment:** chunks indexed before the upgrade
keep their old ids. Re-indexing such a document writes a second copy under the
new ids; delete the document first (`VectorStoreService.delete_document`, or
`DELETE /knowledge/documents/{id}`), which removes both, and index it again.
Documents that were never indexed under the same id by two tenants lost nothing
and can simply be left alone.

---

## Supply chain

### Hash surface V5 — the plugin manifest is now signed

`CURRENT_HASH_SURFACE` is `V5_MANIFEST`. The digest now covers a canonical
projection of the manifest, so `permissions` (egress, tools, secrets),
`python_dependencies`, `min_core_version`, `name` and `entry_point` all move the
hash. Injecting `integrity_sha256` / `signature_ed25519` /
`hash_surface_version` after computing the digest still works — those three keys
are excluded from the projection — and comments, key order and YAML-vs-JSON
spelling remain free.

**What to do:** re-sign every plugin
(`python scripts/sign_changed_plugins.py --all`, or `baselith plugin sign <path>`
per tree). Every signed tree under `plugins/` now declares
`hash_surface_version: 5` — the nine official plugins the typing gate covers,
plus the `example-plugin` authoring reference. Editing a manifest key is now a
re-signing event, exactly like `npm run build`.

A pre-V5 signature still verifies **outside** strict mode, with a warning naming
what it does not cover. Under `BASELITH_REQUIRE_SIGNED_PLUGINS=true` it is
refused.

!!! danger "Signature enforcement alone does not close the manifest gap"
    `BASELITH_REQUIRE_PLUGIN_SIGNATURES=true` without
    `BASELITH_REQUIRE_SIGNED_PLUGINS=true` still accepts a V4-era signature — and
    a V4 signature says nothing about `permissions:`. Re-sign at V5, or enable
    both.

See [Packaging › Hash surface generations](../plugins/packaging.md#hash-surface-generations).

### Trust store: key identity, expiry and revocation

`BASELITH_PLUGIN_TRUST_STORE` points at a JSON file of
`{key_id, public_key_hex, not_after, revoked}` entries, merged with the legacy
`BASELITH_PLUGIN_TRUST_ROOTS`. A store entry for the same key **wins**, so
revoking a key takes effect even while it is still listed in the env var. A
missing, unreadable or malformed store yields no keys at all — which, with
signature enforcement on, refuses every plugin.

See [Security › Plugin trust store](security.md#plugin-trust-store).

---

## API and signature changes

### A durable approval covers the call it was requested for

A recorded approval used to match on tool name and category alone, and nothing
consumed it, so after a reviewer approved `deploy` for one set of arguments
every later `deploy` call in the same run went through, whatever its
arguments. The pause now records the SHA-256 of the call's canonicalised
arguments (`args_digest`) and a decision matches only that digest; earlier
decisions are carried forward (`pending_approval["decided"]`, newest 64) so
a resumed run replaying an approved call still finds its approval.

**What can break:** a run that calls the same tool with different arguments
now pauses once per distinct call instead of once per tool. Callers that pass
no arguments (`HUMAN` workflow nodes, plugin gates) and runs paused by an
earlier release keep matching by tool and category. A custom checkpoint object
used with `enforce_approval` must accept an optional `args_digest` on
`approval_decision` and `await_approval`.

### Workflow `TOOL` nodes are gated under an orchestration context

A workflow run by the orchestrator (`WorkflowFlowHandler`,
`Orchestrator.register_workflow`) now pushes every `TOOL` node call through
`enforce_tool_invocation`, like the Agent and ReAct loops: agent contract,
plugin capability, pre-hooks, autonomy approval, tool-call budget, rate limit
and audit. Before, a `TOOL` node called its function directly, so the same tool
was gated in a chat turn and free in a workflow.

**What can break:** a `TOOL` node that declares no `config["category"]` is
treated as `destructive`, so under the default `SUPERVISED` autonomy level with
no approval channel its run now fails with "requires human approval". Declare
the category on side-effect-free nodes (`.tool(..., category="read_only")`).
A `WorkflowExecutor` called directly, without `gate_context`, is unchanged.

### `A2AClient.invoke` speaks JSON-RPC to `POST {endpoint}/a2a`

The client used to post a legacy message to `{endpoint}/a2a/invoke`, a route
the bundled router never exposed, so every call against an `A2AServer` returned
`404`. It now sends a JSON-RPC 2.0 request to `{endpoint}/a2a` (signing is
unchanged) and maps a JSON-RPC `error` onto a failed `A2AResponse`.

**What can break:** nothing that worked, since the old route did not exist on
this package's server. A third-party peer that implemented `/a2a/invoke`
must serve JSON-RPC at `/a2a` instead.

### `ParallelToolExecutor` runs the full enforcement chokepoint

The executor re-implemented three of the chokepoint's controls (contract,
autonomy approval, tool-call budget) and skipped the rest. It now calls
`enforce_tool_invocation`, so plugin capability checks, the tool rate limit,
veto-capable `pre` hooks and the audit trail apply to parallel calls too. A
denied call is still skipped with a failed `ToolResult`, never raised.

**What can break:** a `pre` hook registered for a tool that used to be ignored
in a parallel run now vetoes it.

### Tool pre-hooks run before the approval gate, and their return value counts

`enforce_tool_invocation` ran the tool pre-hooks last, after the approval,
budget and rate-limit gates. It now runs them right after the contract and
plugin-capability checks: contract → plugin capability → pre-hooks →
redaction → approval → budget → rate limit → audit. A policy decides before a
person is asked, and the reviewer approves the arguments that will run.

A pre-hook's return value used to be ignored. It is now read: `None` allows,
`RequireApproval` and `RedactArgs` (or a list or tuple of them) are
obligations the chokepoint applies, and any other value refuses the call. The
whole contract is in
[Orchestration › Tool hooks](../core-modules/orchestration.md#tool-hooks-hookspy).

**What can break:**

- A pre-hook that returns something other than `None` (a `bool`, a `dict`)
  now blocks every call it matches, with `ToolHookDenied` and the rule
  `hook.invalid_return`. Return `None` to allow.
- A pre-hook now also runs for calls that a later gate refuses. A hook that
  counts or logs "about to run" sees calls that never ran because a reviewer
  denied them or a budget was exhausted. Observe finished calls in a `post`
  hook.
- A hand-written registry placed at `context["tool_hooks"]` must return
  `None` or a `PreHookOutcome` from `dispatch_pre`; another value refuses the
  call. A `dispatch_pre(event)` that does not take `args` keeps working.
- `enforce_tool_invocation` returns the arguments to execute with when a
  pre-hook had personal data masked in them, and `None` otherwise. A caller
  that runs the tool itself passes `accepts_rewrite=True` and executes with
  the returned value. Without it, a hook that asks for a redaction refuses
  the call on that path.
- The argument preview on a pending approval (`args_preview`) is masked with
  the stricter pass of the tool-hook views: a value under a credential-named
  key is blanked, URL userinfo and cookie headers are masked. A reviewer UI
  that showed such a value in clear now shows `[REDACTED]`.

Nothing else moves for existing code: `ToolHookEvent` gained `agent_id`,
`run_id`, `args_view`, `result_view`, `args_view_complete` and
`result_view_complete`, all defaulted; `register()` returns a callable that
removes the registration, where it returned `None`; `post` events dispatched
by the core loops now carry `tenant_id`, `args_digest`, `agent_id` and
`run_id`; `ParallelToolExecutor` accepts `agent_id=` and `run_id=`; the
`tool.invoke` / `tool.blocked` audit records gain `hook_rules`,
`approval_required_by_hook`, `redacted_kinds` and `redaction_matches` when a
hook returned an obligation.

### New seams for tool-loop hosts, MCP tool lists and approval reviewers

Four additions, all additive. Nothing that exists changes behaviour: with none
of them used, every call, event, listing and setting behaves as before.

- **`hook_run_scope`.** A host that owns its tool loop binds an ambient
  `run_id` and `agent_id` around its calls (`baselith.core.orchestration.hooks`,
  also `current_hook_scope` and `HookScope`). The tool-hook events of those
  calls carry them when the call has no id of its own. It reaches hook events
  only, never a ledger key, a checkpoint, an approval request or an audit
  record, and it never turns the idempotency ledger on. Outside a scope,
  `agent_id` and `run_id` resolve as they did. See
  [Orchestration › Naming the calls of a host that owns its tool loop](../core-modules/orchestration.md#hook-run-scope).
- **Tool-list reviewers.** `register_tool_list_reviewer`, `ToolListReview`,
  `MCPServerRef` and `review_tool_list` (`baselith.core.mcp`) let a policy
  withhold a tool from an MCP server's listing before anything registers it
  with a model. `MCPClient` gained a defaulted keyword, `server_name`, and
  `MCPConnectionPool` sets it on the clients it registers when they have none.
  The review is read through the new `MCP_TOOL_REVIEW_TIMEOUT_SECONDS`
  (default `2.0`), and only when a reviewer is registered: the core ships none,
  and with none `MCPClient.list_tools()` returns the server's listing untouched.
  See [MCP › Reviewing a server's tool list](../core-modules/mcp.md#tool-list-review).
- **`list_pending_approvals`.** A read API beside `record_approval_decision`
  (`baselith.core.orchestration.checkpoint_approvals`), returning
  `PendingApproval` entries, newest first, without the person's prompt. The
  `GET /approvals` route is unchanged. See
  [Orchestration › Listing the pending approvals](../core-modules/orchestration.md#listing-the-pending-approvals-list_pending_approvals).
- **A test that pins the gated executors.** `test_chokepoint_coverage.py`
  holds the set of call sites of `enforce_tool_invocation` and a documented list
  of the executors that do not call it. It changes no executor; the list is
  under [What is not gated](../architecture/agentic-patterns.md#what-is-not-gated).

### Unnamed runs label their hook events, and the new seams are tighter

Additive, with one difference you can observe: the tool-hook events of a run
that nothing named now carry ids. Everything else below applies only to code
that uses the seams of the entry above, or to arguments a redaction could not
see before.

**What now differs.** A typed `Agent` run or a `ReActAgent` run with no
checkpoint, no `run_id` passed to `agent.run` and no host `hook_run_scope`
used to send `run_id=None` (and `agent_id=None`, unless the agent had an
`agent_id` attribute or a contract) on the `pre` and `post` events of every
call. They now carry:

- a generated `run_id` (32 hex characters), one per run, the same on both
  phases of every call of that run. Two runs of one agent get two ids, and each
  member run of a `Crew` (or of a group-chat participant that wraps
  `agent.run`) is a run of its own;
- as `agent_id`, the agent's `name` attribute, when the agent object has a
  non-empty string one and neither it nor an ambient scope names the agent
  otherwise. Neither `Agent` nor `ReActAgent` defines `name`, so an agent
  nobody gave one still has `agent_id=None`.

A hook that read `run_id is None` as "this call is outside any run", for
example to skip a check or to share one bucket of state, now sees an id and
takes the other branch. A checkpoint's `run_id`, a `run_id` passed to
`agent.run` and a host's `hook_run_scope` always win, and nothing is generated
for them. A run started from inside another run's tool call, in the same task
context, takes the outer run's ids. Calls made outside those two entry points (a
`ParallelToolExecutor` on its own, a workflow `TOOL` node, a custom caller of
`enforce_tool_invocation`) still carry `None` unless something names them.

The generated ids reach hook events only. They never become an idempotency-ledger
key, a checkpoint id, an audit-record field or an approval request, and no
result object carries them, so ledgers, resumes and approvals behave exactly
as before. See
[Orchestration › Runs nobody named](../core-modules/orchestration.md#generated-run-identity).

**Other changes**, in the order of the entry above:

- **Tool-list reviewers.** With at least one reviewer registered, a tool name
  listed more than once in one listing is withheld, every copy of it, before the
  first reviewer runs (names compare case-sensitively). The identity of an HTTP
  server carries no credential in its path: a segment is kept only when it is a
  plain word or a short version, and every other one is a digest (the rule, and
  what differs for an identity computed before it, are in the entry
  "Unclosed comments, MCP identities and URLs in logs" below). With no reviewer
  registered nothing changes. Rules:
  [MCP › Server identity](../core-modules/mcp.md#server-identity).
- **`RedactArgs` gained `require_match`**, keyword-only, default `False`. With
  `True`, a redaction that masked nothing of its kinds refuses the call instead
  of letting it run unchanged.
- **A redaction no longer misses obfuscated data.** A string argument that
  NFKC normalisation or invisible-character stripping changes, and that holds a
  requested kind only in its normalised form (an IBAN with a zero-width space,
  fullwidth digits), reached the tool unmasked before. It is now replaced whole
  by `[KIND_REDACTED]`, and counts as one in `redaction_matches`. An argument
  that normalisation does not change is masked in place as before. See
  [Orchestration › Obfuscated values](../core-modules/orchestration.md#redaction-obfuscated-values).
- **An IBAN in groups of four is masked whole.** The `iban` pattern matched
  only the compact form, so `DE89 3704 0044 0532 0130 00` lost its middle to the
  card pattern and came out as `DE89 [CREDIT_CARD_REDACTED] 00`. It now matches
  both forms, is listed before `credit_card`, and a hook redaction applies its
  kinds in the order of the PII table. Text the card pattern used to mask first
  and a pattern listed after it no longer sees is now reported under `iban`.
  See [Orchestration › The order kinds are applied in](../core-modules/orchestration.md#redaction-kind-order).
- **`record_approval_decision`** gained four defaulted keywords,
  `expected_tool`, `expected_digest`, `allow_overwrite` and `reason_out`, and
  `baselith.core.orchestration.checkpoint_approvals` the three reason constants
  `DECISION_NO_PENDING`, `DECISION_MISMATCH` and `DECISION_ALREADY_DECIDED`.
  Left at their defaults the call records into any pending request, replaces an
  existing decision and raises on a store conflict at once, as it did. See
  [Orchestration › Binding a decision to the request the reviewer saw](../core-modules/orchestration.md#binding-a-decision).

### Unclosed comments, MCP identities and URLs in logs

Three behaviours change and none has a setting. Two alter what a function
returns, the third what is written to a log.

**What now differs.**

- **`IndirectInjectionScanner.sanitize()` after an unclosed `<!--`.** The
  comment now runs to the end of the text, as a browser reads it, so
  `sanitize()` removes everything from a stray `<!--` on. It used to leave the
  text after the marker in place. `scan()` takes that tail as the body of a
  comment and reports `html_comment` when it reads as an instruction; it
  reported nothing. A text whose comments are all closed gives the result it
  gave. `scan_external_content` sanitizes only content the scan flagged, so a
  page with a stray `<!--` and nothing else suspicious still comes back whole,
  and a flagged page cut off inside a comment comes back shortened at it. Code
  that stores the sanitized text of truncated pages now stores less of it.
- **The comment, markdown-link and secret-assignment scans are linear.** The
  scanner's HTML-comment and exfiltrating-link scans and the code reviewer's
  secret-assignment pattern no longer backtrack. They find the same matches,
  apart from the unclosed comment above; a 64 KB hostile text that took them
  seconds (more than 20 s for the link scan) takes milliseconds. See
  [Guardrails › Linear-time scans](../core-modules/guardrails.md#linear-time-scans).
- **The log field `url=` is `server=`.** The `mcp_client_connected` record of an
  HTTP client carried `url=<the URL as given>` and now carries
  `server=<identity>`; the URL is never logged. A log query, dashboard or alert
  that reads `url` on that event has to read `server`. The `command` of the
  `mcp_client_connecting` record has the URLs inside its arguments masked, and
  the "OAuth endpoint must use https" error quotes the endpoint's identity
  instead of the URL cut at 120 characters.
- **`httpx` and `httpcore` log records are masked.** `configure_logging()`
  mounts a filter on those loggers, so a line such as
  `HTTP Request: POST https://host/s/<token>/mcp?token=<value>` is written with
  the URL masked: userinfo removed, each path segment that is not a plain word
  or a short number a `<h:...>` digest, credential-like query values
  `[REDACTED]`, the fragment dropped. Scheme, host and port are kept. A search
  of the logs for a request URL by a path segment or a query value no longer
  finds it. See
  [Observability › URL masking](../core-modules/observability-module.md#url-masking).

Rules and examples:
[MCP › Server identity](../core-modules/mcp.md#server-identity).

### Plugin core bounds name the public core release

`min_core_version` / `max_core_version` are compared with `CORE_VERSION`
(`baselith/core/_core_version.py`) by the plugin loader, `baselith plugin add`, the plugin
update checker and the upgrade checklist — no longer with `baselith.core._version`. In the
core project the two numbers are equal, so nothing changes there. A downstream
distribution that versions its own `baselith/core/_version.py` independently must restate
its plugins' bounds as public core releases: a floor written in the
distribution's own numbering (`1.0.0` against a public `0.42.1`) now refuses the
plugin. The upgrade checklist's plugin check, previously reported as not
computed in a distribution, now runs there. `plugin_compatibility()` lost its
`framework_version`, `core_version` and `distribution` parameters.

### `POST /chat/stream` is real Server-Sent Events

It answers `text/event-stream` with one `data:` frame per model chunk, an
`event: error` frame on a mid-stream failure, and a terminal `event: done`
carrying `data: [DONE]`. It previously answered `text/plain` with the tokens
concatenated.

**What can break:** a client that read raw chunks now sees a `data:` prefix on every line.
Read *lines*, strip the field prefix and stop at `event: done`. Both first-party
SDKs and the operator console decode the framing for you; the Python and
TypeScript SDKs raise/throw `ChatStreamError` on `event: error` rather than
yielding it as text.

The stream is now also bounded by `CHAT_STREAM_TIMEOUT_SECONDS` (default
`300.0`) and stops as soon as the client disconnects, which releases the upstream
LLM call instead of leaving it running.

See [REST API › `POST /chat/stream`](../api/rest.md#post-chatstream-sse-streaming).

### SSE streams carry ids, heartbeats and a JSON error payload

`POST /chat/stream` and `GET /runs/{run_id}/events` now prefix every event
with an `id:` line and send a `: keepalive` comment every
`SSE_HEARTBEAT_SECONDS` (default `15`) of silence; the run feed also stops as
soon as the client disconnects. The chat stream's `event: error` data is now
JSON — `{"code": "stream_failed", "detail": "stream failed", "request_id": "…"}`
— instead of the bare text `stream failed`.

**What can break:** a hand-written SSE parser that treats every line as data,
or matches `data: stream failed` literally. Ignore lines starting with `:` and
unknown fields (`id:`), and read the error payload as JSON. Both SDKs (which
now expose the error's `code` and `request_id`) and the operator console
already do.

### Every API router is versioned; the unprefixed paths are deprecated

`/compliance`, `/approvals`, `/runs`, `/webhooks`, `/privacy`, `/prompts`,
`/agent` and `/api/plugins` are now also served under `/v1`, like `/chat`,
`/index`, `/reindex` and `/feedback` already were. The unprefixed copies keep
working but are `deprecated` in OpenAPI and answer with
`Deprecation: @1791072000` and `Link: </v1/…>; rel="successor-version"`.
`POST /agent/async` returns a `/v1` `status_url` and a `Location` header.
Probes, `/metrics`, `/status` and `/admin/*` are unchanged.
**Action:** move clients to `/v1/...` (the SDKs already use it). See
[REST API › API Versioning](../api/rest.md#api-versioning).

### The WebSocket chat channel is served at `/v1/chat/ws`

`/v1/chat/ws` is now the canonical path; `/chat/ws` keeps working but is
deprecated. A WebSocket handshake carries no `Deprecation` header a client
reliably sees, so the deprecation is announced in the docs only.
**Action:** point WebSocket clients at `/v1/chat/ws`. A reverse proxy that
matched `/chat/ws` exactly for its Upgrade handling must match the `/v1` path
too (the shipped nginx config routes both through `location /`).

### API responses are typed in OpenAPI

Chat, feedback, async runs, indexing, prompts, privacy, tenants, approvals,
runs and webhooks now declare response models, and their error statuses are
documented as `ProblemDetails` (`application/problem+json`). The JSON bodies
on the wire are unchanged. **Action:** none for HTTP clients; a client
generated from the OpenAPI document gets typed response classes instead of
untyped maps once regenerated.

### `POST /reindex` and `POST /admin/reindex` answer `202`

Reindexing now runs in the background: the response is `202` with
`{"status": "scheduled", "mode": "incremental", "status_url": "/v1/index/status"}`
and a `Location` header, instead of `200` with `new_files_indexed` after the
whole pass. **Action:** poll `status_url` until `running` is `false`; the count
is `last_new_documents`. `POST /index/bootstrap` likewise answers `202` with a
`status_url`.

### List endpoints are cursor-paginated

The compliance, webhooks, prompts, approvals and run-history list endpoints
accept `limit` (`1..200`, default `50`) and `cursor`, and answer `next_cursor`
and `has_more` beside the existing list key; `count` is the size of the page.
**What can break:** a client that expected the whole collection in one body —
it now gets the first 50 items; follow `next_cursor`. A `limit` above 200 on
`GET /webhooks/deliveries` is now a `422` instead of being clamped. See
[REST API › Pagination](../api/rest.md#pagination).

### Middleware refusals are problem documents; payloads are bounded

The `429` budget breach, the plugin-activation `503`, the CSRF `403` and the
idempotency `400`/`409`/`422` are now `application/problem+json` with a
stable `code` and `request_id`, instead of `{"detail": ...}` /
`{"error", "message"}`; a budget breach no longer echoes the configured
thresholds. Identifiers (`conversation_id`, `kb_label`, `tenant_id`, tenant
`id`) are capped at 128 characters, and webhook, compliance and prompt payloads
carry explicit length / item-count bounds — oversized input is a `422`.

### A2A: `/.well-known/agent-card.json` is the canonical discovery path

`/.well-known/agent.json` remains a served alias with an identical body, so
nothing breaks — but point new peers at the 0.3.0 path. The card also gained
`preferredTransport`, `securitySchemes` and `security`, and **no longer emits**
the non-spec `protocols` member (the field and its `from_dict` reading stay for
backward compatibility).

The push-notification methods were renamed to
`tasks/pushNotificationConfig/{set,get,list,delete}`; the 0.2 spellings
`tasks/pushNotification/{set,get}` are answered identically and logged as
deprecated. `TaskState` gained `auth-required` and `unknown`, both non-terminal —
deserializing a peer's task in either state no longer raises.

See [A2A Protocol](../core-modules/a2a.md).

### MCP `SessionStore` methods are async

`create`, `touch` and `terminate` are coroutines on both `SessionStore` and the
new `RedisSessionStore`; they must be awaited. The class keeps its name and its
`baselith.core.mcp.http_transport` import path. Sessions are now Redis-backed
automatically when the deployment declares `CACHE_BACKEND=redis`, which makes
them shared across replicas.

MCP capability advertisement is now gated on the negotiated protocol era: the
legacy `initialize` handshake no longer promises `listChanged` or the tasks
extension, and the modern `server/discover` no longer advertises `logging`.

See [MCP › Session storage](../core-modules/mcp.md#session-storage).

### `estimate_cost` renamed its first two parameters

`baselith.core.models.pricing.estimate_cost(model_id, input_tokens, output_tokens, ...)` —
they were `prompt_tokens` / `completion_tokens`. **Positional callers are
unaffected; keyword callers are not.** `ModelPrice.estimate` keeps the older
names.

The function also gained `cache_read_tokens`, `cache_write_tokens` and `batch`,
matching the `Usage` fields the LLM service layer produces.

See [Domain Models › Pricing](../core-modules/models.md#pricing).

### The typed `Agent` can raise two new exceptions

`Agent.run()` may now raise `BudgetExceededError` (an ambient `LoopBudget` cap
was hit — fail-closed) and `ApprovalPendingError` (a tool needs a human decision
and the run pauses durably; only reachable when the agent was given an
`autonomy_policy`). Callers that previously handled only
`AgentOutputValidationError` and `RuntimeError` should widen.

See [Agent API › What `run()` raises](../core-modules/agent.md#what-run-raises).

### Secrets: `env` and `file` cannot be re-registered

`SECRETS_BACKEND` now also resolves providers published in the
`baselith.secrets_providers` entry-point group, so installing a provider package
is enough. In return, `register_secrets_provider("env", ...)` and
`register_secrets_provider("file", ...)` raise `ValueError`, and a registered
factory that returns something other than a `SecretsProvider` raises
`TypeError` on first use. Resolution never falls back to `env`.

See [Security](../core-modules/security.md).

### A broken agent stream raises `StreamInterruptedError`

`Agent.run_events` streams text token by token where the provider supports it
(`LLM_STREAM_AGENT_TEXT=false` restores one chunk per model turn). A stream
that breaks **after** text has reached the caller raises
`StreamInterruptedError` (`baselith.core.services.llm.exceptions`) instead of
failing over and replaying the turn, which would have sent the same text twice.
Catch it where you consume the event stream.

### Fewer exceptions are swallowed

Every silent `except Exception: pass` in the framework is gone. Most now log;
some catch only the errors the code can actually meet, so an unexpected error
that 0.x hid now propagates. `DistributedLock.release()` re-raises a
`CancelledError` it used to swallow, after deleting the lock key.

### The `baselithbot` plugin is no longer bundled

It was removed from the `baselith-core` distribution. A deployment that enabled
it in its plugin configuration must remove the entry.

### The compliance governance artefacts were removed from baselith-core in 1.7

Announced in 1.6, removed in 1.7. These pieces of `baselith.core.compliance`
**are gone from `baselith-core`, and no replacement is shipped in this package**:

- Annex IV technical documentation, the Art. 9 risk file, Art. 13 instructions
  for use and the Art. 27 FRIA;
- the GDPR Art. 30 ROPA and Art. 35/36 DPIA;
- Art. 72 post-market monitoring and the review sweep over these records, with
  the services built for them;
- the seven durable stores of those records in
  `baselith.core.compliance.persistence`: `SQLiteTechnicalDocumentationStore`,
  `SQLiteFriaStore`, `SQLiteRopaStore`, `SQLitePostMarketStore`,
  `SQLiteRiskManagementStore`, `SQLiteInstructionsStore` and `SQLiteDpiaStore`;
- the SOC 2 engine, the whole `baselith.core.compliance.soc2` package: scopes,
  controls, evidence, readiness, the criteria catalogue, the starter controls,
  the auditor's package and its stores.

**What changes for your code:**

- The package no longer exports 44 names: `AnnexIVSection`, `ComplianceReviewScheduler`, `DataProtectionImpactAssessment`, `DpiaRisk`, `DpiaService`, `DpiaTrigger`, `FriaRisk`, `FriaService`, `FundamentalRightsImpactAssessment`, `HarmCategory`, `IdentifiedRisk`, `InMemoryPostMarketStore`, `InstructionsForUse`, `InstructionsService`, `InternationalTransfer`, `LawfulBasis`, `MonitoringMetric`, `PostMarketMonitoringPlan`, `PostMarketObservation`, `PostMarketService`, `PostMarketStore`, `ProcessingActivity`, `ProcessingRole`, `RiskLikelihood`, `RiskManagementService`, `RiskManagementSystem`, `RiskSeverity`, `RiskTreatment`, `RopaService`, `TechnicalDocumentation`, `TechnicalDocumentationService`, `draft_from_system`, `draft_instructions`, `get_dpia_service`, `get_fria_service`, `get_instructions_service`, `get_post_market_service`, `get_risk_management_service`, `get_ropa_service`, `get_technical_documentation_service`, `reset_artefact_services`, `reset_document_services`, `reset_post_market_service`, `sweep_summary`.
  Reading one raises `AttributeError: <name> was removed from
  baselith.core.compliance in 1.7; no replacement is shipped in this package`
  (`from baselith.core.compliance import <name>` reports it as an `ImportError`,
  as Python does for any name a package does not define).
- The defining modules are gone: `annex_iv`, `risk_management`, `instructions`,
  `fria`, `ropa`, `dpia`, `post_market`, `post_market_service`, `review_sweep`,
  `documents` and `artefact_services`. Importing one is a plain
  `ModuleNotFoundError`, and so is importing `baselith.core.compliance.soc2` or
  anything below it.
- `baselith.core.compliance.persistence` exports `RecordExistsError`,
  `SQLiteAiSystemStore` and `SQLiteJsonStore` only.
- `baselith.core.api.startup_checks` no longer exports `start_post_market_sweep`
  and `stop_post_market_sweep`, and the application no longer starts a review
  sweep: setting `COMPLIANCE_POST_MARKET_SWEEP_ENABLED` starts nothing.

**What changes on the wire:** seventeen operations under `/compliance` (and the
same under `/v1/compliance`) answer `404`. In the OpenAPI document and the
`sdk/openapi.json` snapshot they are gone.

| Route group | Removed under `/compliance` and `/v1/compliance` |
|---|---|
| Technical documentation | `/documentation`, `/documentation/draft` |
| FRIA | `/fria` |
| ROPA | `/ropa` |
| Post-market monitoring | `/post-market`, `/post-market/{plan_id}/observe`, `/post-market/{plan_id}/review` |
| Risk management | `/risk-management`, `/risk-management/{file_id}`, `/risk-management/{file_id}/review` |
| Instructions for use | `/instructions`, `/instructions/{instructions_id}`, `/instructions/draft`, `/instructions/{instructions_id}/issue` |
| DPIA | `/dpia`, `/dpia/{assessment_id}/complete`, `/dpia/{assessment_id}/prior-consultation` |

The two `/automated-decisions` routes under the same prefix stay: they serve
`baselith.core.privacy.automated_decisions`.

**What changes in the environment:** twelve `COMPLIANCE_*` variables no longer bind
anything. A deployment that still sets them boots as before; the values are
ignored.

```text
COMPLIANCE_FRIA_DB_PATH               (default: unset)
COMPLIANCE_ROPA_DB_PATH               (default: unset)
COMPLIANCE_SOC2_DB_PATH               (default: unset)
COMPLIANCE_PROVIDER_NAME              (default: unset)
COMPLIANCE_PROVIDER_CONTACT           (default: unset)
COMPLIANCE_DPO_CONTACT                (default: unset)
COMPLIANCE_DOCUMENTS_DB_PATH          (default: unset)
COMPLIANCE_RISK_DB_PATH               (default: unset)
COMPLIANCE_INSTRUCTIONS_DB_PATH       (default: unset)
COMPLIANCE_POST_MARKET_DB_PATH        (default: unset)
COMPLIANCE_DPIA_DB_PATH               (default: unset)
COMPLIANCE_POST_MARKET_SWEEP_ENABLED  (default: false)
```

`COMPLIANCE_ENABLED`, `COMPLIANCE_BLOCK_PROHIBITED_PRACTICES` and
`COMPLIANCE_REGISTRY_DB_PATH` keep their meaning.

**What changes in the posture check:** the compliance profiles
(`BASELITH_COMPLIANCE_PROFILE`) ask for the settings of what this package
provides and no longer for the stores or the review sweep of the removed
artefacts. The `gdpr`, `ai-act-high-risk` and `full` profiles drop the five store
paths and `COMPLIANCE_POST_MARKET_SWEEP_ENABLED`; the inventory's
`COMPLIANCE_REGISTRY_DB_PATH` stays required by `ai-act-high-risk` and `full`. A
deployment in strict mode (`BASELITH_COMPLIANCE_PROFILE_STRICT=true`) no longer
has to set variables nothing reads to start, and its report no longer calls the
posture satisfied on the strength of a store this package does not hold. The
obligations of the removed artefacts are not evaluated by a profile. Whatever
provides them can add its own requirements to the same report through
`baselith.core.compliance.register_profile_requirements`; see
[AI Governance & Compliance](../core-modules/compliance.md#adding-requirements-to-a-posture).

**What stays:** the AI-system inventory (the types, Art. 5 screening, Art. 6
classification, the registry and its SQLite store), the deployment-posture check
(`baselith.core.compliance.profile`), the evidence-collector seam in
`baselith.core.compliance.evidence` (`EvidenceDraft`, `EvidenceOutcome`,
`CollectorSpec`, `register_evidence_collector`, `registered_collectors`) and, in
`baselith.core.compliance.persistence`, `RecordExistsError`, `SQLiteJsonStore` and
`SQLiteAiSystemStore`. The collector seam registers no collector of its own: core
ships none. The posture-requirement seam
(`baselith.core.compliance.profile_sources`: `register_profile_requirements`,
`unregister_profile_requirements`, `registered_profile_sources`, and `Requirement`
exported next to them) is new in 1.7 and registers no source of its own either.

**Action:** if your code imports any of the names, modules or stores above,
stop depending on them before you upgrade, and take any client of the removed
routes off them. See [AI Governance & Compliance](../core-modules/compliance.md).

---

## Operations

### Durable runs resume automatically, under a per-run lease

Four changes to checkpointed runs an operator will notice
([Orchestration › Durable checkpointing](../core-modules/orchestration.md#durable-checkpointing-resume)):

- **Auto resume is on for a durable store.**
  `ORCHESTRATOR_CHECKPOINT_RESUME_ON_STARTUP` is now unset by default, which
  starts the recovery loop when the checkpoint backend resolves to `postgres`
  or `sqlite` (it stays off for `memory`). Runs a crash or restart left
  `running` are re-entered — their completed tool steps replay, the rest of the
  loop runs again, including LLM calls. Set it to `false` to keep the previous
  behaviour (only the fail-only stale sweep).
- **A lease, not silence, decides ownership.** Each executing attempt holds
  `owner` + `lease_expires_at` on its checkpoint, renews it on every tool step
  and from a heartbeat (`ORCHESTRATOR_CHECKPOINT_LEASE_SECONDS`, default 60),
  and the sweep resumes a run only once its lease has expired — after a crash,
  about one lease length plus one sweep interval later. A long LLM or tool call
  is no longer mistaken for a dead worker. `ORCHESTRATOR_RECOVERY_RESUME_AFTER_SECONDS`
  now only applies to runs without a lease (in flight across the upgrade).
  On Postgres lease expiry is computed and checked with the database clock
  (`now()` in the SQL), so replica clock skew does not affect ownership;
  SQLite and in-memory stores are single-host and use the process clock.
- **Migration 013** adds the nullable `owner` and `lease_expires_at` columns to
  `agent_checkpoints` (catalog-only, no rewrite). Run it before the new code
  serves traffic; with `DB_SCHEMA_CHECK` at its production default a stale
  schema refuses to start anyway. SQLite checkpoint files are upgraded in place
  on open.
- **Writes are compare-and-swap.** A checkpoint write from a stale copy now
  raises `CheckpointConflictError` instead of overwriting newer state, and the
  run stops with `{"error": true, "checkpoint_conflict": true}`. Calling
  `process(run_id=X)` **without** `resume=True` for an `X` that already exists
  raises it too (it used to overwrite the old run). Code that saved a brand-new
  `Checkpoint(run_id=X)` over an existing run must load it first.
  `POST /approvals/{run_id}/resume` answers **409** while another executor
  holds the run.

Also new: the budget snapshot is saved with every tool step (a crash no longer
resets the caps), the request inputs (strategy, tool names, history,
attachment references; never secrets) are restored on every resume — install
`set_resume_tool_resolver` so a resumed ReAct run can rebuild its tools — and
the boot log warns `checkpoint_backend_not_durable` when
`ORCHESTRATOR_CHECKPOINT_BACKEND=auto` falls back to the in-memory store.

### Retries and redeploys resume runs instead of restarting them

Durability now reaches the entry points and runners that had none
([Orchestration › Composite runners](../core-modules/orchestration.md#composite-runners-child-scopes-and-what-each-one-records)):

- **A shutdown no longer fails in-flight runs.** A run cancelled while the
  process is draining (SIGTERM, a rolling deploy) is saved `running` with a
  `yielded_for_shutdown` marker and its lease released; the next recovery
  sweep on any replica resumes it at once. Only a cancellation outside a drain
  (client disconnect, explicit cancel, timeout) still fails it with
  `cancelled`. Its run-event stream now ends with `interrupted_by_shutdown`.
- **`POST /chat` names its run.** For an authenticated, non-anonymous caller
  the run id is derived from the request's `Idempotency-Key`, scoped to tenant
  and user. A client retrying with the same key resumes the run, or gets the
  recorded answer of one that already completed, instead of starting over; a
  retry while the first attempt still executes answers **409**. A key reused
  for a different query starts a fresh run. Without the header, or from an
  anonymous caller, every request is a fresh run: `X-Request-ID` is never a
  replay key, since the client picks it and responses and logs echo it.
- **An RQ agent-run retry resumes its run.** Every attempt of a job runs under
  `agent_job_run_id(job_id)`, so completed steps replay and the tool ledger
  matches. When the recovery sweep finishes a run whose worker died, the
  TaskTracker and the `agent.completed` / `agent.failed` webhook are updated
  as if the job had finished it — at least once: a later retry of the same job
  reports again. `ChatService.handle_chat_async` takes keyword-only `run_id`
  and `extra_context`; a test double that replaces it must accept them.
- **Crews, group chats, swarms and Tree-of-Thoughts searches record their
  units** under the run's checkpoint — explicit (`Crew.run(checkpoint=...)`,
  `GroupChat.run(..., checkpoint=...)`, `solve(checkpoint=...)`) or the
  ambient one the orchestrator binds while a handler runs. A resumed run skips
  finished tasks, rounds, sub-tasks and LLM calls. Results of those units are
  now persisted, so they must be JSON-serialisable (structured `output_type`
  models are dumped and re-validated). Under a checkpoint, a crew task's agent
  keys its idempotency-ledger entries by `<run_id>/<scope path>`, not the bare
  run id.
- **Workflow AGENT nodes receive `checkpoint=`** when their agent's `run`
  accepts it, so an interrupted crew or agent node resumes inside the node
  rather than re-running it whole.
- **Plugin agents.** Inside a checkpointed run, the coding agent records each
  model answer and sandbox test run, so a resumed run continues from the first
  unfinished step. A browser task is recorded as one step: a finished task
  replays its result without screenshots; an interrupted task that already
  clicked or typed returns a failed "interrupted" result instead of re-running,
  while a read-only one re-runs from scratch. The reasoning-agent flow handler
  records the whole Tree-of-Thoughts search.
- **A2A and MCP tasks no longer poll forever.** A2A tasks left
  `submitted`/`working` by a crash are failed when `tasks/get` or
  `tasks/resubscribe` finds them silent for longer than
  `A2AServer(orphan_timeout_seconds=3600.0)` (`None` restores the old
  behaviour), and `baselith.core.a2a.task_orphans.sweep_orphaned_tasks` does
  the same across a whole in-memory or Postgres store. MCP tasks end `failed`
  when their driver ends without a result or after
  `TaskStore(max_working_seconds=3600.0)` of work. Raise either timeout above
  your longest legitimate background job. MCP task handles now survive a
  restart with a Postgres task store (below).

### Model turns, streams, subgraphs and colony auctions are recorded too

The units the previous change left re-running on resume are now steps of the
run's checkpoint
([Orchestration › Composite runners](../core-modules/orchestration.md#composite-runners-child-scopes-and-what-each-one-records)):

- **Every model turn of a checkpointed `Agent.run`** (an `llm_turn` step:
  the full response, tool-call requests and thinking blocks included). A
  resumed agent no longer calls the model for the turns it already had: it
  continues from the first unrecorded turn, so a crash after nine turns of a
  ten-turn run costs one model call, not ten. A replayed turn charges no cost
  or tokens to the budget but still counts as an iteration. Under a
  checkpoint a run's step count grows by one per turn, and each turn's
  response is persisted (JSON) in the checkpoint row. A resumed run whose
  agent changed its model, system prompt, tools or output schema runs afresh.
- **Streams are checkpointed runs.** With a checkpoint store,
  `process_stream` creates (or with `resume=True` claims) a checkpoint, binds
  it for the handler and records the delivered answer when the stream
  completes; a disconnected stream is recorded `failed`/`cancelled` (a drained
  one `running`, yielded). `POST /chat/stream` names the run from an
  authenticated caller's `Idempotency-Key` like `POST /chat`: a retry replays
  a completed answer — honouring `Last-Event-ID`, which used to be ignored —
  or resumes an interrupted run behind a new `event: reset` frame, and answers
  **409** while the first attempt still streams. A client that sends
  `Last-Event-ID` must handle `event: reset` (discard its partial text). A
  streamed run now costs the same checkpoint writes as a non-streamed one (one
  at the start, overlapped with memory recall, one at completion), and the
  recovery sweep finishes a crashed stream through `process()`.
  `ChatService.handle_chat_stream_async` takes a keyword-only `run_id`, and
  `Orchestrator.process_stream` takes `run_id` and `resume`.
- **SUBGRAPH nodes resume inside.** The nested workflow runs under the node
  visit's scope, so its finished inner nodes replay; the nested definition is
  pinned under `workflow_version@<scope path>` in the run's `plugin_data`.
- **Colony auctions are recorded.** Under an ambient checkpoint (a
  `ColonyNodeAdapter` workflow node), `Colony.execute_batch` records each
  task's bids, winner and result: a resumed batch reinstates the recorded
  winner instead of re-auctioning and never re-executes a finished task. The
  batch body moved to `baselith/core/swarm/colony_batch.py`; results must be
  JSON-serialisable under a checkpoint.

A browser task interrupted after it clicked or typed still returns a failed
"interrupted" result instead of resuming — the live page cannot be rebuilt
([Agents › BrowserAgent](../core-modules/agents.md#durability-in-a-checkpointed-run)).

### MCP task handles survive a restart

`MCP_TASK_STORE_BACKEND` (default `auto` = `postgres` when `POSTGRES_ENABLED`,
else `memory`) writes every `io.modelcontextprotocol/tasks` status transition
to the new `mcp_tasks` table (migration `015_mcp_tasks`; run migrations before
deploying). After a restart, or on another replica, `tasks/get` returns the
stored status and result instead of `Unknown task`. A task that was still
`working`/`input_required` when its process died is failed with
`Task orphaned: its worker ended without a result.` once its 60 s lease
lapses; the work itself is not re-run. `tasks/update` and `tasks/cancel` on a
task still running on another instance now answer `-32602` ("running on
another server instance"), so route a session's follow-ups to the instance
that created its tasks. Set `MCP_TASK_STORE_BACKEND=memory` to keep the
previous process-local behaviour.

### Production refuses to start on a stale schema (`DB_SCHEMA_CHECK`)

With `APP_ENV=production` and `DB_SCHEMA_CHECK` unset, startup now **aborts**
when the database's Alembic revision is behind the packaged head (it used to
log an error and serve). The Helm pre-upgrade migration Job and the Docker
entrypoint migrate first, so they are unaffected. A deployment that rolls out
first and migrates out of band afterwards must set `DB_SCHEMA_CHECK=warn`
**before** upgrading. A database *ahead* of the head (a rollback) only warns.
See [DB › Schema revision check](../core-modules/db.md#schema-revision-check-at-startup-db_schema_check).

### Longer Helm grace period; readiness fails while draining

`terminationGracePeriodSeconds` goes from 45 to **80** (preStop 5 s + HTTP drain
30 s + a 40 s teardown budget + 5 s margin), so a rollout that waits on old pods
takes up to 35 s longer per pod. An override below 80 cuts the teardown short:
usage sinks, the audit flush, telemetry and the connection pools no longer get
their reserved time. `/health/ready` answers `503 {"status": "draining"}` as soon
as shutdown starts. See [Runtime tuning](runtime-tuning.md).

### `queue worker --concurrency` above 1 runs a supervisor

`baselith queue worker --concurrency N` (N > 1) now runs a supervisor process that
forwards `SIGTERM` to its N children, restarts a child that crashes (with
backoff) and kills stragglers after the stop timeout. Children run in their own
process group, so a terminal `Ctrl-C` reaches them once, through the supervisor.

### PostgreSQL connections carry connect and keepalive deadlines

Every connection string now gets `connect_timeout`, TCP keepalives and
`tcp_user_timeout` (`DB_CONNECT_TIMEOUT`, `DB_TCP_*`), unless the DSN already
sets them. A failover is noticed in about a minute instead of the OS default of
up to fifteen. Set a value to `0` to hand it back to libpq and the OS.

### `EvaluationService` samples instead of judging every flow

With `EVAL_ENABLED=true`, the `EvaluationService` used to send **every**
successful flow to the LLM judge. It now evaluates a deterministic sample
(`EVAL_ONLINE_SAMPLE_RATE`, default `0.05`) with cheap deterministic checks,
and the judge is opt-in on top: `EVAL_ONLINE_JUDGE_RATE` defaults to `0.0`, so
no `EVALUATION_COMPLETED` is emitted until it is raised. A deployment whose
`OptimizationLoop` or learning subsystems relied on judging every flow sets
`EVAL_ONLINE_SAMPLE_RATE=1.0` and `EVAL_ONLINE_JUDGE_RATE=1.0` to keep the old
behaviour. The service is also started at boot only when `EVAL_ONLINE_ENABLED`
is on as well (or a plugin requires the `evaluation` resource, as before).

`FLOW_COMPLETED` is now emitted **after** the output guard: its `response` is
the guarded text the user received (PII redacted), not the handler's raw
answer, and streamed answers emit it too (`streamed: true`). See
[Evaluation › Online evaluation](../core-modules/evaluation.md#online-evaluation).

### The online quality monitor is fleet-wide under Redis

With `CACHE_BACKEND=redis`, online evaluation's quality monitor now aggregates
every worker's sampled traffic through Redis, and one elected worker announces
each transition: `EVALUATION_DEGRADED` / `EVALUATION_RECOVERED` arrive **once
per fleet** instead of once per worker that crossed the line, on the event bus
of the elected worker only. Their payload gains `state` and `scope`
(`fleet` / `worker`), and both are also delivered as the `evaluation.degraded` /
`evaluation.recovered` webhooks to the endpoints of `EVAL_ONLINE_WEBHOOK_TENANT`
(default `default`) when `WEBHOOKS_ENABLED` is on. `GET
/v1/evaluation/online/summary` reports the fleet's windows and says so in a new
`scope` field. Set `EVAL_ONLINE_FLEET=false` to keep the per-worker monitor;
without Redis as the cache backend nothing changes. See
[Evaluation › Fleet-wide monitoring](../core-modules/evaluation.md#fleet-monitoring).

### Metrics and spans follow the OpenTelemetry GenAI conventions

- The Prometheus label `gen_ai_system` on the `gen_ai_client_*` metrics is
  renamed **in place** to `gen_ai_provider_name`. Dashboards and alerts that
  filter or group on the old label return nothing until rewritten; a
  `label_replace` bridge is in
  [Observability › GenAI semantic conventions](../core-modules/observability-module.md#genai-semantic-conventions-genai_semconvpy).
- Spans carry `gen_ai.provider.name` (`gen_ai.system` is still emitted for one
  deprecation window), and report `aws.bedrock` / `gcp.vertex_ai` when Claude is
  served through those backends.
- Span `gen_ai.usage.input_tokens` now **includes** cached tokens, as the spec
  requires; cost accounting is unchanged.
- `gen_ai.response.finish_reason` (string) is replaced by
  `gen_ai.response.finish_reasons` (array).

---

## Configuration

### String-collection settings accept CSV, and split on a literal comma

The settings that hold a collection **of strings** — `ALLOW_ORIGINS`,
`TRUSTED_HOSTS`, `API_KEYS_*`, `OIDC_ROLE_MAP`,
`METRICS_TENANT_LABEL_ALLOWLIST` and the rest — now carry
`Annotated[..., NoDecode]` plus a `mode="before"` validator, so a plain
comma-separated value works and a **blank** value is an empty collection rather
than a `SettingsError` out of the whole settings class. Previously both raised,
which meant copying `.env.example` verbatim could break a subsystem by leaving a
key empty.

The parser (`baselith.core.config._collections.csv_list`) splits on a **literal comma**. A
value that legitimately contains one — a credential, an algorithm token, a
description — cannot be expressed in the CSV form. Both forms are accepted, so
use the JSON one there:

```bash
# Wrong: split into two useless entries
SOME_KEYS=abc,def-with,comma

# Right
SOME_KEYS=["abc", "def-with,comma"]
```

!!! warning "Nested-object settings are still JSON-only"
    Three settings hold a mapping of *objects*, not strings, and have no
    `csv_list` validator — pydantic-settings JSON-decodes them exactly as before,
    and a non-JSON value still raises `SettingsError` out of the whole class:

    | Setting | Shape |
    |---|---|
    | `MCP_SERVERS` | `dict[str, MCPServerSpec]` (`baselith/core/config/mcp.py`) |
    | `PLUGIN_PLUGIN_CONFIGS` | `dict[str, dict[str, Any]]` (`baselith/core/config/plugins.py`) |
    | `WORLD_MODEL_RISK_WEIGHTS` | `dict[str, float]` (`baselith/core/config/world_model.py`) |

    `MCP_SERVERS=weather` fails; `MCP_SERVERS='{"weather": {...}}'` is the only
    accepted form. There is no CSV spelling for a nested object, so this is a
    documented limit rather than a gap to close.

See [Configuration › Collection settings](../core-modules/config.md#collection-settings).

### Exact Claude token counting is opt-in

`BASELITH_EXACT_TOKEN_COUNTING` (default off) enables
`anthropic.messages.count_tokens` for `claude*` models. An `ANTHROPIC_API_KEY`
alone does **not** enable it: a key is present in most production deployments
already, and this call is a blocking network request.

It only ever runs from `estimate_tokens_async`, off the event loop via
`asyncio.to_thread`. The synchronous `estimate_tokens()` never makes the call
regardless of the setting — several call sites invoke it once per streamed delta.
`count_tokens_exact_available()` reports whether the setting, the SDK and the key
are all present.
The key is resolved through `LLMConfig.anthropic_api_key`, so
`LLM_ANTHROPIC_API_KEY` works as well as the bare `ANTHROPIC_API_KEY`, and a
blank value counts as unset.

### Other new switches worth knowing

| Variable | Default | Effect |
|---|---|---|
| `BASELITH_DISABLE_PLUGIN_ENTRY_POINTS` | `false` | Ignore installed distributions advertising the `baselith.plugins` entry-point group, considering only the `plugins/` directory. |
| `BASELITH_PLUGIN_TASK_CANCEL_TIMEOUT` | `10` | Seconds teardown waits for a plugin's cancelled background tasks. `0` means cancel and do not wait. |
| `MCP_TOOL_CALL_TIMEOUT_SECONDS` | `60.0` | Server-side deadline on one `tools/call`. `0` disables. |
| `MCP_MAX_TOOL_RESULT_BYTES` | `1048576` | Cap on a serialized tool result; over it, text collapses into a truncated block and `structuredContent` is dropped. `0` disables. |
| `MCP_TOOL_REVIEW_TIMEOUT_SECONDS` | `2.0` | Budget of each MCP tool-list reviewer per listing, in seconds (greater than `0`). Read only when a reviewer is registered; the core registers none. |
| `AUDIT_CHAIN_HMAC_KEY` | unset | Keys the audit chain digest (HMAC-SHA256 instead of plain SHA-256). |
| `ORCHESTRATOR_HITL_CALLBACK_THREADS` | `8` | Width of the dedicated pool blocking human-in-the-loop callbacks run on. |

The full generated table is in
[Configuration Reference](../getting-started/configuration.md).
