---
title: AI Governance & Compliance
description: AI system registry, Art. 5/6 classification, the posture check, the evidence-collector seam and the admin API
---
<!-- markdownlint-disable MD046 -->

The incident and transparency subsystems cover *events* and *disclosures*.
`baselith/core/compliance/` covers the thing they attach to: **which AI systems do we
operate, in which risk category, under which role** — and whether the deployment
is configured for the posture it claims.

This matters because every AI Act obligation is conditional. Art. 11 technical
documentation, Art. 27 FRIA, Art. 49 registration and Art. 73 incident reporting
all attach to *a specific system in a specific category*. An organisation that
cannot enumerate its systems cannot state which duties it owes, let alone show
it met them.

Opt-in via `COMPLIANCE_ENABLED` (default off); Sacred Core, domain-agnostic.

!!! warning "Removed in 1.7"
    The governance artefacts that used to sit beside the inventory — Annex IV
    technical documentation, the Art. 9 risk file, Art. 13 instructions for use,
    the FRIA, the ROPA, the DPIA, post-market monitoring and the review sweep,
    with their services and seven SQLite stores, and the SOC 2 readiness
    package — were **removed from `baselith-core` in 1.7. No replacement is
    shipped in this package.** Reading one of their names from
    `baselith.core.compliance` raises an `AttributeError` that says so, and the
    matching `/compliance/...` admin routes answer `404`. See the
    [upgrade notes](../advanced/upgrade-notes.md#the-compliance-governance-artefacts-were-removed-from-baselith-core-in-17)
    for the full list.

    What this page covers is what stays: the AI-system inventory (the types,
    Art. 5 screening, Art. 6 classification, the registry and its SQLite store),
    the deployment-posture check, the evidence-collector seam and the public
    SQLite store base.

## Layout

| Module | Regulatory anchor |
| ------ | ----------------- |
| `types.py` | Art. 3 roles, Art. 6 risk tiers, Annex I/III areas, conformity record |
| `prohibited.py` | Art. 5 prohibited practices — screened and audited |
| `classification.py` | Art. 6 classification, including the Art. 6(3) derogation logic |
| `registry.py` | The inventory; Art. 49 EU-database registration tracking |
| `profile.py` | Deployment posture check across every subsystem |
| `profile_sources.py` | The posture-requirement seam: `register_profile_requirements`, `unregister_profile_requirements` and `registered_profile_sources`. Core asks for what it provides; a plugin that provides further obligations adds its own requirements at start-up |
| `evidence.py` | The evidence-collector seam: `EvidenceDraft`, `EvidenceOutcome`, `CollectorSpec`, `register_evidence_collector` and `registered_collectors`. Core ships no collector; a plugin that owns evidence registers its own at start-up |
| `records_policy.py` | The records-policy seam: `register_records_policy_resolver`, `resolve_records_policy`, `register_policy_consumer` and the `RecordsPolicy` an institution assigns to a plugin. Core keeps no assignment; the plugin that does registers a resolver at start-up |
| `records_intake.py` | The records-request intake seam: `submit_records_request`, `records_requests_of`, `register_records_intake`, `IntakeUnavailable` and the `RecordsRequestReceipt` a person sees of their own request. Core keeps no register; whatever does registers an intake for a regime at start-up |
| `egress.py` | Where a call to a model can go and whether a records policy lets it: `Hop`, `model_hops`, `embedding_hop`, `internal_host`, `hop_state`, `check_egress`, `EgressRefused` |
| `persistence.py` | `RecordExistsError`, `SQLiteAiSystemStore` and `SQLiteJsonStore`, the public base class of the durable stores: subclass it rather than copying the connection setup |

## Registering a system

```python
from baselith.core.compliance import AiSystem, AnnexIIIArea, get_ai_system_registry

registry = get_ai_system_registry()
system, classification = await registry.register(
    AiSystem(
        name="cv-screener",
        version="1.4.0",
        intended_purpose="Rank job applications for a recruiter shortlist",
        annex_iii_areas=[AnnexIIIArea.EMPLOYMENT],
        provider_name="Acme",
        human_oversight_contacts=["talent-lead@acme.example"],
    )
)

assert system.risk_category.value == "high_risk"
print(classification.rationale)   # "In Annex III area(s) employment_and_worker_management."
print(classification.citations)   # ["Art. 6(2)", "Annex III"]
```

The derived category is **advisory** — the operator remains responsible for the
determination — but it is stored on the record with `classified_at`, so an
auditor sees the category actually asserted and when it last changed.

## Classification rules, in order

1. **Art. 5 wins first.** A declared prohibited practice yields `PROHIBITED`,
   whatever else is true. There is no high-risk path for a banned practice.
2. **Annex I** — a safety component of a product covered by the listed Union
   harmonisation legislation is high-risk (Art. 6(1)).
3. **Annex III** — a system in one of the eight areas is high-risk (Art. 6(2))
   unless the Art. 6(3) derogation applies.
4. **Profiling defeats the derogation.** Art. 6(3), last subparagraph: a system
   that profiles natural persons is *always* high-risk, whatever ground is
   claimed. This is the trap the module exists to close.
5. **GPAI is a separate axis**, not a rung on the ladder — Art. 53 duties, plus
   Art. 55 on systemic risk. It never displaces rules 2–4: a record that is
   both a general-purpose model and in an Annex I/III use is `HIGH_RISK`, with
   the Chapter V articles added to its rationale and citations. Only an
   Annex III use under a valid derogation is classified `GPAI`, and it keeps
   `derogation_claimed` and `requires_registration`.
6. Otherwise `LIMITED_RISK` when Art. 50 is triggered, else `MINIMAL_RISK`.

Claiming the derogation does **not** remove the Art. 49 registration duty
(Art. 49(2)) — `requires_registration` stays true, and
`registry.unregistered_with_authority()` keeps the system on the pending list.

## Art. 5 prohibited practices

Eight practices, banned since 2 February 2025 with no compliance path and the
top penalty tier. `ProhibitedPractice` names them; screening is a **declaration
gate, not a detector** — whether a system performs social scoring is a question
about its purpose and deployment context that no runtime check can answer.

```python
from baselith.core.compliance import ProhibitedPractice, enforce_practices

enforce_practices("scorer", [ProhibitedPractice.SOCIAL_SCORING])
# ProhibitedPracticeError: Prohibited AI practice declared: Art. 5(1)(c) — …
```

`screen_practices()` is the non-raising variant, `enforce_practices()` raises.
Registration uses the former: it records `PROHIBITED` and audits it rather than
refusing, so an operator can inventory a system *before* deciding to retire it.
Narrow Art. 5 exemptions (medical/safety emotion inference, the law-enforcement
biometric derogations) are recorded via `exemption_rationale` — recording one
does not make it valid, it makes it reviewable.

The declaration is **stored on the record** (`AiSystem.prohibited_practices`,
the practice values), so it outlives the call that made it:

```python
system, _ = await registry.register(
    AiSystem(name="scorer", intended_purpose="Rank citizens by behaviour"),
    prohibited_practices=[ProhibitedPractice.SOCIAL_SCORING],
)

await registry.reclassify(system.id)                           # still PROHIBITED
await registry.reclassify(system.id, prohibited_practices=[])  # declaration withdrawn
```

`reclassify()` with no `prohibited_practices` screens the stored declaration
again: re-deriving the category never takes a system out of `PROHIBITED` by
itself. Passing a list **replaces** the declaration, and an empty list
withdraws it. Either way the `compliance.assessment` audit record carries the
declaration before and after (`prohibited_practices_before`,
`prohibited_practices`) next to the previous and current category.

## What do we owe?

```python
for duty in await registry.obligations(system.id):
    print(duty)
# Art. 9 — risk management system across the lifecycle
# Art. 10 — data governance and bias examination of training data
# Art. 11 + Annex IV — technical documentation
# …
```

Bias examination for Art. 10(2)(f)/(g) and Art. 15 lives next door in
[`baselith/core/evaluation/fairness.py`](evaluation.md) — group selection rates,
demographic parity, disparate impact, equalized odds and per-group accuracy.

## Admin API

With `COMPLIANCE_ENABLED` the `api-routers` plugin mounts `/compliance`, gated by
the `compliance:manage` [capability scope](auth.md#capability-scopes-fine-grained-authorization).
These records exist to be *shown* — to a DPO, an internal auditor, a market
surveillance authority — and a Python REPL is not a surface those readers have.

The registers have no tenant column: there is one set of records per
deployment. Every `/compliance/*` route is therefore limited to credentials of
the platform tenant (`PLATFORM_TENANT_ID`, `default` unless set; see
[Platform tenant](../advanced/security.md#platform-tenant)), on top of the scope. A credential bound to
another tenant gets `403` whatever it holds, `compliance:manage` and the
`admin` role included — the same rule as the privacy
[retention sweep](privacy.md#admin-api).

| Method & path | Purpose |
| ------------- | ------- |
| `GET /compliance/systems` | List registered systems (filter by `risk_category`) |
| `POST /compliance/systems` | Register a system: screens Art. 5, derives Art. 6 |
| `GET /compliance/systems/{id}` | One system plus the obligations its category carries |
| `POST /compliance/systems/{id}/reclassify` | Re-derive the category after the facts changed. The stored Art. 5 declaration is screened again, so this cannot take a system out of `prohibited` |
| `POST /compliance/systems/{id}/lifecycle` | Advance the lifecycle stage |
| `GET /compliance/summary` | Inventory roll-up by category |
| `GET /compliance/pending-registration` | Open Art. 49 EU-database duties |
| `GET /compliance/automated-decisions` | Art. 22 activities and their safeguard posture |
| `GET /compliance/automated-decisions/{id}/subject-information` | The Art. 15(1)(h) disclosure |
| `GET /compliance/profile` | Report the deployment posture against the profile |
| `GET /compliance/audit/verify` | Verify the audit trail's hash chain (re-hashed on a worker thread, so other requests keep being served) |

The documentation, fria, ropa, post-market, risk-management, instructions and
dpia routes were removed in 1.7 and answer `404`; the routes above are the whole
surface.

Every `GET` that lists records is [cursor-paginated](../api/rest.md#pagination)
(`limit` 1–200, default 50, plus `cursor`; the answer adds `next_cursor` and
`has_more` beside the list key). Payloads are bounded (names ≤ 200 characters,
free text ≤ 10 000, lists ≤ 100 items). Every route is also served under
`/v1` (the unprefixed paths are [deprecated](../api/rest.md#api-versioning)).

The surface is read-heavy plus the few transitions that carry a regulatory
meaning: register, reclassify and advance the lifecycle.

`POST /compliance/systems` records a declared prohibited practice as
`PROHIBITED` rather than rejecting it — inventorying a banned system is a
prerequisite to retiring it. Set `COMPLIANCE_BLOCK_PROHIBITED_PRACTICES=true` to
refuse with a 422 instead.

## Compliance profiles

The regulatory subsystems are individually opt-in, which is right for a
framework and awkward for a deployment that is genuinely in scope: a dozen
independent flags, one of which left off is invisible until an audit.

```bash
export BASELITH_COMPLIANCE_PROFILE=ai-act-high-risk
export BASELITH_COMPLIANCE_PROFILE_STRICT=true   # fail startup on any gap
```

`BASELITH_COMPLIANCE_PROFILE_STRICT` accepts `1`/`true`/`yes`/`on` and
`0`/`false`/`no`/`off`; unset or empty means not strict. Any other value stops the
start with `ComplianceStrictModeError` when a profile is set, in strict mode or not:
`BASELITH_COMPLIANCE_PROFILE_STRICT=ture` used to start with a warning and no strict
mode. With no profile there is nothing to be strict about and the value is not read.

A profile name that is not in the table below is a mistake, not a posture. In strict
mode it stops the start with `UnknownComplianceProfileError`, naming the value and the
accepted ones: before, a misspelled `ai-act-high-risk` was read as `off` and the strict
deployment started with nothing checked. Without strict mode it is logged and read as
`off`, as before.

| Profile | Requires |
| ------- | -------- |
| `off` (default) | nothing |
| `gdpr` | audit trail, privacy/DSR + retention, GDPR breach clock |
| `nis2` | audit trail, NIS2 incident clock |
| `dora` | audit trail, NIS2 + DORA clocks |
| `ai-act-limited-risk` | audit trail, Art. 50 transparency |
| `ai-act-high-risk` | the above plus the AI system registry and Art. 73 clock |
| `full` | every regime |

A profile asks for the settings of what **this package provides**: the audit
trail, privacy and retention, the incident clocks, the Art. 50 disclosures and the
AI-system inventory, whose durable store (`COMPLIANCE_REGISTRY_DB_PATH`) the
`ai-act-high-risk` and `full` profiles require. It does not ask for the stores or
the review sweep of the governance artefacts that were removed in 1.7, so no
variable that nothing reads has to be invented to satisfy a posture, and a
satisfied report never vouches for an artefact this package cannot hold. The
obligations of Art. 9, 11, 13, 27 and 72 are listed as *not provided* in the
[regulatory matrix](../advanced/regulatory-compliance.md) and a profile does not
evaluate them. Art. 18 obliges holding documentation at the authorities' disposal
for ten years, which is why the inventory's volatile store is reported rather
than waved through.

The profile **reports; it never turns anything on.** Silently enabling durable
audit storage, retention sweeps or incident clocks because an env var named a
posture would change where data is written and what gets deleted — behaviour the
operator never configured. Gaps are logged one line each with the article that
motivates them; strict mode raises `ComplianceProfileError` at startup instead.

```python
from baselith.core.compliance import ComplianceProfile, evaluate_profile

report = evaluate_profile(ComplianceProfile.AI_ACT_HIGH_RISK)
for gap in report.gaps:
    print(gap.setting, "→", gap.why)
```

## Adding requirements to a posture

Whatever provides further obligations (a plugin that keeps its own records, for
example) says what a posture means for it, in the one report the operator reads.
`baselith.core.compliance.profile_sources` is the registry: a plugin registers a
*source* at `initialize`, a function that receives the profile under evaluation
and returns the `Requirement` objects that profile imposes on it, or none. Core
never imports such a plugin.

```python
from baselith.core.compliance import (
    ComplianceProfile,
    Requirement,
    register_profile_requirements,
)


def records_requirements(profile: ComplianceProfile) -> list[Requirement]:
    if profile not in (ComplianceProfile.AI_ACT_HIGH_RISK, ComplianceProfile.FULL):
        return []
    path = my_settings().records_db_path
    return [
        Requirement(
            setting="MY_RECORDS_DB_PATH",
            why="Art. 18: the records are held for ten years.",
            expected="a filesystem path",
            satisfied=bool(path),
            actual=path,
        )
    ]


register_profile_requirements("my-records", records_requirements)
```

A source is asked once per evaluation, never for the `off` profile, and the
requirements it returns follow core's in the report. Registering a name again
replaces its source; `unregister_profile_requirements(name)` removes it. A source
that raises does not disappear: the report shows a gap named after it, with the
kind of failure and never its message, so a posture nobody could evaluate cannot
read as met, and strict mode refuses to start.

## The evidence-collector seam

Some obligations are met by an attestation an auditor issues rather than by a
statute with a clock. Whatever gathers that evidence reads facts the platform
already holds, and the facts belong to the code that owns them, so the registry
of collectors is a seam in core. Core registers no collector and runs none:
whatever consumes the registry reads `registered_collectors()` and awaits each
`run`. `baselith.core.compliance.evidence` defines what a collector returns
(`EvidenceDraft`, with an `EvidenceOutcome` of `operated`, `exception` or
`informational`) and where it registers:

```python
from baselith.core.compliance import (
    EvidenceDraft,
    EvidenceOutcome,
    register_evidence_collector,
    registered_collectors,
)


async def backup_restore_drill() -> EvidenceDraft:
    return EvidenceDraft(
        title="Backup restore drill",
        summary="The latest backup restored into a scratch database.",
        outcome=EvidenceOutcome.OPERATED,
    )


register_evidence_collector(
    "backup_restore_drill",
    backup_restore_drill,
    description="Restores the latest backup into a scratch database",
    criteria=("A1.3",),
)
print(sorted(registered_collectors()))   # ['backup_restore_drill']
```

Registration is idempotent (a second call under the same name replaces the
first) and core registers nothing itself: a plugin that owns evidence registers
its collectors from `initialize`, and core never imports a plugin.
`registered_collectors()` returns a copy, so a caller cannot mutate the registry
by editing the result.

## The records-policy seam

A regime that governs a body of records (an education-records law, a health-records
law) is not a property of the deployment: one deployment can serve several
institutions, each under a different regime, and each regime reaches some plugins
and not others. The compliance profile above answers a different question (how the
*deployment* is configured) and is global. The records-policy seam answers: **for
this institution and this plugin, which rules apply?**

Core keeps no assignment. Whatever does registers a *resolver* for a regime; a
plugin subject to the regime registers as a *consumer* and resolves the policy
before it acts.

```python
from baselith.core.compliance import (
    PolicyStatus, register_policy_consumer, register_records_policy_resolver,
    resolve_records_policy,
)

# the plugin that stores assignments, at initialize
register_records_policy_resolver("my-regime", lookup)   # async (plugin, tenant) -> RecordsPolicy | None

# a plugin that applies the regime, at initialize
register_policy_consumer("my-plugin", "my-regime", reporter=report_for_tenant)

# ... and before it acts
resolution = await resolve_records_policy("my-regime", "my-plugin", tenant_id)
if resolution.enforced:           # ASSIGNED, or UNAVAILABLE
    ...
```

The four answers are distinct because a consumer acts differently on each:

| Status | Meaning | The consumer |
| ------ | ------- | ------------ |
| `ABSENT` | no resolver is registered for the regime | proceeds unchanged: the regime cannot apply here |
| `UNASSIGNED` | the resolver answered; nothing is assigned to this plugin | proceeds unchanged |
| `ASSIGNED` | a policy applies (`stale=True` when the resolver could not be reached and the last policy it gave is used) | applies it |
| `UNAVAILABLE` | a resolver is registered, did not answer, and no earlier answer is known | **refuses** the action rather than assume nothing applies |

`RecordsPolicy` carries what every records regime needs: `access_window_days`,
`correction_decision_days`, `require_purpose`, the approved `egress` destinations
(provider and optional host, who approved them, and the basis they cite; empty
means the records stay on infrastructure the operator runs) and a `version` a
decision record can cite. Anything one regime adds stays in the plugin that owns
it. Answers are reused for `CACHE_TTL_SECONDS` (15); call
`invalidate_records_policy(regime, plugin, tenant)` after a change so the next
call asks the resolver. An invalidation also wins over an answer still in
flight: a resolution that began before it discards what it received, writes
nothing back (neither to the cache nor to the last-known policy) and asks again,
so a withdrawn policy is never kept alive by a slow resolver.

### Where a call to a model can go

A plugin that sends a person's records to a model needs two answers: where can this
call end up, and has the institution approved that. `baselith.core.compliance.egress`
gives both, so every plugin judges "local" the same way.

```python
from baselith.core.compliance.egress import EgressRefused, check_egress, model_hops

hops = model_hops(llm_service, local_providers=("ollama", "vllm"))
try:
    await check_egress(hops, regime="ferpa", plugin="my-plugin", tenant=institution)
except EgressRefused as refused:      # .code, .provider
    ...                               # records_policy_unavailable | provider_not_approved
```

- **`model_hops(service, local_providers)`** lists every hop of a call: the pinned
  model, then each provider of its fallback chain. A hop is local only when its provider
  is on the operator's list **and** its endpoint is on the operator's own network. The
  endpoint is the one the funnel itself would dial (`api_base_for`, `vllm_endpoints`,
  `OLLAMA_HOST`), and a fallback stage is read on the configuration the funnel builds that
  stage from (the funnel's own `_credential_source` and `_stage_overrides`, applied to the
  same base, and its stage cache is keyed by the endpoints a stage dials, so a stage built
  for another base is never served instead), so a provider *called* `vllm` pointed at a hosted server is not local, and a
  local model with a hosted fallback is stopped at the fallback. A hop with **no**
  endpoint is local only for the providers that run here by default (`ollama`, `vllm`,
  `huggingface_local`, `local`): an allow-listed provider whose SDK default is its
  vendor's host is not shown to be on the operator's network. A stage that cannot be
  resolved is not local.
- **`internal_host(host)`** decides the operator's network. An IP address is judged by the
  address alone, against an explicit list: loopback, `10/8`, `172.16/12`, `192.168/16`,
  link-local, `fc00::/7`, `fe80::/10` and "this host" (an IPv4-mapped IPv6 address counts as
  its IPv4 address). A name counts when it is `localhost`, a single label or ends in
  `.svc`, `.cluster.local` or `.local`. A spelling the resolver would read as an address in
  a form that is not read here (`2130706433`, `0x7f.1`, `0177.0.0.1`, a malformed IPv6
  literal) is **never** taken for a service name: it is not local.
- **`embedding_hop()`** is the `embeddings` hop of a plugin that ranks text with the
  deployment's embedding service: local for a model loaded in this process or a server on
  the operator's network, `None` when none is configured, and *not local* when the
  configuration cannot be read (never `None`: "could not tell" is not "nowhere"). Append it
  to the model hops before `check_egress`.
- **`check_egress(hops, regime=, plugin=, tenant=)`** applies the policy of the
  institution that owns the records. Nothing is checked when no policy applies. When one
  does, a local hop is open and every other hop must be one of the policy's approved
  destinations (provider, and host when the approval names one), or the call is refused
  with `provider_not_approved` naming the provider. A policy that cannot be read and was
  never known refuses with `records_policy_unavailable`; one that was known is used,
  marked stale, while the resolver is down.
- The approval is the institution's own determination (a contract, a school-official
  designation). The module records nothing about it and judges nothing about it.

### The records-request intake seam

A regime that gives a person the right to see the records an institution keeps about
them also obliges the institution to answer within a fixed time counted **from
receipt**. The register that keeps that clock is one plugin; the person is in another
one, the product they use every day. `baselith.core.compliance.records_intake` is the
door between them, and it is a seam rather than an event on purpose: the event bus
delivers to every subscriber and swallows what a handler raises, so a request whose
handler failed would look sent while nothing existed and no clock was running.

```python
from baselith.core.compliance import (
    IntakeUnavailable, records_requests_of, register_records_intake,
    submit_records_request,
)

# the plugin that keeps the register, at initialize (an object with two coroutines)
register_records_intake("my-regime", intake)
#   submit(tenant_id, subject_id, *, channel, actor) -> RecordsRequestReceipt
#   requests_of(tenant_id, subject_id) -> Sequence[RecordsRequestReceipt]

# a plugin the person uses, from a route behind its own sign-in
try:
    receipt = await submit_records_request(
        "my-regime", user_id, channel="my-plugin", actor=user_id
    )
except IntakeUnavailable:
    ...   # the request was NOT received: say so, and say where else to send it
```

- **The institution is never an argument.** It is the tenant the platform resolved for
  the caller (`get_tenant_or_default()`), so a plugin cannot open a request in another
  institution's register.
- **The subject is the caller's to state and the plugin's to get right.** Pass the id of
  the person who is signed in, never a value taken from a request body. The seam checks
  only that it is present and at most `SUBJECT_MAX` characters.
- **Not answering is an error, never a receipt.** No intake registered, an intake that
  raises, or one that takes longer than `INTAKE_TIMEOUT_SECONDS` (10) is
  `IntakeUnavailable` with a machine `reason` (`no_intake`, `timeout`, `failed`); the
  text of the underlying error, which can quote a row, is neither kept in the error nor
  logged. `records_intake_available(regime)` says without I/O whether anything listens.
- **A receipt shows what the person is entitled to see**: the state, the dates, whether it
  is overdue, whether identity was confirmed, and (on a submission) `already_open` when an
  earlier request of theirs still stood. Nothing the institution wrote for itself.

Core imports neither side, so a checkout with no register has no intake, and a plugin
that asks gets `IntakeUnavailable("no_intake")`.

## What this module does not do

- **It does not assess conformity.** Art. 43 is a procedure with a notified body
  or an internal-control route; `ConformityRecord` records *whether and when*
  each step happened.
- **It does not register with the EU database.** Art. 49 is an act toward the
  Commission; the registry tracks the duty and the returned id.
- **It does not produce the governance artefacts.** Technical documentation,
  the risk file, instructions for use, the FRIA, the ROPA, the DPIA and
  post-market monitoring were removed in 1.7; no replacement is shipped in this
  package.
- **It is not legal advice.** `obligations_for()` is a checklist so an operator
  does not reconstruct it by hand — not a substitute for counsel.

## Durability

The registry store defaults to in-memory: right for a framework, wrong for
production, where the inventory must outlive the process by years. Set
`COMPLIANCE_REGISTRY_DB_PATH`. Every registration and reclassification also
lands in the [audit trail](audit-trail.md) as a `compliance.*` event.

The SQLite stores (`baselith/core/compliance/persistence.py`) never run a statement on the
event loop: every public store operation makes exactly one `asyncio.to_thread`
hop that covers the whole unit of work — lock, statement, fetch, JSON decode and
model rehydration — so a compliance write cannot stall in-flight requests.
Connections stay persistent and shared (`check_same_thread=False` plus an
internal `RLock`, `PRAGMA journal_mode=WAL`); return values, exception types and
transactional behaviour are unchanged.

`SQLiteJsonStore` is the public base of those stores. A subclass names its own
table, serializes its record to a JSON-able `dict` and wraps one blocking helper
per operation: `_save` (upsert), `_add` (insert once; a second insert of the same
id raises `RecordExistsError`), `_load`, `_load_all` and `_remove`; a
read-modify-write that must not lose a concurrent writer's change calls
`_mutate` through `asyncio.to_thread`, which holds the write lock from the read
to the commit and rolls back when the change raises.

Each file is **owner-only**: the store sets it to `0600` when it opens it,
whatever the process umask says, because these are regulatory records and some
name people.
