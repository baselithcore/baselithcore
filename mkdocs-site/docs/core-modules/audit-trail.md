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
| `_audit_models.py` | `ChainVerification`, `AuditQuery` and the internal row type — re-exported from `audit_chain.py`, so the public import path is unchanged |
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
| `auth.failed` | `baselith/core/middleware/security.py` — unauthorized / forbidden |
| `plugin.load` | `baselith/core/plugins/loader.py` — a plugin finished `initialize()` (`resource` is `plugin:<name>`, `details` carry its version and directory) |
| `plugin.unload` | `baselith/core/plugins/registry.py` — `unregister()` removed a plugin and ran its `shutdown()` |
| `privacy.export` / `privacy.erase` / `privacy.rectify` / `privacy.restrict` / `privacy.object` / `privacy.retention` | `baselith/core/privacy/service.py` — one event per data-subject request (`resource` is the subject id; `action` is `export`, `erase`, `rectify`, `restrict`/`release`, `object` or `retention_sweep`) |
| `privacy.consent` | `baselith/core/privacy/consent.py` — `action="grant"` on `ConsentService.grant`, `action="withdraw"` on `withdraw` (`details.purpose` names the processing purpose) |
| `transparency.mark` | `baselith/core/transparency/service.py` |
| `incident.open` / `incident.milestone` / `incident.close` | `baselith/core/incidents/service.py` |
| `tool.invoke` / `tool.blocked` | `baselith/core/orchestration/enforcement.py` — every tool invocation gated by `enforce_tool_invocation` |
| `tool.hook_grant` | `baselith/core/orchestration/hook_grant_cache.py` — the first time a tool-hook registry resolves whether a plugin's hooks may read argument and result views, and each time the answer changes. A system event: `user_id` is `system`, no tenant (`resource` is the plugin name, `action` is `tool_hooks.args`, `success` is whether the views are granted, `details.reason` names the condition that decided) |
| `self_modify.propose` | `baselith/core/skill_evolution/service.py` — a skill synthesis proposal enters the gate; `baselith/core/optimization/evolution/evolve.py` — an evolutionary mutation is accepted into the archive |
| `self_modify.apply` / `self_modify.reject` | `baselith/core/skill_evolution/gating.py` (skill gate decisions), `baselith/core/optimization/tune_gate.py` (auto-tune eval gate), `baselith/core/optimization/compile.py` (prompt-compilation landing), `baselith/core/models/routing_stats.py` (`apply` with `action="routing.override"`: the scoreboard started overriding the static model pick, or moved to another challenger) and `baselith/core/prompts/registry.py` (`apply` with `action="prompt.promote"`: a prompt label now points at another version) |
| `self_modify.rollback` | `baselith/core/skill_evolution/service.py` — a skill passed the eval gate but the `self_modify` autonomy approval was refused; the write is rolled back and audited with `success=False` (`action="skill_evolution.approval_rollback"`, `details.reason`, `details.rolled_back`); and `baselith/core/models/routing_stats.py` — the scoreboard handed a category back to the static policy (`action="routing.override_revert"`) |
| `compliance.register` | `baselith/core/compliance/registry.py` — `action="register"` when an AI system enters the register (`success=False` for an Art. 5 prohibited category), `action="lifecycle"` on `advance_lifecycle` |
| `compliance.assessment` | `baselith/core/compliance/prohibited.py` (`art5_screening`, `success=False` when prohibited), `baselith/core/compliance/registry.py` (`reclassify`) |
| `payment.executed` / `payment.failed` | `baselith/core/ap2/payments.py` — every `execute_payment` outcome: `executed` for a captured charge, `failed` for a decline or an executor error (`resource` is the merchant id, `action` the intent id; `details` carry `transaction_id`, `amount_cents`, `status`, `psp`). See [AP2 — Payment Execution](ap2.md#ap2-payment-execution-execute_payment) |

Successful per-request authentication is deliberately **not** emitted as an
audit record — it is a per-request hot path, and the volume would drown the
security-relevant signal. It remains available as a log line.

### Tool invocations (`tool.invoke` / `tool.blocked`)

The orchestration enforcement chokepoint records **one event per gated tool
invocation**: `tool.invoke` when every gate passed, `tool.blocked` (with the
refusal reason in `details.reason`, `success=False`) when any gate raised.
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
because the `self_modify` human-approval gate denied it (or no approval
channel was available). Skill-gate records include the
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
`audit_flush_incomplete pending=<n>`.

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
  append-only workload. Writes are offloaded to the default executor so a
  disk-bound append never blocks the request path.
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
