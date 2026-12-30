---
title: Compared to Other Frameworks
description: Where BaselithCore sits among agent frameworks — licence, shape and what ships in the open-source package — and when another one is the better choice
---

This page is for someone choosing a framework. It says what kind of thing
BaselithCore is, how that differs from the projects it is usually weighed
against, and when one of them fits better.

!!! note "Reviewed December 2026"
    Facts about other projects come from their public repositories and
    documentation as they stood in December 2026. They move fast and this page
    will age. If a row is wrong or out of date,
    [open an issue](https://github.com/baselithcore/baselithcore/issues/new/choose)
    — a correction with a link is merged quickly.

---

## The short version

Most agent frameworks are **libraries**: they give you an agent loop or a graph
to embed in an application you build and operate yourself, and the pieces that
turn it into a service — a production server, access control, tracing, a
control plane — come from your own code or from the vendor's hosted platform.

BaselithCore is a **self-hosted runtime**. The same package holds the agent API
and the service around it: an HTTP API, tenant-scoped storage, durable runs,
per-request budgets, human approvals, guardrails, telemetry and evaluation.
There is no hosted platform behind it and nothing held back for one.

That choice has a price, and the price is the rest of this page: a copyleft
licence, one language, more to learn on day one, and a younger project.

---

## At a glance

| Project | Licence | Language | Core abstraction | Vendor platform beside it |
| --- | --- | --- | --- | --- |
| **BaselithCore** | AGPL-3.0-only, plugins under any licence ([details](licensing.md)) | Python | Typed agents and crews on an orchestrator, extended by plugins | None |
| [LangGraph](https://github.com/langchain-ai/langgraph) | MIT | Python, TypeScript | Low-level orchestration of long-running, stateful agents as a graph | LangSmith |
| [CrewAI](https://github.com/crewAIInc/crewAI) | MIT | Python | Role-based agents in crews, plus event-driven flows | CrewAI AMP |
| [Microsoft Agent Framework](https://github.com/microsoft/agent-framework) | MIT | Python, C# | Agents plus graph-based workflows | Microsoft Foundry |
| [AG2](https://github.com/ag2ai/ag2) | Apache-2.0 | Python | Agents joined in a network of hubs and channels | Yes |
| [LlamaIndex](https://github.com/run-llama/llama_index) | MIT | Python | Data-centred agent toolkit; event-driven, step-based workflows | LlamaParse platform |
| [Pydantic AI](https://github.com/pydantic/pydantic-ai) | MIT | Python | A typed, extensible agent loop | Logfire (observability), no hosted runtime |
| [OpenAI Agents SDK](https://github.com/openai/openai-agents-python) | MIT | Python, TypeScript | Agents with instructions, tools, guardrails and handoffs | OpenAI platform |
| [Google ADK](https://github.com/google/adk-python) | Apache-2.0 | Python, Java, Go, TypeScript | Code-first agents on a graph-based execution engine | Google Cloud agent runtime |
| [Haystack](https://github.com/deepset-ai/haystack) | Apache-2.0 | Python | Modular pipelines and agent workflows | Haystack Enterprise Platform |
| [Agno](https://github.com/agno-agi/agno) | Apache-2.0 | Python | Agent SDK plus a runtime (AgentOS) | Agno control plane |

Microsoft AutoGen is not in the table: its repository is archived and names
Microsoft Agent Framework as the successor.

---

## Where the difference shows

### The service around the agent

With a library, the agent is one import and the service is your job: you choose
the web framework, write the endpoints, add authentication and decide how
tenants are kept apart. Several vendors offer that layer as a commercial
platform beside the open-source library.

BaselithCore ships it in the package: a FastAPI application
([REST API](../api/rest.md)), [authentication](../core-modules/auth.md),
[tenant-scoped data](../advanced/multi-tenancy.md) with opt-in Postgres
row-level security, [usage quotas](../core-modules/quotas.md) and an
[admin console](console.md). Google ADK and Agno also ship an API server in
their open packages; most of the others expect you to mount the agent in an
application of your own.

### Durable runs

Checkpoint and resume is no longer rare. LangGraph, CrewAI, Microsoft Agent
Framework, Google ADK and LlamaIndex workflows have their own; Pydantic AI and
the OpenAI Agents SDK hand durability to an external engine such as Temporal or
DBOS. BaselithCore has its own, with Postgres, SQLite and in-memory stores,
replay, fork and rewind — see
[Orchestration](../core-modules/orchestration.md). If you already run a
workflow engine, a framework that delegates to it may suit you better than a
second checkpoint store.

### Limits, approvals and evidence

This is where BaselithCore puts most of its weight. A request carries a
[budget](../core-modules/loops.md) for iterations, tool calls, tokens and USD;
an [autonomy policy](../core-modules/human.md) decides which actions wait for a
person; [guardrails](../core-modules/guardrails.md) treat tool output as
untrusted; and the [audit trail](../core-modules/audit-trail.md) records what
happened. Opt-in [compliance primitives](../advanced/regulatory-compliance.md)
map those records to AI Act, GDPR, NIS2 and DORA obligations. Other frameworks
have human-in-the-loop interrupts and guardrail hooks; few make budgets and
evidence part of the runtime contract.

### Observability and evaluation

BaselithCore exports [OpenTelemetry and Prometheus](../advanced/observability.md)
to whatever backend you run, with the cost in USD attached, and carries
[trajectory evaluation, LLM-as-judge and red-team suites](../core-modules/evaluation.md)
meant to run in CI. Several of the projects above also emit OpenTelemetry and
ship evaluation tools; for others, tracing and evaluation are what the vendor
platform is for.

### Interoperability

Choosing one does not exclude the others. BaselithCore is an
[MCP](../core-modules/mcp.md) client and server and an
[A2A](../core-modules/a2a.md) peer, and most of the frameworks above speak MCP,
several A2A, in the package or through an add-on. An agent built elsewhere can
be a tool or a peer of a BaselithCore deployment, and the reverse.

### Licence

Every other project in the table is MIT or Apache-2.0. BaselithCore is
AGPL-3.0-only with an exception that lets plugins carry any licence: what you
build on top stays yours, changes to the framework itself are shared with the
people who use the modified version. [Licensing in Brief](licensing.md) goes
through the cases.

---

## When another framework is the better fit

- **Your organisation cannot take an AGPL dependency**, plugin exception or not.
  Every alternative above is permissively licensed.
- **You are not writing Python.** BaselithCore's runtime is Python only; its
  [TypeScript SDK](../api/sdk.md) is an HTTP client. LangGraph, the OpenAI
  Agents SDK, Google ADK and Microsoft Agent Framework have first-class
  runtimes in other languages.
- **You want a managed service.** There is no hosted BaselithCore. If you would
  rather pay a vendor to run the server, the traces and the control plane, pick
  a framework whose vendor sells exactly that.
- **You want a small library inside an application you already have.** If the
  need is a typed agent loop in an existing service, with its own auth,
  storage and telemetry, a library such as Pydantic AI or the OpenAI Agents SDK
  asks far less of you.
- **You need explicit, low-level control of the control flow as a graph.**
  That is LangGraph's design centre. BaselithCore has a
  [workflow engine](../core-modules/workflows.md), but its default is an
  orchestrator that routes for you.
- **Your work is mostly retrieval over documents.** LlamaIndex and Haystack are
  built around that and have far more connectors.
- **You need the largest ecosystem.** BaselithCore reached 1.0 in October 2026.
  The older projects have more integrations, more tutorials and more people
  who have already hit your problem.

## When BaselithCore is

- You will **self-host**, and want the API, tenancy, durable runs, budgets,
  approvals, telemetry and evaluation in one open package rather than split
  between a library and a platform subscription.
- You operate under **regulation** and need the runtime to produce evidence,
  not only answers.
- You are building a **product with several domains or customers** on one
  runtime, and want each domain as a [plugin](../plugins/index.md) with its own
  licence behind a stable, [versioned public API](../advanced/api-stability.md).
- You accept copyleft on the framework in exchange for the guarantee that
  nothing in it is reserved for a paid tier.
