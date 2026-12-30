---
title: Home
description: BaselithCore helps teams ship multi-agent applications to production without building the orchestration, memory and safety controls from scratch.
hide:
  - navigation
  - toc
---

<!-- markdownlint-disable MD046 MD025 -->

<div class="hero" markdown>

<div class="hero-content" markdown>

<span class="hero-label">Open source · Self-hosted · Python</span>

# <span class="brand-name">BaselithCore<span class="brand-dot">.</span></span>

**BaselithCore helps teams ship multi-agent applications to production without building the orchestration, memory and safety controls from scratch.** It is a self-hosted Python framework: durable execution, enforced budgets, observability and compliance evidence are built into the runtime, and everything domain-specific is a plugin.

<div class="hero-highlights" markdown>
<span class="highlight-item">:octicons-check-circle-fill-16: Durable execution</span>
<span class="highlight-item">:octicons-check-circle-fill-16: Budgets and approvals</span>
<span class="highlight-item">:octicons-check-circle-fill-16: Plugin Architecture</span>
</div>

[:octicons-rocket-24: Get Started](getting-started/index.md){ .md-button .md-button--primary }
[:octicons-book-24: Explore Architecture](architecture/index.md){ .md-button }
[:octicons-zap-24: Connect to MCP](core-modules/mcp.md){ .md-button .md-button--mcp }
[:octicons-mark-github-16: View on GitHub](https://github.com/baselithcore/baselithcore){ .md-button .md-button--outline }

</div>

<div class="hero-visual" markdown>

<div class="visual-card" markdown>

<div class="terminal-header">
<span class="terminal-dot red"></span>
<span class="terminal-dot yellow"></span>
<span class="terminal-dot green"></span>
<span class="terminal-title">baselith-core</span>
</div>

```python
import asyncio
from baselith import Agent, Crew, Task

researcher = Agent(system_prompt="You are a meticulous researcher.")
writer = Agent(system_prompt="You write crisp executive summaries.")

crew = Crew(agents=[researcher, writer], tasks=[
    Task("Research {topic} and list the key facts.", agent=researcher),
    Task("Write a summary from the research.", agent=writer),
])


async def main() -> None:
    result = await crew.run(inputs={"topic": "vector databases"})
    print(result.final)


asyncio.run(main())
```

</div>

</div>

</div>

---

## What you get

[Watch the 90-second overview](getting-started/overview-video.md) to follow one order through a self-hosted team of agents, from plugin setup and task assignment to crash recovery and human approval. [Run the examples](getting-started/overview-video.md#try-the-overview-demo) without a model key.

Getting an agent to work in a demo is the easy part. Surviving a crash, staying inside a budget, treating tool output as untrusted and leaving evidence of what happened is what every team ends up writing again. BaselithCore builds those properties into the runtime:

<div class="feature-grid" markdown>

<div class="feature-card" markdown>

### :material-sitemap: Orchestration

Typed agents and crews (sequential, parallel or manager-led), routing, planning and verifier-owned loops. See [Orchestration](core-modules/orchestration.md) and [Loops](core-modules/loops.md).

</div>

<div class="feature-card" markdown>

### :material-memory: Memory and retrieval

Short-, mid- and long-term memory with automatic consolidation, hybrid search and a full RAG pipeline on Qdrant or pgvector. See [Memory](core-modules/memory.md).

</div>

<div class="feature-card" markdown>

### :material-restore: Durable execution

Runs are checkpointed, so a process killed mid-run resumes without repeating a side effect. Replay, fork and rewind a run from its state history. See [Orchestration](core-modules/orchestration.md).

</div>

<div class="feature-card" markdown>

### :material-shield-check: Safety controls

Per-request budgets for iterations, tool calls, tokens and USD, human approvals, prompt-injection guardrails and sandboxed code, fail-closed by default. Opt-in compliance primitives write their evidence while the system runs. See [Guardrails](core-modules/guardrails.md) and [Security](advanced/security.md).

</div>

<div class="feature-card" markdown>

### :material-eye: Observability and evaluation

OpenTelemetry and Prometheus with the real cost attached, plus trajectory evals, LLM-as-judge and red-teaming in CI. See [Observability](core-modules/observability-module.md) and [Evaluation](core-modules/evaluation.md).

</div>

<div class="feature-card" markdown>

### :material-puzzle: Plugins and interoperability

Everything domain-specific is a plugin, so the core stays domain-agnostic. MCP and A2A are built in. See [Plugins](core-modules/plugins.md) and [MCP](core-modules/mcp.md).

</div>

</div>

---

## Core Modules

The framework is organized into over 30 specialized modules across several core areas:

=== "Infrastructure"

    <div class="module-grid" markdown>
    <a href="core-modules/di/" class="module-card">
      <div class="module-header">
        <div class="module-icon">:material-needle:</div>
        <h4>Dependency Injection</h4>
      </div>
      <div class="module-path">baselith/core/di</div>
    </a>
    <a href="core-modules/config/" class="module-card">
      <div class="module-header">
        <div class="module-icon">:material-cog:</div>
        <h4>Configuration</h4>
      </div>
      <div class="module-path">baselith/core/config</div>
    </a>
    <a href="core-modules/resilience/" class="module-card">
      <div class="module-header">
        <div class="module-icon">:material-shield-half-full:</div>
        <h4>Resilience</h4>
      </div>
      <div class="module-path">baselith/core/resilience</div>
    </a>
    <a href="core-modules/events/" class="module-card">
      <div class="module-header">
        <div class="module-icon">:material-flash:</div>
        <h4>Event System</h4>
      </div>
      <div class="module-path">baselith/core/events</div>
    </a>
    <a href="core-modules/auth/" class="module-card">
      <div class="module-header">
        <div class="module-icon">:material-lock:</div>
        <h4>Authentication & Auth</h4>
      </div>
      <div class="module-path">baselith/core/auth</div>
    </a>
    <a href="core-modules/prompts/" class="module-card">
      <div class="module-header">
        <div class="module-icon">:material-file-document-edit:</div>
        <h4>Prompt Registry</h4>
      </div>
      <div class="module-path">baselith/core/prompts</div>
    </a>
    <a href="core-modules/webhooks/" class="module-card">
      <div class="module-header">
        <div class="module-icon">:material-webhook:</div>
        <h4>Webhooks</h4>
      </div>
      <div class="module-path">baselith/core/webhooks</div>
    </a>
    <a href="core-modules/quotas/" class="module-card">
      <div class="module-header">
        <div class="module-icon">:material-speedometer:</div>
        <h4>Usage Quotas</h4>
      </div>
      <div class="module-path">baselith/core/quotas</div>
    </a>
    <a href="core-modules/privacy/" class="module-card">
      <div class="module-header">
        <div class="module-icon">:material-shield-account:</div>
        <h4>Privacy & DSR</h4>
      </div>
      <div class="module-path">baselith/core/privacy</div>
    </a>
    <a href="core-modules/observability-module/" class="module-card">
      <div class="module-header">
        <div class="module-icon">:material-eye:</div>
        <h4>Observability</h4>
      </div>
      <div class="module-path">baselith/core/observability</div>
    </a>
    <a href="core-modules/nlp/" class="module-card">
      <div class="module-header">
        <div class="module-icon">:material-text-recognition:</div>
        <h4>NLP Utilities</h4>
      </div>
      <div class="module-path">baselith/core/nlp</div>
    </a>
    <a href="core-modules/cache/" class="module-card">
      <div class="module-header">
        <div class="module-icon">:material-cached:</div>
        <h4>Caching System</h4>
      </div>
      <div class="module-path">baselith/core/cache</div>
    </a>
    <a href="core-modules/lifecycle/" class="module-card">
      <div class="module-header">
        <div class="module-icon">:material-state-machine:</div>
        <h4>Lifecycle Management</h4>
      </div>
      <div class="module-path">baselith/core/lifecycle</div>
    </a>
    </div>

=== "Orchestration"

    <div class="module-grid" markdown>
    <a href="core-modules/orchestration/" class="module-card">
      <div class="module-header">
        <div class="module-icon">:material-transit-connection-variant:</div>
        <h4>Orchestration</h4>
      </div>
      <div class="module-path">baselith/core/orchestration</div>
    </a>
    <a href="core-modules/prioritization/" class="module-card">
      <div class="module-header">
        <div class="module-icon">:material-sort:</div>
        <h4>Prioritization</h4>
      </div>
      <div class="module-path">baselith/core/prioritization</div>
    </a>
    <a href="core-modules/workflows/" class="module-card">
      <div class="module-header">
        <div class="module-icon">:material-sitemap:</div>
        <h4>Workflows</h4>
      </div>
      <div class="module-path">baselith/core/workflows</div>
    </a>
    <a href="core-modules/planning/" class="module-card">
      <div class="module-header">
        <div class="module-icon">:material-view-list:</div>
        <h4>Planning</h4>
      </div>
      <div class="module-path">baselith/core/planning</div>
    </a>
    <a href="core-modules/plugins/" class="module-card">
      <div class="module-header">
        <div class="module-icon">:material-puzzle-outline:</div>
        <h4>Plugin System</h4>
      </div>
      <div class="module-path">baselith/core/plugins</div>
    </a>
    <a href="core-modules/task-queue/" class="module-card">
      <div class="module-header">
        <div class="module-icon">:material-format-list-checks:</div>
        <h4>Task Queue</h4>
      </div>
      <div class="module-path">baselith/core/task_queue</div>
    </a>
    <a href="core-modules/chat/" class="module-card">
      <div class="module-header">
        <div class="module-icon">:material-chat:</div>
        <h4>Chat & RAG Workflow</h4>
      </div>
      <div class="module-path">baselith/core/chat</div>
    </a>
    </div>

=== "Memory & Data"

    <div class="module-grid" markdown>
    <a href="core-modules/memory/" class="module-card">
      <div class="module-header">
        <div class="module-icon">:material-memory:</div>
        <h4>Memory System</h4>
      </div>
      <div class="module-path">baselith/core/memory</div>
    </a>
    <a href="core-modules/hierarchical-memory/" class="module-card">
      <div class="module-header">
        <div class="module-icon">:material-file-tree:</div>
        <h4>Hierarchical Memory</h4>
      </div>
      <div class="module-path">baselith/core/memory</div>
    </a>
    <a href="core-modules/services/" class="module-card">
      <div class="module-header">
        <div class="module-icon">:material-server-network:</div>
        <h4>Services</h4>
      </div>
      <div class="module-path">baselith/core/services</div>
    </a>
    <a href="core-modules/storage/" class="module-card">
      <div class="module-header">
        <div class="module-icon">:material-database:</div>
        <h4>Storage Layer</h4>
      </div>
      <div class="module-path">baselith/core/storage</div>
    </a>
    <a href="core-modules/db/" class="module-card">
      <div class="module-header">
        <div class="module-icon">:material-database-search:</div>
        <h4>Database Layer</h4>
      </div>
      <div class="module-path">baselith/core/db</div>
    </a>
    </div>

=== "Agentic AI"

    <div class="module-grid" markdown>
    <a href="core-modules/reasoning/" class="module-card">
      <div class="module-header">
        <div class="module-icon">:material-brain:</div>
        <h4>Reasoning</h4>
      </div>
      <div class="module-path">baselith/core/reasoning</div>
    </a>
    <a href="core-modules/reflection/" class="module-card">
      <div class="module-header">
        <div class="module-icon">:material-mirror:</div>
        <h4>Reflection</h4>
      </div>
      <div class="module-path">baselith/core/reflection</div>
    </a>
    <a href="core-modules/swarm/" class="module-card">
      <div class="module-header">
        <div class="module-icon">:material-bee:</div>
        <h4>Swarm Intelligence</h4>
      </div>
      <div class="module-path">baselith/core/swarm</div>
    </a>
    <a href="core-modules/guardrails/" class="module-card">
      <div class="module-header">
        <div class="module-icon">:material-shield-check:</div>
        <h4>Guardrails</h4>
      </div>
      <div class="module-path">baselith/core/guardrails</div>
    </a>
    <a href="core-modules/agents/" class="module-card">
      <div class="module-header">
        <div class="module-icon">:material-robot-outline:</div>
        <h4>Official Agent Plugins</h4>
      </div>
      <div class="module-path">baselith/plugins/browser_agent + baselith/plugins/coding_agent</div>
    </a>
    </div>

=== "World & Meta"

    <div class="module-grid" markdown>
    <a href="core-modules/world-model/" class="module-card">
      <div class="module-header">
        <div class="module-icon">:material-earth:</div>
        <h4>World Model</h4>
      </div>
      <div class="module-path">baselith/core/world_model</div>
    </a>
    <a href="core-modules/exploration/" class="module-card">
      <div class="module-header">
        <div class="module-icon">:material-compass:</div>
        <h4>Exploration</h4>
      </div>
      <div class="module-path">baselith/core/exploration</div>
    </a>
    <a href="core-modules/adversarial/" class="module-card">
      <div class="module-header">
        <div class="module-icon">:material-sword:</div>
        <h4>Adversarial</h4>
      </div>
      <div class="module-path">baselith/core/adversarial</div>
    </a>
    <a href="core-modules/personas/" class="module-card">
      <div class="module-header">
        <div class="module-icon">:material-account-box:</div>
        <h4>Personas</h4>
      </div>
      <div class="module-path">baselith/core/personas</div>
    </a>
    <a href="core-modules/meta/" class="module-card">
      <div class="module-header">
        <div class="module-icon">:material-account-group:</div>
        <h4>Meta-Agent</h4>
      </div>
      <div class="module-path">baselith/core/meta</div>
    </a>
    </div>

=== "Learning & Eval"

    <div class="module-grid" markdown>
    <a href="core-modules/evaluation/" class="module-card">
      <div class="module-header">
        <div class="module-icon">:material-chart-bar:</div>
        <h4>Evaluation</h4>
      </div>
      <div class="module-path">baselith/core/evaluation</div>
    </a>
    <a href="core-modules/learning/" class="module-card">
      <div class="module-header">
        <div class="module-icon">:material-reload:</div>
        <h4>Learning Loop</h4>
      </div>
      <div class="module-path">baselith/core/learning</div>
    </a>
    <a href="core-modules/finetuning/" class="module-card">
      <div class="module-header">
        <div class="module-icon">:material-tune:</div>
        <h4>Auto Fine-Tuning</h4>
      </div>
      <div class="module-path">baselith/core/finetuning</div>
    </a>
    </div>

=== "Integration"

    <div class="module-grid" markdown>
    <a href="core-modules/a2a/" class="module-card">
      <div class="module-header">
        <div class="module-icon">:material-connection:</div>
        <h4>A2A Protocol</h4>
      </div>
      <div class="module-path">baselith/core/a2a</div>
    </a>
    <a href="core-modules/mcp/" class="module-card">
      <div class="module-header">
        <div class="module-icon">:material-tools:</div>
        <h4>MCP Integration</h4>
      </div>
      <div class="module-path">baselith/core/mcp</div>
    </a>
    <a href="core-modules/human/" class="module-card">
      <div class="module-header">
        <div class="module-icon">:material-account-hard-hat:</div>
        <h4>Human-in-the-Loop</h4>
      </div>
      <div class="module-path">baselith/core/human</div>
    </a>
    </div>

---

## Quick Start

=== "1. Installation"

    **Option 1: Install via pip (Recommended)**

    ```bash
    pip install baselith-core
    ```

    **Option 2: Clone for development**

    ```bash
    git clone https://github.com/baselithcore/baselithcore.git
    cd baselithcore
    pip install -e .
    ```

=== "2. Configuration"

    ```bash
    # Copy example configuration
    cp .env.example .env

    # Edit required variables in .env:
    # - LLM_PROVIDER=ollama              (or openai / anthropic / huggingface / gemini)
    # - LLM_API_BASE=http://localhost:11434   (endpoint of the default provider)
    # - LLM_API_KEY=your_key_here        (cloud providers)
    # - CACHE_REDIS_URL=redis://localhost:6379/1
    ```

=== "3. Verification"

    ```bash
    # Verify your installation
    baselith doctor
    ```

    **Expected Output** (a Rich table with one row per check):
    ```text
    ┏━━━━━━━━━━┳━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━┓
    ┃  Status  ┃ Component     ┃ Message                            ┃ Details/Resolution  ┃
    ┡━━━━━━━━━━╇━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━┩
    │ ✅ PASS  │ Environment   │ Found config at .env               │                     │
    │ ✅ PASS  │ LLM Provider  │ Ollama connected (localhost:11434) │                     │
    │ ✅ PASS  │ Redis (Cache) │ Connected (localhost:6379)         │                     │
    │ ✅ PASS  │ Qdrant        │ Connected (localhost:6333)         │                     │
    │ ✅ PASS  │ PostgreSQL    │ Connected (localhost:5432)         │                     │
    │ ✅ PASS  │ GraphDB       │ Connected (localhost:6379)         │                     │
    │ ✅ PASS  │ Plugins       │ 11 plugin(s) found                 │                     │
    └──────────┴───────────────┴────────────────────────────────────┴─────────────────────┘

    Results: 7 passed

    ✅ System ready! Run: baselith run
    ```

=== "4. Launch"

    ```bash
    # Start the development server
    baselith run
    ```

    The server will be available at [http://localhost:8000](http://localhost:8000).
    Explore the API docs at [http://localhost:8000/docs](http://localhost:8000/docs).

---

## High-Level Architecture

```mermaid
graph TB
    subgraph Client["Client Layer"]
        UI[Web UI]
        API[REST API]
        CLI[CLI]
    end

    subgraph Core["Core Framework"]
        Orch[Orchestrator]
        DI[DI Container]

        subgraph Services["Core Services"]
            LLM[LLM Service]
            VS[VectorStore]
            Memory[Memory Manager]
        end

        subgraph Patterns["Agentic Patterns"]
            Reasoning[Reasoning Engine]
            Reflection[Reflection Loop]
            Swarm[Swarm Colony]
        end
    end

    subgraph Plugins["Plugin Layer"]
        P1[Domain Plugin A]
        P2[Domain Plugin B]
        P3[Domain Plugin C]
    end

    Client --> Core
    Core --> Plugins
    Orch --> Services
    Orch --> Patterns
```

---

## Design Principles

!!! tip "Sacred Core"
    The `baselith/core/` directory contains **only** domain-agnostic logic. Never insert domain-specific logic into the core.

!!! tip "Plugin-First"
    Any domain-specific functionality must be implemented as a plugin.

!!! tip "Async by Default"
    All I/O operations are asynchronous. Blocking I/O is prohibited.

!!! tip "Security by Design"
    Input validation, sanitization, and no hardcoded secrets are mandatory.

---

## Who Should Use This Framework

BaselithCore is designed for:

- **Enterprise Development Teams** building production-grade AI agent systems
- **AI Engineers** requiring advanced agentic patterns (reasoning, reflection, swarm intelligence)
- **Platform Architects** building multi-tenant agent platforms
- **Researchers** exploring agent coordination and orchestration patterns

### Key Use Cases

- Custom AI assistants with specialized domain knowledge
- Multi-agent workflows requiring coordination and task decomposition
- Enterprise applications with compliance and security requirements
- Scalable agent systems requiring observability and resilience

---

## Next Steps

<div class="feature-grid" markdown>

<div class="feature-card" markdown>

### :material-rocket-launch: Getting Started

Begin with [installation](getting-started/installation.md) and the [quick start guide](getting-started/quickstart.md).

</div>

<div class="feature-card" markdown>

### :material-puzzle-plus: Create a Plugin

Follow the tutorial to [create your first plugin](getting-started/first-plugin.md).

</div>

<div class="feature-card" markdown>

### :material-book-open-variant: Deep Dive

Explore the [architecture](architecture/overview.md) and [core modules](core-modules/index.md).

</div>

</div>
