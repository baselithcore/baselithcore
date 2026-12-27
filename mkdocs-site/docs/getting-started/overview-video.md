---
title: Overview Video
description: A 49-second video overview of BaselithCore, with a text version of every scene and a link to the page that documents it.
---

A 49-second tour of what BaselithCore adds to an agent that has to run in production: durable execution, budgets and approvals, guardrails, observability, interoperability and compliance evidence.

<!-- The generator rewrites src and href as paths relative to this source file,
     but leaves poster untouched, so poster is written relative to the built page. -->
<video class="doc-video" controls preload="metadata" playsinline poster="../../public/video/baselithcore-overview-poster.jpg">
  <source src="../public/video/baselithcore-overview.mp4" type="video/mp4">
  <track kind="captions" src="../public/video/baselithcore-overview.en.vtt" srclang="en" label="English">
  Your browser cannot play this video. <a href="../public/video/baselithcore-overview.mp4">Download it as MP4</a>.
</video>

1080p, H.264, 49 seconds, English narration over music. [Download the MP4](../public/video/baselithcore-overview.mp4) (14.6 MB) or the [captions](../public/video/baselithcore-overview.en.vtt) (WebVTT).

The narration is a synthetic voice, and the captions carry every word of it. The video also works with the sound off: what the narration says is on screen too. The sections below give the same content as text, with the time each scene starts and the page that documents it. The runs, costs and rates shown in the example panels are illustrative, not measurements.

## 0:00 — The problem

> Agents work in <del>the demo</del>. They break in production.

Then the name, **BaselithCore**, and the line the project is built around: *Agents that survive production.*

Read more: [Framework Principles](framework-principles.md).

## 0:06 — Durable execution

> Crash mid-run. Resume, don't replay.

A trip-planning run calls `plan_trip`, `search_flights`, `charge_card`, `book_hotel` and `send_itinerary`. A `SIGKILL` interrupts it while `charge_card`, a tool with a side effect, is running. The run resumes from checkpoint 2 in 0.3 seconds. The charge had already gone through, so its recorded result is read back from the tool ledger instead of charging the card again. The run then finishes the remaining steps, and the panel ends on a counter: side effects repeated, 0.

If the crash leaves it unknown whether the charge went through, the call is not repeated either: the agent is told that its outcome is unresolved. A read-only call that was in flight does run again.

- Postgres, SQLite or in-memory checkpoints.
- Replay, fork and rewind any run.
- Async runs with webhooks.

Read more: [Durable checkpointing and resume](../core-modules/orchestration.md#durable-checkpointing-resume) and the [tool ledger](../core-modules/orchestration.md#cross-process-tool-idempotency-idempotencypy).

## 0:11 — Governance

> Hard budgets. Humans in the loop.

Every request carries a budget for iterations, tool calls, tokens and USD. When the spend limit is reached, the run stops safely with a `BudgetExceededError`. A risky call, here a `refund_payment`, waits for a person to approve or reject it before it runs.

- Fail-closed when a limit is hit.
- Autonomy levels per agent and tool.
- Every decision lands in the audit log.

Read more: [Orchestration](../core-modules/orchestration.md) and [Security](../advanced/security.md).

## 0:18 — Guardrails

> Untrusted input stays untrusted.

A document returned by a tool carries a hidden instruction to send the contents of a `.env` file to an outside address. The indirect-injection scan flags it as an `ai_directive` in a hidden comment, strips it and logs the finding before the model reads it. Below it, the default limits of the code sandbox: no network, a read-only filesystem, half a CPU, 128 MB of memory and 30 seconds.

- Injection and PII screening.
- Sandboxed code execution.
- Red-team suites in CI.

Read more: [Guardrails](../core-modules/guardrails.md) and [Evaluation](../core-modules/evaluation.md).

## 0:23 — Observability

> See every step. Know what it cost.

A trace of one crew run shows each agent, model call and tool call with the cost attached, next to the `gen_ai_client_cost_usd_total` metric over time. Each step emits OpenTelemetry spans and Prometheus metrics with the real dollar cost attached, so a slow or expensive run is one query away. The dollar figure lives in the metric; the spans carry the model and its token counts, from which a trace viewer derives a cost per call. The span labels in the panel are shortened: the exported names follow the OpenTelemetry GenAI conventions, such as `chat <model>` and `execute_tool <name>`.

- OpenTelemetry traces, Grafana-ready.
- Per-request USD and token cost.
- Trajectory evals and LLM-as-judge.

Read more: [Observability](../core-modules/observability-module.md) and [Observability in production](../advanced/observability.md).

## 0:28 — Ecosystem

> Plugs into your stack.

Any major model provider, MCP and A2A interoperability, the stores you already run, and Helm or Terraform to ship it. The diagram groups them as models (Anthropic, OpenAI, Gemini, Ollama, Hugging Face), interop (MCP, A2A, AP2), ops (OpenTelemetry, Prometheus, Helm, Terraform) and data (PostgreSQL, Qdrant, pgvector, Redis, FalkorDB). Everything domain-specific is a signed plugin.

- Plugin CLI and marketplace.
- Your plugins, any licence.
- Self-hosted, no companion SaaS.

Read more: [MCP](../core-modules/mcp.md), [Plugin Development](../plugins/index.md) and [Deployment](../advanced/deployment.md).

## 0:32 — Compliance

> Evidence that writes itself.

Opt-in EU AI Act, GDPR, NIS2 and DORA primitives record their evidence while the system runs, in a hash-chained audit log. The example shows four linked records: an AI system registered and risk-classified, a data-subject request fulfilled, a 24-hour incident clock started and an ICT incident classified, followed by a check that the chain verifies and that an actor is attached to each record.

- AI-system register and risk screening.
- Incident clocks and consent records.
- Tamper-evident audit chain.

Read more: [Regulatory Compliance](../advanced/regulatory-compliance.md).

## 0:37 — A production crew in a dozen lines

The same two-agent crew as the [Quick Start](quickstart.md), installed with `uv pip install baselith-core`: a researcher and a writer, two tasks, one `crew.run(...)` call. The terminal shows each step as it finishes, then the time, tokens and cost of the run.

## 0:43 — The figures

23,000+ tests, an 85% branch-coverage floor, a stable API under Semantic Versioning since 1.0, and no companion SaaS required.

Read more: [API Stability Tiers](../advanced/api-stability.md) and [Quality Gates](../advanced/quality-gates.md).

## 0:45 — Closing

The install command, `uv pip install baselith-core`, with the links to [github.com/baselithcore/baselithcore](https://github.com/baselithcore/baselithcore) and this documentation.
