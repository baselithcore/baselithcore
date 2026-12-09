---
title: Regulatory Compliance Matrix
description: Which article maps to which module, and what the framework deliberately does not do
---
<!-- markdownlint-disable MD046 -->

A framework cannot be "compliant". Compliance attaches to a **deployed system
and the organisation running it** — the same library can be deployed inside a
fully conformant high-risk AI system or an unlawful one. What a framework can
supply is two things: the technical primitives an obligation requires, and the
**evidence** that they were used.

This page maps each obligation to the module that implements it and the tests
that hold it in place, and is explicit about the gaps. An honest matrix with
stated gaps is worth more to an auditor than a green wall of checkmarks.

Everything below is **opt-in and default-off**. See
[compliance profiles](../core-modules/compliance.md#compliance-profiles) for
turning on a coherent set and having startup verify it.

!!! warning "Removed in 1.7"
    The rows marked "Not provided" below name obligations whose code was **removed from
    `baselith-core` in 1.7, with no replacement shipped in this package**: Art. 9
    (risk management), Art. 11 + Annex IV (technical documentation), Art. 13
    (instructions for use), Art. 27 (FRIA), Art. 72 (post-market monitoring) and,
    under GDPR, Art. 30 (ROPA) and Art. 35 (DPIA) — together with the review
    sweep over them, their seven SQLite stores and the SOC 2 readiness engine.
    The AI-system inventory (Art. 5 screening, Art. 6 classification, the
    registry), the deployment-posture check, the evidence-collector seam and the
    public SQLite store base stay. Details:
    [AI Governance & Compliance](../core-modules/compliance.md) and the
    [upgrade notes](upgrade-notes.md#the-compliance-governance-artefacts-were-removed-from-baselith-core-in-17).

## EU AI Act (Regulation (EU) 2024/1689)

| Article | Obligation | Where | Tests |
| ------- | ---------- | ----- | ----- |
| **Art. 5** | Prohibited practices | `baselith/core/compliance/prohibited.py` — the eight practices, screened and audited at registration | `tests/unit/core/compliance/test_classification.py` |
| **Art. 6 + Annex I/III** | Risk classification, incl. the Art. 6(3) derogation and its profiling exception | `baselith/core/compliance/classification.py` | `test_classification.py` |
| **Art. 9** | Risk management system | ❌ **Not provided** — removed in 1.7; no replacement is shipped in this package. | — |
| **Art. 10(2)(f)/(g)** | Bias examination of data sets | `baselith/core/evaluation/fairness.py` + the **Bias Examination Gate** in CI (`scripts/run_fairness_evals.py` over `evals/fairness/`) — an empty dataset directory fails the job | `test_fairness.py`, `test_fairness_gate.py` |
| **Art. 11 + Annex IV** | Technical documentation | ❌ **Not provided** — removed in 1.7; no replacement is shipped in this package. | — |
| **Art. 12** | Automatic recording of events | `baselith/core/observability/audit.py` + `audit_chain.py` | `tests/unit/core/observability/test_audit_chain.py` |
| **Art. 13** | Transparency and instructions for use | ❌ **Not provided** — removed in 1.7; no replacement is shipped in this package. | — |
| **Art. 14** | Human oversight | `baselith/core/human/interaction.py`, checkpoints + `/approvals` API | `tests/unit/core/human/` |
| **Art. 15** | Accuracy, robustness, cybersecurity | `baselith/core/evaluation/`, `baselith/core/guardrails/`, `baselith/core/resilience/`, `baselith/core/security/` | across those suites |
| **Art. 17** | Quality management system | ❌ **Organisational** — not a code artefact. |  — |
| **Art. 18** | Keep the documentation 10 years | ❌ **Not provided** — the retention horizon went with the removed Annex IV module; holding the documentation is an ops duty. | — |
| **Art. 19 / Art. 26(6)** | Retain automatic logs ≥ 6 months | `baselith/core/config/audit.py` — 180-day default, warns below the floor | `test_audit_chain.py` |
| **Art. 27** | Fundamental rights impact assessment | ❌ **Not provided** — removed in 1.7; no replacement is shipped in this package. | — |
| **Art. 43/47/48** | Conformity assessment, EU declaration, CE marking | ⚠️ **Recorded, not performed** — `ConformityRecord` stores whether and when. | `test_ai_system_registry.py` |
| **Art. 49** | Registration in the EU database | ⚠️ **Tracked, not filed** — `registry.unregistered_with_authority()` lists open duties, including Art. 49(2) derogation cases. | `test_ai_system_registry.py` |
| **Art. 50(1)** | Inform people they interact with an AI | `baselith/core/transparency/disclosure.py` | `tests/unit/core/transparency/` |
| **Art. 50(2)/(4)** | Machine-readable marking of synthetic content | `baselith/core/transparency/provenance.py` — SHA-256 + HMAC, C2PA assertion | `tests/unit/core/transparency/` |
| **Art. 53/55** | GPAI model obligations | ❌ **Out of scope** — applies to model providers. The classifier recognises the category and lists the duties; training-data summaries and copyright policies are the model provider's artefacts. | `test_classification.py` |
| **Art. 72** | Post-market monitoring | ❌ **Not provided** — removed in 1.7; no replacement is shipped in this package. | — |
| **Art. 73** | Serious incident reporting | `baselith/core/incidents/ai_act.py` + `ai_act_service.py` — the 2/10/15-day category-dependent clock | `tests/unit/core/incidents/test_ai_act_incidents.py` |

**Not implemented, by design:** watermarking at the logit level (SynthID-style)
and full C2PA manifest embedding (JUMBF/COSE) — the first happens inside the
model provider, the second needs media-format tooling. `ProvenanceTag` emits a
C2PA-shaped assertion a deployer can promote into a manifest.

## NIS2 (Directive (EU) 2022/2555)

| Article | Obligation | Where |
| ------- | ---------- | ----- |
| **Art. 21(2)(a)** | Risk analysis and information system security policies | ⚠️ Organisational; `baselith/core/config/security.py` carries the technical settings |
| **Art. 21(2)(b)** | Incident handling | `baselith/core/incidents/` + the [audit trail](../core-modules/audit-trail.md) as the evidence behind each filing |
| **Art. 21(2)(c)** | Business continuity, backup, crisis management | ❌ **Operational** — see [runbooks](runbooks.md) and [deployment](deployment.md) |
| **Art. 21(2)(d)/(e)** | Supply chain security, secure development | SBOM (CycloneDX), `pip-audit`, `bandit`, Semgrep and Trivy in CI; plugin `integrity_sha256` + `BASELITH_REQUIRE_SIGNED_PLUGINS` |
| **Art. 21(2)(g)** | Cyber hygiene and training | ❌ **Organisational** |
| **Art. 21(2)(h)** | Cryptography policy | `baselith/core/security/encryption.py`, `baselith/core/tenancy/encryption.py`, TLS/HSTS settings |
| **Art. 21(2)(i)/(j)** | Access control, MFA | `baselith/core/auth/` (OIDC, scopes, API keys), `baselith/core/auth/mfa.py` (TOTP) |
| **Art. 23** | Incident reporting: 24h / 72h / one month | `baselith/core/incidents/service.py` |

## GDPR (Regulation (EU) 2016/679)

| Article | Obligation | Where |
| ------- | ---------- | ----- |
| **Art. 5(1)(e)** | Storage limitation | `baselith/core/privacy/scheduler.py` — enforced daily sweep, not merely available |
| **Art. 5(2)** | Accountability | [Audit trail](../core-modules/audit-trail.md) |
| **Art. 7** | Consent and its proof | `baselith/core/privacy/consent.py` — append-only record chain, withdrawal as a new state, durable via `PRIVACY_CONSENT_DB_PATH` |
| **Art. 15 / 20** | Access and portability | `baselith/core/privacy/service.py` (`export_subject`) |
| **Art. 16** | Rectification | `baselith/core/privacy/service.py` (`rectify_subject`); providers that cannot comply are named, not skipped |
| **Art. 17** | Erasure | `baselith/core/privacy/service.py` (`erase_subject`); durable run state through `baselith/core/privacy/run_state.py`. [What it reaches and what it does not](../core-modules/privacy.md#erasure-coverage) |
| **Art. 18** | Restriction of processing | `baselith/core/privacy/service.py` (`restrict_subject`) |
| **Art. 21** | Objection | `baselith/core/privacy/service.py` (`record_objection`) — direct-marketing objections are absolute |
| **Art. 22** | Automated decision-making safeguards | `baselith/core/privacy/automated_decisions.py` — scope test, Art. 22(2) grounds, the three Art. 22(3) channels, and the Art. 15(1)(h) disclosure |
| **Art. 25 / 32** | Data protection by design, security of processing | `baselith/core/security/`, `baselith/core/tenancy/`, `baselith/core/middleware/` |
| **Art. 28** | Processor contracts and sub-processors | ❌ **Organisational** |
| **Art. 30** | Records of processing activities | ❌ **Not provided** — removed in 1.7; no replacement is shipped in this package. |
| **Art. 33 / 34** | Breach notification (72h) and communication to subjects | `baselith/core/incidents/gdpr.py` + `gdpr_service.py` |
| **Art. 35** | Data protection impact assessment | ❌ **Not provided** — removed in 1.7; no replacement is shipped in this package. |
| **Art. 36** | Prior consultation | ❌ **Not provided** — removed in 1.7; no replacement is shipped in this package. |
| **Art. 44–49** | International transfers | ⚠️ **Not provided** — the register that recorded destination and safeguard was removed in 1.7; there is no data-residency enforcement |

## DORA (Regulation (EU) 2022/2554)

| Article | Obligation | Where |
| ------- | ---------- | ----- |
| **Art. 19** | Major ICT-incident reporting (4h / 72h / one month) | `baselith/core/incidents/dora.py` + `dora_service.py` |
| **Art. 28/29** | Register of information, concentration risk | `baselith/core/thirdparty/` |

## What remains the operator's job

No amount of framework work discharges these:

- **AI literacy** (AI Act Art. 4) and staff training (NIS2 Art. 21(2)(g)).
- **Quality management system** (Art. 17) and **conformity assessment**
  (Art. 43) — a procedure, possibly with a notified body.
- **EU declaration of conformity** (Art. 47), **CE marking** (Art. 48), and
  **registration in the EU database** (Art. 49) — acts toward authorities.
- **Designating** a DPO, an authorised representative, and registering as a
  NIS2 entity.
- **Filing** every notification. The framework produces the record and makes the
  clock visible; no subsystem here transmits anything to an authority.
- **Judging substance.** A completed assessment can still be a bad one.
  Completeness is checkable, adequacy is not.

## Reading the records

With `COMPLIANCE_ENABLED` the inventory is reachable over HTTP at `/compliance`,
gated by the `compliance:manage` scope — the registered systems and their
obligations, the open Art. 49 duties, the Art. 22 automated-decision register,
the profile report and an audit-chain verification endpoint. See the
[module documentation](../core-modules/compliance.md#admin-api).

## Verifying your own deployment

```bash
export BASELITH_COMPLIANCE_PROFILE=ai-act-high-risk
export BASELITH_COMPLIANCE_PROFILE_STRICT=true
python backend.py     # fails fast, listing each gap with the article behind it
```

The profile checks the settings of what this package provides. The obligations
the matrix above marks *Not provided* (Art. 9, 11, 13, 27, 72, the ROPA and the
DPIA) are not evaluated, so a satisfied report says nothing about them. Whatever
provides them adds its own requirements to the same report; see
[adding requirements to a posture](../core-modules/compliance.md#adding-requirements-to-a-posture).

```python
from baselith.core.compliance import ComplianceProfile, evaluate_profile
from baselith.core.observability.audit_setup import get_durable_audit_sink

report = evaluate_profile(ComplianceProfile.AI_ACT_HIGH_RISK)
print(report.to_dict())

# Is the audit trail intact? The durable sink only exists when AUDIT_DB_PATH
# is set (get_durable_audit_sink() returns None otherwise).
sink = get_durable_audit_sink()
if sink is not None:
    print(sink.verify_chain().to_dict())
```

To copy the trail off the host (a copy the host cannot rewrite), read it with the
sequence cursor described in
[Audit Trail](../core-modules/audit-trail.md#shipping-the-trail-out-a-cursor-for-exporters).
