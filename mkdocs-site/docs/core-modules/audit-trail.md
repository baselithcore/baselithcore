---
title: Audit Trail
description: Durable, hash-chained audit records for AI Act Art. 12/19, NIS2 and GDPR accountability
---

The framework has always emitted `AUDIT | …` log lines. Those are *telemetry*:
they reach stdout, then whatever the operator's log pipeline decides. Several
regimes need something stronger — records that **survive**, stay **queryable**,
and can be shown to be **unaltered**:

| Obligation | What it demands |
| ---------- | --------------- |
| **EU AI Act Art. 12** | Automatic recording of events over the system's lifetime |
| **EU AI Act Art. 19** | The provider keeps those logs for **≥ 6 months** |
| **EU AI Act Art. 26(6)** | The deployer keeps them for **≥ 6 months** too |
| **NIS2 Art. 21(2)(b)** | An evidence trail behind each incident filing |
| **GDPR Art. 5(2)** | Accountability — being able to *demonstrate* compliance |

`baselith/core/observability/audit*.py` turns the existing log lines into retained
records. It is **opt-in** (`AUDIT_ENABLED`, default off) and **additive**: with
the flag unset the historical logger-only behaviour is byte-for-byte unchanged.

## Layout

| Module | Role |
| ------ | ---- |
| [`audit.py`](https://github.com/baselithcore/baselithcore) | Event model (`AuditEvent`, `AuditEventType`), sink protocol, fan-out `AuditLogger`, `audit_emit()` |
| `audit_chain.py` | `SQLiteAuditSink` — append-only, hash-chained, queryable, purgeable |
| `audit_writer.py` | `GroupCommitWriter` — the single writer that commits queued events in batches (see [Group commit](#group-commit)) |
| `audit_chain_retention.py` | `purge_older_than`, mixed into `SQLiteAuditSink` (split out for the module size cap) |
| `_audit_models.py` | `ChainVerification`, `AuditQuery` and the internal row type — re-exported from `audit_chain.py`, so the public import path is unchanged |
| `audit_checkpoint.py` | The keyed truncation checkpoint in a second file, and the lock order around it |
| `audit_verify.py` | The chain walk, the comparison with the checkpoint, and the single-flight, cached verification |
| `audit_purge.py` | The authenticated receipt a retention purge writes with its `DELETE`, which tells a purge whose checkpoint update was lost from the oldest records being deleted by hand |
| `audit_digest.py` | `compute_entry_hash`, `coerce_chain_key`, `AuditChainKeyError`, `require_chain_key_from_env` — re-exported from `audit_chain.py`, so the public import path is unchanged |
| `audit_setup.py` | Builds the logger from config; owns the retention sweep |
| `baselith/core/config/audit.py` | `AuditConfig` / `get_audit_config()` |

## Configuration

| Env var | Default | Purpose |
| ------- | ------- | ------- |
| `AUDIT_ENABLED` | `false` | Master switch for the durable trail |
| `AUDIT_LOG_SINK_ENABLED` | `true` | Keep mirroring events to the structured logger |
| `AUDIT_FILE_PATH` | `None` | Append events as JSON lines to this file |
| `AUDIT_DB_PATH` | `None` | SQLite path for the durable, hash-chained sink |
| `AUDIT_HASH_CHAIN` | `true` | Link each record to its predecessor (tamper evidence) |
| `AUDIT_CHAIN_HMAC_KEY` | `None` | Secret keying the chain digest (HMAC-SHA256). Unset falls back to a plain SHA-256 chain — see [Tamper evidence](#tamper-evidence). Held as `SecretStr`; a blank or whitespace value is normalised to "no key". |
| `AUDIT_CHAIN_REQUIRE_KEY` | `false` | Refuse to start the durable sink without that key, instead of silently downgrading to an unkeyed chain. |
| `AUDIT_RETENTION_DAYS` | `180` | Retention horizon; `0` keeps records forever |
| `AUDIT_MAX_DETAIL_CHARS` | `2000` | Cap on caller-supplied `details` per record |
| `AUDIT_BATCH_SIZE` | `64` | Most events committed in one transaction ([Group commit](#group-commit)); `1` is a transaction per event |
| `AUDIT_BATCH_LINGER_MS` | `0` | How long the writer waits for a batch to fill; `0` never delays an event |
| `AUDIT_QUEUE_SIZE` | `10000` | Events waiting for the writer; when full, callers wait for room (back-pressure) |

The 180-day default *is* the AI Act Art. 19 / Art. 26(6) six-month floor.
Configuring less is allowed (not every deployment is in AI Act scope) but is
warned about at startup:

```text
AUDIT_RETENTION_DAYS=30 is below the EU AI Act Art. 19/26(6) six-month floor
(180 days); logs will be purged before the statutory minimum.
```

## What gets recorded

Wiring is in place at the compliance-relevant call sites — each keeps its
original log line *and* emits a structured event:

| Event type | Source |
| ---------- | ------ |
| `auth.failed` | `baselith/core/middleware/security.py` — unauthorized / forbidden. Budgeted per source, separately for no credential, a credential that did not verify and a `403` (which is per credential, not per shared role principal), plus a ceiling across sources: past a budget a burst is one `unauthorized_suppressed` / `invalid_credential_suppressed` / `forbidden_suppressed` summary row per window (`details.suppressed`), see [Middleware › Audit rows are budgeted](middleware.md#audit-rows-are-budgeted) |
| `plugin.load` | `baselith/core/plugins/loader.py` — a plugin finished `initialize()` (`resource` is `plugin:<name>`, `details` carry its version and directory) |
| `plugin.unload` | `baselith/core/plugins/registry.py` — `unregister()` removed a plugin and ran its `shutdown()` |
| `privacy.export` / `privacy.erase` / `privacy.rectify` / `privacy.restrict` / `privacy.object` / `privacy.retention` | `baselith/core/privacy/service.py` — one event per data-subject request (`resource` is the subject id; `action` is `export`, `erase`, `rectify`, `restrict`/`release`, `object` or `retention_sweep`) |
| `privacy.consent` | `baselith/core/privacy/consent.py` — `action="grant"` on `ConsentService.grant`, `action="withdraw"` on `withdraw` (`details.purpose` names the processing purpose) |
| `transparency.mark` | `baselith/core/transparency/service.py` |
| `incident.open` / `incident.milestone` / `incident.close` | `baselith/core/incidents/service.py` |
| `tool.invoke` / `tool.blocked` | `baselith/core/orchestration/tool_audit.py` — one per tool call, written when the call ends, whoever made it: an agent, a workflow node, an MCP client, a browser task |
| `tool.hook_grant` | `baselith/core/orchestration/hook_grant_cache.py` — the first time a tool-hook registry resolves whether a plugin's hooks may read argument and result views, and each time the answer changes. A system event: `user_id` is `system`, no tenant (`resource` is the plugin name, `action` is `tool_hooks.args`, `success` is whether the views are granted, `details.reason` names the condition that decided) |
| `run.cancel` | `baselith/core/orchestration/run_cancel.py` — one per request to stop a run, refused ones included (`resource` is the run id) |
| `run.stop` | `baselith/core/orchestration/run_stops.py` — one per stop set (`action="stop"`) or lifted (`action="lift"`), failed attempts included (`resource` is the scope in words; `details.outcome` is `confirmed`, `not_confirmed`, `lifted` or the error, and `details` counts the processes that answered; `success` is false for a stop not everybody confirmed) |
| `run.message` | `baselith/core/orchestration/run_messages.py` — one per message its user sends to a run, refused ones included (`success=False`); `details` carry the message id, its length and the outcome, never the text |
| `self_modify.propose` | `baselith/core/skill_evolution/service.py` — a skill synthesis proposal enters the gate; `baselith/core/optimization/evolution/evolve.py` — an evolutionary mutation is accepted into the archive |
| `self_modify.apply` / `self_modify.reject` | `baselith/core/skill_evolution/gating.py` (skill gate decisions), `baselith/core/optimization/tune_gate.py` (auto-tune eval gate), `baselith/core/optimization/compile.py` (prompt-compilation landing), `baselith/core/models/routing_stats.py` (`apply` with `action="routing.override"`: the scoreboard started overriding the static model pick, or moved to another challenger) and `baselith/core/prompts/registry.py` (`apply` with `action="prompt.promote"`: a prompt label now points at another version) |
| `self_modify.rollback` | `baselith/core/skill_evolution/approval.py` — a skill passed the eval gate but the `self_modify` autonomy approval was refused; the write is rolled back and audited with `success=False` (`action="skill_evolution.approval_rollback"`, `details.reason`, `details.rolled_back`); and `baselith/core/models/routing_stats.py` — the scoreboard handed a category back to the static policy (`action="routing.override_revert"`) |
| `compliance.register` | `baselith/core/compliance/registry.py` — `action="register"` when an AI system enters the register (`success=False` for an Art. 5 prohibited category), `action="lifecycle"` on `advance_lifecycle` |
| `compliance.assessment` | `baselith/core/compliance/prohibited.py` (`art5_screening`, `success=False` when prohibited), `baselith/core/compliance/registry.py` (`reclassify`) |
| `run.fork` | `baselith/plugins/api_routers/routes/runs.py` — an operator forked a run (`resource` is the new run; `details` carry `source_run_id` and `source_version`) |
| `payment.executed` / `payment.failed` | `baselith/core/ap2/payments.py` — every `execute_payment` outcome: `executed` for a captured charge, `failed` for a decline or an executor error (`resource` is the merchant id, `action` the intent id; `details` carry `transaction_id`, `amount_cents`, `status`, `psp`). See [AP2 — Payment Execution](ap2.md#ap2-payment-execution-execute_payment) |

Whatever its type, an event raised while a run executes carries the run in
`details.run_id`, and one raised inside a trace `details.trace_id`. A value given by the
code that raised the event is kept.

Successful per-request authentication is deliberately **not** emitted as an
audit record — it is a per-request hot path, and the volume would drown the
security-relevant signal. It remains available as a log line.

### Tool invocations (`tool.invoke` / `tool.blocked`)

Every tool call leaves **one event saying how it ended**: `tool.invoke`
for a call that was made, `tool.blocked` (with the refusal reason in
`details.reason`) for one that was refused.

A call that can have an effect (any category but `read_only`, an undeclared one
included) also leaves a **`tool.start`** event, written after the controls allowed it
and before it is made. A sink that commits each event, as the database trail does,
holds it by then. The two share `details.call_id`. A `tool.start` that no later event
closes is a call nobody saw end: the process was killed in the middle of it, or the
MCP task that carried it was cancelled before its first step. Treat it as a call that
may have taken effect. `success` on a `tool.start` means only that the call was
allowed. A read has one event and no `tool.start`.

How a call ended is on its closing event:

| `details` key | Content |
| ------------- | ------- |
| `outcome` | `success`, `failure` (the tool raised, or returned a result that says it failed), `refused` (a control said no, or the turn stopped before an allowed call was made) or `unknown` (the answer was lost, so the call may have taken effect). |
| `call_id` | One id per call, on its `tool.start` and on the event that closes it. Absent from a call a control refused before it was allowed. |
| `duration_ms` | How long the tool ran; for a refusal, how long the decision took. |
| `run_id` | The run the call belongs to: its own, the checkpoint's, the enclosing request's, else the ambient [`hook_run_scope`](orchestration.md#hook-run-scope). A call outside any run gets an id of its own. |
| `plugin` | The plugin whose code made the call, or whose tool was called. |
| `run_policy`, `run_policy_fingerprint` | The name of the [run policy](orchestration.md#run-policy) in force, and a digest of what it allows. The name stays the profile's when a tenant or a plugin narrows it; the digest changes. |
| `error_code` | Why the call did not succeed, from the [closed list](orchestration.md#explaining-a-run) of the run report. |
| `error_type` | The class of the exception that ended the call; never its message. |
| `replayed` | `True` when the idempotency ledger answered and nothing was sent. |

`success` is true for the outcome `success` and for nothing else. A failed tool
used to be recorded as `success=True`, because the record was written before the
tool ran.

The idempotency ledger also holds an entry before a call, and does not replace
`tool.start`. It needs a run to key on, may be kept in memory, lets the call through
when it cannot be reached, and does not say who the call was for.

Two limits. Text is not read for an error, so a tool that answers
`"Error: ..."` as a plain string counts as a success unless it says otherwise
(`baselith.core.orchestration.governed_call.note_outcome`). And code that calls
`enforce_tool_invocation` directly records the decision only, with no `outcome`:
it runs the tool itself and the gate cannot see how that went.

`resource` is the tool name, `action` the autonomy category, and
`agent_id`/`tenant_id` ride along when the context carries them. Arguments
appear only as `details.args_digest` — a SHA-256 over their canonical JSON,
never the raw values, which may hold secrets or PII. When a tool pre-hook had
personal data masked in the arguments, the digest is of the arguments the
tool ran with, after the masking. Emission is best-effort: an audit failure
can never break the tool path.

When the task runs under an [agent principal](auth.md#the-agent-principal) the
record also says who the call was for and through which client:
`details.client_id` (a delegation's `act`, or a verified A2A peer),
`details.delegated` and `details.on_behalf_of` (the user) when the client acts
under a delegation's granted scopes. The event's `user_id` comes from the
principal when no request bound a user context, which is the case for a queued
job or a resumed run. An event raised with nothing bound is unchanged.

A call that a tool pre-hook refused with `ToolHookDenied` is a `tool.blocked`
whose `details.reason` is the hook's reason and whose `details.rule` is the
rule id the hook gave, when it gave one. The reason is hook-authored text, so
it is stored masked for e-mail local parts and credentials, as a single line,
cut at 500 characters; the rule id is a single line cut at 200. The same
holds for the refusals the hook machinery raises itself: a hook that returned
a value the core cannot read (`details.rule` is `hook.invalid_return`), and a
redaction that could not be applied.

When tool pre-hooks returned obligations for a call, its `tool.invoke` or
`tool.blocked` record also says what was asked and what was done. The keys
are ids, kinds and counts only: never a reason text, never an argument
value.

| `details` key | Content |
| ------------- | ------- |
| `hook_rules` | Rule ids of every obligation the hooks returned (approval and redaction alike), de-duplicated and sorted. Absent when no obligation named a rule. |
| `approval_required_by_hook` | `True` when a hook required human approval for the call, whatever the autonomy matrix said. |
| `redacted_kinds` | The PII kinds the hooks asked to mask, sorted. Present once the masking pass ran on the arguments. |
| `redaction_matches` | Number of substitutions the pass made. `0` means it ran and matched nothing. A string replaced whole because its normalised form held the data (see [Obfuscated values](orchestration.md#redaction-obfuscated-values)) counts as one. Absent when the pass refused the call. |
| `rule` | `tool.blocked` only: the rule id of the `ToolHookDenied` that refused the call. |

### Tool-hook view grants (`tool.hook_grant`)

A tool hook that asks for a masked copy of the arguments and of the result
receives it only when its plugin is granted it. The registry records the
**first definitive answer** for each plugin, granted or refused, and every
later **change of answer** (a refusal that became a grant, or the first
answer after the plugin was unloaded, disabled or reloaded). An answer that
repeats writes nothing, and a check that could not be made (undecided) is not
an answer.

| Field | Value |
| ----- | ----- |
| `user_id` | `system`. The grant is resolved during whichever request dispatches first; that request did not decide it, so its user is not recorded. |
| `tenant_id` | Empty, for the same reason. |
| `resource` | The plugin name the hooks registered under. |
| `action` | `tool_hooks.args` |
| `success` | `True` for a grant, `False` for a refusal. |
| `details.reason` | The condition that decided. For a grant, what was verified (`granted: content hash verified`, or `granted: content hash and trusted signature verified`). For a refusal, the first condition that failed (for example `the plugin is not a system plugin`). |

See
[Orchestration › Who may read the views](orchestration.md#who-may-read-the-views).

### Self-modification (`self_modify.*`)

Any change the system makes to its **own future behavior** — skill
synthesis, automated prompt tuning, a learned routing override, a prompt label
moving to another version — is audited under the `self_modify.*` family: `propose` when a candidate enters review, `apply` when it is
accepted, `reject` when it is refused (a rejection that rolled the change
back carries `details.rolled_back`). `self_modify.rollback` records a
standalone rollback: emitted when an eval-accepted skill is rolled back
because the `self_modify` human-approval gate denied it (or, for a new
skill, no approval channel was available). A revision nobody could be asked
about stays pending, and the record is written when it is decided. Skill-gate records include the
validation score, previous best, and (for multi-objective validators) the
fitness breakdown; tune-gate records include the score and the registered
candidate prompt version.

The routing and prompt-label records are written when the **decision changes**,
never once per sample or per call: a router that keeps choosing the same
challenger writes one `apply`, and recording an outcome writes nothing. Every
record built by `baselith.core.observability.self_modify.audit_self_modification`
carries the same four answers in `details`: `before` (the value in force until
now, `null` when there was none), `after`, `reason` and `actor`
(`system:<component>` for a component acting on its own — it is also the
record's `user_id`, so the change is not attributed to whichever user's request
happened to trigger it, and, since such a component acts on process-wide state,
without the tenant of that request — or `user:<id>` for a person, as when an
administrator promotes a prompt label, which keeps the request's tenant). Routing records add the category, both models'
sample counts and success rates, the margin and the sample floor; prompt-label
records add the label. Each worker process keeps its own scoreboard, so each
audits its own decisions. See
[Skill Evolution](skill-evolution.md#governed-self-modification) and
[Optimization](optimization.md#eval-gate-on-auto-tune-baselith_optimizer_eval_gate).

## Recording an event

From async code:

```python
from baselith.core.observability.audit import AuditEventType, get_audit_logger

await get_audit_logger().log(
    AuditEventType.ADMIN_ACTION,
    user_id="alice",
    resource="/admin/config",
    action="update",
    details={"key": "LLM_MODEL"},
)
```

`user_id` and `tenant_id` may be left out: each then defaults to the identity
bound to the request context (`baselith.core.context`), which is how a service
several layers below the route still answers "who" and "whose". Outside a
request they stay `None` (an unbound tenant is not recorded as `default`), and
an explicit value always wins. `audit_emit()` follows the same rule.

From synchronous code, `audit_emit()` is fire-and-forget — audit recording must
never change the control flow of the code it observes:

```python
from baselith.core.observability.audit import AuditEventType, audit_emit

audit_emit(AuditEventType.CONFIG_CHANGE, action="reload")
```

With a running loop the write is scheduled as a task (a strong reference is held
until it completes, so it cannot be collected mid-flight). Without one — module
import, a worker thread, a sync CLI path — the event degrades to the logger
representation rather than being dropped. At shutdown the lifespan awaits the
writes still in flight (`flush_pending_audit_events(timeout=3.0)`, the
critical `audit_events` teardown step) before the database pools close; any
still pending after the timeout are cancelled and reported as
`audit_flush_incomplete pending=<n>`. The flush first runs the callables
registered with `register_drain_hook()`, which is how a component that holds
rows back (the per-window summary of suppressed auth rejections) emits them
before shutdown.

## Group commit

The sink used to commit every event in its own SQLite transaction, which is one
`fsync` for the chain and another for its checkpoint file per event, serialized
behind one lock: the trail capped request throughput at the disk's flush rate.
Now one writer (`GroupCommitWriter`, a task on a one-thread executor that exists only
while the queue is non-empty) drains a bounded queue and commits **every event that
is waiting**, up to `AUDIT_BATCH_SIZE`, in one transaction, and publishes the
checkpoint **once per batch**. Events that arrive while a commit is in flight form
the next batch, so an idle trail pays nothing and a busy one amortizes the flush.

What does not change:

- **What "acknowledged" means.** `AuditSink.write` (and so `AuditLogger.log`)
  returns only after the transaction holding the event has **committed** under
  `synchronous=FULL` and the checkpoint has been published, exactly where the
  transaction-per-event sink returned. An acknowledged event is durable; an event
  still queued when the process dies was never acknowledged. A caller that is
  cancelled while it waits has still handed its event over, and it is committed.
- **The chain.** Events are stored in the order they were submitted (one FIFO
  queue, one writer), each linked to the one before it by the same
  `MAC(prev_hash || canonical_json(event))`; a batch is byte-for-byte the chain a
  transaction per event would have written (a test compares the two heads), and
  `verify_chain` and truncation detection are unchanged. A purge, its receipt and
  the keyed checkpoint work as before.
- **A bad event fails alone.** A batch that does not commit rolls back whole and is
  retried one event at a time, so only the event that is actually bad (a duplicate
  `event_id`, say) raises, in its own caller; the neighbours are stored.

What is new: **back-pressure.** The queue is bounded (`AUDIT_QUEUE_SIZE`); when it
is full, `write` waits for room on an executor thread (never on the event loop), so
a stalled disk slows the callers that produce events instead of growing memory or
dropping evidence. `close()` stops accepting events and commits what was queued
before it closes the connections; the lifespan's `audit_events` flush already
awaits every in-flight `write`, so a graceful shutdown loses nothing it accepted.

Measured with 3,000 events through `write()`, default `fsync`: 64 concurrent
callers went from 3,328 to 20,746 events/s (p50 18 ms to 2.9 ms); with a real
barrier (`PRAGMA fullfsync=1`, what `F_FULLFSYNC` costs on macOS), from 229 to 7,486
events/s (p50 273 ms to 9 ms); a single caller is unchanged at the barrier (233 to
244 events/s: one event per commit) and faster without it (2,789 to 5,264 events/s).

## Tamper evidence

Every record stores `prev_hash` (its predecessor's `entry_hash`), and the digest
is **keyed** when `AUDIT_CHAIN_HMAC_KEY` is set
(`baselith.core.observability.audit_digest.compute_entry_hash`):

```text
# with a key — tamper-evident against an attacker
entry_hash = HMAC-SHA256(key, prev_hash ‖ canonical_json(event))

# without one — the historical fallback
entry_hash = SHA-256(prev_hash ‖ canonical_json(event))
```

The payload is serialized with sorted keys and no whitespace, so the digest
depends on the data and never on dict ordering or formatting. Editing or deleting
a record breaks every downstream link:

```python
from baselith.core.observability.audit_setup import get_durable_audit_sink

result = get_durable_audit_sink().verify_chain()
if not result.ok:
    alert(f"audit chain broken at seq={result.broken_at}: {result.reason}")
```

Verification compares with `hmac.compare_digest`. It reads one consistent
snapshot through a read-only connection of its own and streams the rows, so it
neither waits on nor blocks the appenders and never holds the trail in memory.
It is still CPU-bound over every record: from async code run it with
`await asyncio.to_thread(sink.verify_chain)`, as `GET /compliance/audit/verify`
does.

It is also **single-flight and cached**. Concurrent calls share one walk, and an
unchanged trail is not hashed again: the verdict is reused while the head hash,
the record count and the size and modification time of the database files are all
unchanged, and for at most 30 seconds regardless. The file signature is what keeps
an in-place edit to a middle record (which changes neither head nor count) from
being served from a verdict that predates it.

!!! warning "An unkeyed chain detects accidents, not attackers"
    Without a key, anyone who can write to the audit database can recompute every
    link and the trail verifies again. Opening a chained sink with no key logs one
    loud startup warning. Set `AUDIT_CHAIN_HMAC_KEY` wherever the audit trail is
    evidence rather than telemetry, and set `AUDIT_CHAIN_REQUIRE_KEY=true` to make
    the absence of a key a **boot failure** (`AuditChainKeyError`) instead of a
    silent downgrade — `configure_audit_logging()` and `start_audit_trail()` both
    re-raise it ahead of their normal degrade-gracefully handlers, and a malformed
    audit config in that state is a boot failure too rather than a disabled trail.

!!! danger "Rotating the key invalidates verification of older rows"
    `verify_chain()` recomputes with the key it has now. Rows written under a
    previous key fail with *"record content does not match its stored `entry_hash`
    (tampering, or the chain was written under a different
    `AUDIT_CHAIN_HMAC_KEY`)"*. This is strict on purpose: retrying unkeyed on
    failure would hand an attacker the downgrade. **Rotate at a chain boundary** —
    archive the current database, start a fresh one under the new key — and keep
    the old key alongside the archive so the archive stays verifiable.

!!! note "Several processes, one chain"
    Every uvicorn worker (and a task-queue worker) opens its own sink on the same
    SQLite file. Each append reads the chain head and inserts the new row inside
    one `BEGIN IMMEDIATE` transaction, so a second process waits for the first to
    commit instead of reading the same head (`busy_timeout` 10 s). Before this, two
    workers appending in the same millisecond (the retention sweep each one runs at
    boot, typically) could both name the same `prev_hash`: the chain forked and
    `verify_chain()` reported *"prev_hash does not match the preceding
    entry_hash"*, which reads as tampering. A database written before the fix may
    carry such forks; archive it at a chain boundary as above.

Even keyed, this is **detection, not prevention**. When the threat model includes
a compromised host, anchor the digest externally: ship `sink.head_hash()`
periodically to a WORM store or a separate SIEM, and compare on verification.

### Truncation and the checkpoint

Links only point backwards, so a chain that lost its **newest** records, or all of
them, still verified: the first surviving row was the anchor and an empty table
returned `ok=True, checked=0`. A second file beside the database,
`<AUDIT_DB_PATH>.checkpoint` (one row, mode `0600`), now records what the chain
should hold, authenticated like the chain itself (HMAC-SHA256 under
`AUDIT_CHAIN_HMAC_KEY`, plain SHA-256 without):

| Field | Meaning |
| ----- | ------- |
| `count` | records the chain held after the last recorded change |
| `min_seq` / `max_seq` | oldest and newest sequence number |
| `head_hash` | the newest record's `entry_hash` |

`verify_chain()` compares the chain with it and fails, with `ok: false`,
`truncated: true` and both sets of numbers (`checkpoint` and `observed` in the
result), when

- the chain is empty but the checkpoint recorded records (the trail was wiped);
- the chain ends before the checkpointed `max_seq`, or an older copy of the database
  was put back over a live one;
- the oldest record vanished outside a retention purge, or fewer records sit between
  `min_seq` and `max_seq` than the checkpoint recorded;
- the record at `max_seq` is not the head the checkpoint holds (the chain was rewritten);
- the checkpoint itself fails its tag (it was edited, or the key changed).

Every append and every purge keeps it current, so a **legitimate retention purge is
not truncation**: the purge rewrites `count` and `min_seq` in the same locked section.
The lock order is checkpoint file first, chain second, so two workers cannot deadlock.

#### A crash between the two commits

The checkpoint is published *after* the chain commits, so a process killed between
the two, a checkpoint write that fails, or a power cut that costs the checkpoint
file's last commit (it runs `synchronous=NORMAL`; the chain runs `FULL`) leaves the
chain **ahead** of its checkpoint. That is never truncation, and it heals:

- **Appends.** The next append (and the next successful verification) does not extend
  the stale numbers; inside the locked section it re-derives the checkpoint from the
  chain and moves it forward. It does so only when the stored checkpoint is a
  verifiable *prefix* of the chain: the record at its `max_seq` carries the recorded
  `head_hash`, the number of records from its `min_seq` is the recorded `count`, and
  every newer record links back to that head. Rows added after a deletion cannot hide
  it: a missing head, fewer records or a record that does not link all leave the stored
  numbers as they are, and the verification reports them.
- **Purges.** A purge that committed but lost its checkpoint update leaves the chain
  starting *later* than the checkpoint says, which is also what deleting the oldest
  records by hand leaves. The purge therefore writes a **receipt** in the same
  transaction as its `DELETE` (table `audit_purge` in the chain database: where the
  chain started, where it starts now, how many records went, the `prev_hash` of the new
  oldest record, authenticated like the chain). Verification and the next append accept
  a later start only when authentic receipts account for exactly the records missing
  and the last one names the record the chain now begins with. A raw deletion has no
  receipt, an edited or removed receipt fails its tag, and a receipt of an earlier
  purge names another boundary, so none of them excuses anything.

| Chain against its checkpoint | Verdict |
| ---------------------------- | ------- |
| Same state | `ok` |
| Newer records, the recorded head in place and the newer ones linked to it | `ok`; the checkpoint is moved forward |
| Starts later, an authentic receipt chain accounts for the missing oldest records | `ok`; the checkpoint is moved forward |
| Starts later, no receipt (or one that does not fit) | `truncated` |
| Shorter, or ending before the recorded `max_seq` | `truncated` |
| Empty while the checkpoint recorded records | `truncated` |
| Record at `max_seq` is not the recorded head | `ok: false`, "the chain was rewritten" |
| A record missing from the middle | `ok: false` at the broken link |
| Checkpoint fails its tag | `ok: false`; never trusted, never overwritten |

!!! warning "What this does and does not defend"
    It protects against **casual truncation** and against **restoring an old backup**
    over a live trail. An attacker who can write both files and knows the key can
    rewrite both consistently, and without `AUDIT_CHAIN_HMAC_KEY` anyone who can write
    the files can recompute the plain digest. A database written before this existed
    has no checkpoint: the first append, or the first successful verification, writes
    one from the chain as it stands, so whatever was removed *before* that moment is
    unknowable. A purge receipt is only as strong as the chain's key: with no
    `AUDIT_CHAIN_HMAC_KEY` anyone who can write the database can forge one, exactly as
    they can forge every other digest in it. A purge that removed **every** record and
    lost its checkpoint update leaves nothing to anchor a receipt to and reads as a
    wiped table (`truncated: true`); delete the `.checkpoint` file once you have
    confirmed it was a purge. Keep the two files together on one volume and back them up
    together; shipping `head_hash()` off the host is still the only defence against a
    host the attacker owns.

The compliance profiles (`BASELITH_COMPLIANCE_PROFILE`) now report
`AUDIT_CHAIN_HMAC_KEY` as a requirement whenever `AUDIT_ENABLED` is on (and
`AUDIT_HASH_CHAIN` with it). Like every requirement they only **report**; nothing
is switched on.

## Retention and truncation

A purge legitimately removes the chain's oldest links. Verification therefore
takes the earliest **surviving** record's `prev_hash` as a trusted anchor and
validates forward, so a retention sweep is never reported as tampering.

The chain links by `seq`, but timestamps are not monotonic in `seq`: an event is
stamped before its worker wins the write lock, and worker clocks drift. The purge
therefore deletes only the contiguous `seq` prefix below the **first unexpired
record** (boundary read and delete in one `BEGIN IMMEDIATE` transaction). An
expired record that follows a fresh one is kept until the prefix catches up —
retained longer than the horizon, never shorter — instead of being cut out of the
middle of the chain, which `verify_chain()` would report as tampering forever.

The sweep runs daily and is started from the lifespan when `AUDIT_ENABLED`,
`AUDIT_DB_PATH` and `AUDIT_RETENTION_DAYS > 0` are all set. Deployments that
prefer external orchestration can leave `AUDIT_RETENTION_DAYS=0` and drive
`purge_older_than()` from a cron job.

## Querying

```python
from baselith.core.observability.audit_chain import AuditQuery
from baselith.core.observability.audit_setup import get_durable_audit_sink

sink = get_durable_audit_sink()
rows = sink.query(AuditQuery(event_type="privacy.erase", tenant_id="acme", limit=50))
```

Filters compose over event type, user, tenant, and a time window; results come
back newest-first with `details` already decoded. One call returns one page:
`limit` is held to `0..10000` (`MAX_QUERY_LIMIT` in `_audit_models.py`) and
`offset` to zero or more, so a negative limit never means "everything". To read
the whole trail, page with the cursor below.

### Shipping the trail out (a cursor for exporters)

A copy of the trail that left the host is what lets it survive the host being
compromised: an attacker who rewrites the chain on the machine cannot rewrite what a
collector already shipped. Newest-first with an offset suits a screen; an exporter needs
*everything after the record I last shipped, in order, with no gap and no repeat*.
`AuditQuery.after_seq` and `AuditQuery.ascending` are that cursor, on the chain's own
`seq`, which is monotonic, unique and survives a retention purge (a purge removes a
prefix of the chain, never a middle link):

```python
cursor = 0                      # persist this between polls; 0 means "from the start"
while True:
    page = sink.query(AuditQuery(after_seq=cursor, ascending=True, limit=1000))
    if not page:
        break
    ship(page)                  # each record carries prev_hash and entry_hash
    cursor = page[-1]["seq"]
```

Both fields default to the old behaviour (newest first, no cursor), so existing callers
are unaffected, and they compose with the other filters. Each record carries the
`prev_hash` and `entry_hash` that tie it to its neighbours, so the receiving side can
check continuity (and, holding the HMAC key, the hashes themselves); keep
`sink.head_hash()` somewhere the host cannot write as an anchor. Ship more often than
`AUDIT_RETENTION_DAYS`, or the oldest records are purged before they leave.

## Design notes

- **Storage is stdlib `sqlite3`**, matching `baselith/core/incidents/persistence.py`:
  zero new dependencies, no infrastructure, single-writer semantics that suit an
  append-only workload. Writes are handed to a single writer thread
  ([group commit](#group-commit)) so a disk-bound append never blocks the request
  path.
- **Committed means on disk.** The database runs with `PRAGMA synchronous=FULL`
  (it was `NORMAL`): an evidence sink must not lose a committed record to a
  power cut, and the extra `fsync` per append is the price of that claim.
- **The file is owner-only.** It holds user ids and client addresses, so the
  sink `chmod`s `AUDIT_DB_PATH` to `0600` when it opens it, whatever the
  process umask says.
- **Sink failures are contained.** One broken sink never breaks the request path
  and never stops the remaining sinks from recording the event.
- **Details are bounded.** Oversized `details` are truncated *before* hashing,
  so the digest always covers exactly the bytes that were stored.
- **What is hashed is what is stored.** Before hashing, a record is brought to
  the shape a read gives back (`audit_digest.storable_payload`): a non-string
  id becomes text, `success` a bool, `details` plain JSON types. A value the
  JSON and SQLite round trip changes (an integer key in `details`, a truthy
  non-bool `success`) verifies like any other. A record already made of JSON
  types is unchanged, so an existing chain keeps verifying.
