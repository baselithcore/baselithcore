---
title: Installation
description: Complete installation guide for the BaselithCore Framework
---
<!-- markdownlint-disable MD046 -->

This guide walks you through installing and configuring the framework.

---

## System Requirements

### Required

| Component | Version | Verification Command  |
| --------- | ------- | --------------------- |
| Python    | 3.12+   | `python --version`    |
| pip       | 21+     | `pip --version`       |
| FalkorDB  | latest  | `redis-cli ping`      |

### Recommended

| Component  | Version | Purpose                |
| ---------- | ------- | ---------------------- |
| PostgreSQL | 14+     | Structured persistence |
| Qdrant     | 1.6+    | Vector store for RAG   |
| Ollama     | Latest  | Local LLM              |

---

## Step-by-Step Installation

### Option A: Install via pip (Recommended for users)

```bash
pip install baselith-core
baselith init myapp           # scaffold a project, with its own .env
cd myapp
pip install -e .
ollama pull llama3.2          # the local model the generated .env names
baselith run                  # http://127.0.0.1:8000/health
```

`baselith init` writes a development `.env` into the project (mode `0600`,
git-ignored): `APP_ENV=development`, a `SECRET_KEY` and `DB_PASSWORD`
generated for that project, loopback-only `HOST` and `TRUSTED_HOSTS`, and
`LLM_PROVIDER=ollama`, the provider that needs no API key. Without it a bare
install refuses to start: an undeclared environment is treated as production
once authentication is enforced, and production requires `SECRET_KEY`,
`TRUSTED_HOSTS` and an explicit `LLM_PROVIDER`. Settings are read from the
`.env` in the directory you start the server from. PostgreSQL, Redis and Qdrant
are optional for a first run — the generated Compose file starts them
on localhost. See [`baselith init`](../api/cli.md#init---initialize-project)
for every template and the full list of generated keys; for a hosted model set
`LLM_PROVIDER`, `LLM_MODEL` and `LLM_API_KEY` in `.env`.

Install optional capabilities as needed:

```bash
# RAG / embeddings / reranking
pip install "baselith-core[rag]"

# Browser automation and JS rendering
pip install "baselith-core[browser,web]"

# Document ingestion, OCR, and spaCy enrichment
pip install "baselith-core[documents,ocr,nlp]"

# Hugging Face inference/local provider support
pip install "baselith-core[huggingface]"

# Google Gemini provider
pip install "baselith-core[gemini]"
```

The remaining extras cover narrower capabilities:

| Extra          | Enables                                                                 |
| -------------- | ----------------------------------------------------------------------- |
| `tokenizer`    | Exact `tiktoken` token counting in `baselith/core/utils/tokens.py` (a character-class heuristic is used without it) |
| `evaluation`   | `deepeval` LLM-as-judge metrics in `baselith/core/evaluation/`                    |
| `sandbox`      | Docker-backed code sandbox in `baselith/core/services/sandbox/`                   |
| `memory`       | Supermemory long-term memory backend                                     |
| `qdrant`       | Qdrant vector store backend (`VECTORSTORE_PROVIDER=qdrant`, the default). Not needed when using `pgvector` — the PostgreSQL backend has no extra Python dependency |
| `computer_use` | Screen capture and input control (`mss`, `pyautogui`, `Pillow`)          |
| `pii`          | Presidio NER-based PII redaction engine (`BASELITH_PII_ENGINE=presidio`); the regex redaction in `baselith/core/guardrails/` needs no extra |
| `bedrock`      | Anthropic provider served through AWS Bedrock (`anthropic[bedrock]`, `LLM_ANTHROPIC_BACKEND=bedrock`) |
| `vertex`       | Anthropic provider served through Google Vertex AI (`anthropic[vertex]`, `LLM_ANTHROPIC_BACKEND=vertex`) |
| `load`         | Locust load-testing harness (`tests/load/locustfile.py`)                 |
| `plugin-compat` | `defusedxml`, `email-validator`, `markdown-it-py`, `networkx`, `sse-starlette`. Core dependencies until 0.41, used by nothing in `baselith/core/` or the official plugins. A plugin that imports one should declare it itself; this extra restores the old surface in the meantime |

Every one of these is imported behind a guard: without the extra the feature reports itself unavailable instead of failing at import time.

!!! note "MinerU is not an extra"
    Up to 1.10 the `mineru` extra installed MinerU 3.x for high-fidelity OCR. That
    line needs `transformers` below 5, where known vulnerabilities
    (CVE-2026-4372, CVE-2026-5241, CVE-2026-9856) have no fix, so the extra is gone.
    OCR uses Tesseract (the `ocr` extra plus the `tesseract` and `poppler` system
    packages). See [OCR backends](../advanced/migration-guide.md#mineru-is-no-longer-an-extra)
    to keep MinerU on your own terms.

#### Enabling bundled plugins

The wheel ships the official plugins (`api_routers`, `browser_agent`,
`coding_agent`, …), but a plain install runs **none** of them: bundled plugins
are opt-in, so a fresh install exposes only the core API and `baselith doctor`
does not ask for their dependencies. The server logs the available ones at
startup. Turn one on from your project directory:

```bash
baselith plugin enable api_routers      # writes configs/plugins.yaml
pip install "baselith-core[browser]"    # plus whatever extras the plugin needs
baselith doctor                         # checks the enabled plugins' dependencies
```

or add the entry yourself:

```yaml title="configs/plugins.yaml"
api_routers:
  enabled: true
```

Restart the server to apply it. Plugins you put in your own `./plugins`
directory (or `PLUGIN_PLUGINS_PATH`) run without a config entry until the file
names any plugin — see [Plugins › Configuration](../core-modules/plugins.md#configuration).

### Option B: Clone and Install (Recommended for developers)

```bash
git clone https://github.com/baselithcore/baselithcore.git
cd baselithcore
```

### 2. Set Up Virtual Environment

=== "Linux/macOS"

    ```bash
    python -m venv .venv
    source .venv/bin/activate
    ```

=== "Windows"

    ```powershell
    python -m venv .venv
    .venv\Scripts\activate
    ```

### 3. Install Dependencies

```bash
# Base installation
pip install -e .

# With development dependencies (PEP 735 group, not an extra)
uv sync                          # or: pip install -e . --group dev  (pip >= 25.1)

# With selected optional capabilities
pip install -e ".[rag,browser,web]"
pip install -e ".[documents,ocr,nlp]"
pip install -e ".[huggingface]"
pip install -e ".[gemini,tokenizer,evaluation,sandbox]"
```

### 4. Environment Configuration

Copy the example configuration file:

```bash
cp .env.example .env
```

The template is deliberately short: it carries the credentials you must supply,
the values it sets away from the code default, and the flags whose wrong value
is a security incident. Every other setting has a working default and is listed
in the [configuration reference](configuration.md). `baselith config env`
reports any variable in your `.env` that binds nothing.

Edit `.env` with your configurations:

```env title=".env"
# === Core Settings ===
CORE_DEBUG=true
CORE_LOG_LEVEL=INFO

# === LLM Configuration ===
LLM_PROVIDER=ollama
LLM_MODEL=llama3.2
LLM_API_BASE=http://localhost:11434

# === Storage Configuration ===
POSTGRES_ENABLED=true
DB_HOST=localhost
DB_NAME=baselithcore
DB_USER=baselithcore
DB_PASSWORD=change-me-before-production

# Vector Store
VECTORSTORE_PROVIDER=qdrant
VECTORSTORE_HOST=localhost
VECTORSTORE_PORT=6333

# Cache & Queue (FalkorDB / Redis)
CACHE_BACKEND=redis
CACHE_REDIS_URL=redis://localhost:6379/1
QUEUE_REDIS_URL=redis://localhost:6379/2

# === Observability ===
TELEMETRY_ENABLED=true
TELEMETRY_OTEL_ENDPOINT=http://localhost:4317

# === Marketplace ===
# URL for discovering and downloading plugins (can be overriden for local mirrors)
MARKETPLACE_CENTRAL_URL=https://marketplace.baselithcore.xyz/api/marketplace/plugins/registry.json
# URL for official authentication and portal
MARKETPLACE_AUTH_URL=https://marketplace.baselithcore.xyz

# === Security ===
SECRET_KEY=your-secret-key-change-in-production
ALLOW_ORIGINS=["*"]
TRUSTED_HOSTS=["localhost","127.0.0.1"]
```

!!! warning "`TRUSTED_HOSTS` — the `Host` header allowlist"
    The template ships `TRUSTED_HOSTS=["localhost","127.0.0.1"]`, so a fresh copy
    answers `http://localhost:8000` and `http://127.0.0.1:8000` and rejects any other
    `Host` with **`400 Invalid host header`**. Add every name you reach the app by
    (a LAN IP, a Docker service name such as `backend`, a tunnel hostname) — the
    port is ignored, and an IPv6 literal like `[::1]` cannot be matched, so use a
    name. In production **replace** the loopback names with the hostnames your
    reverse proxy serves (e.g. `["api.example.com"]`): a loopback-only allowlist in
    production logs a startup WARNING because public traffic would get 400, and an
    empty one refuses to boot. See
    [Trusted hosts](../advanced/security.md#host-header-validation).

!!! note "Security Restriction"
    For security reasons, the plugin **publishing** destination is hardcoded to the official marketplace and cannot be overridden by `MARKETPLACE_CENTRAL_URL`.
    A plaintext `http://` registry URL is refused unless it points at a loopback host or you set `BASELITH_MARKETPLACE_ALLOW_HTTP=true` on a trusted network; a registry host that resolves to a private or internal address additionally needs `BASELITH_MARKETPLACE_ALLOW_INTERNAL=true`.
    The plugin `git_url` handed to the installer must always be `https://` — there is no override for that.

---

## FalkorDB Configuration (Redis-Compatible)

The system uses FalkorDB (or Redis) for three distinct purposes, each on a separate database:

The target database for each role is encoded in its connection URL (the trailing
`/<db-number>`), configured via dedicated environment variables:

| Database | Purpose                    | Environment variable                          |
| -------- | -------------------------- | --------------------------------------------- |
| DB 0     | Knowledge Graph (FalkorDB) | `GRAPH_DB_URL=redis://localhost:6379`         |
| DB 1     | Caching                    | `CACHE_REDIS_URL=redis://localhost:6379/1`    |
| DB 2     | Task Queue (RQ)            | `QUEUE_REDIS_URL=redis://localhost:6379/2`    |

!!! info "FalkorDB Installation"
    FalkorDB is a Redis fork that provides graph capabilities. It is used for the Knowledge Graph and as a compatible engine for Caching and Task Queues.

    === "macOS & Linux (Docker - Recommended)"
        ```bash
        docker run -d -p 6379:6379 falkordb/falkordb:latest
        ```

    === "Linux (Native)"
        Download the latest binary from the [FalkorDB Releases](https://github.com/FalkorDB/FalkorDB/releases) or build it from source.

    === "Docker Compose"
        The included `compose.yaml` automatically includes FalkorDB.

---

## LLM Configuration

The framework supports multiple LLM providers:

### Ollama (Local)

```bash
# Install Ollama
curl -fsSL https://ollama.com/install.sh | sh

# Download a model
ollama pull llama3.2

# Verify
ollama list
```

Configuration in `.env`:

```env
LLM_PROVIDER=ollama
LLM_API_BASE=http://localhost:11434
LLM_MODEL=llama3.2
```

### OpenAI (Cloud)

```env
LLM_PROVIDER=openai
LLM_OPENAI_API_KEY=sk-your-api-key
LLM_MODEL=gpt-6-luna
LLM_OPENAI_REASONING_EFFORT=none
# LLM_OPENAI_API=responses   # opt in to the Responses API; the default is chat
```

`LLM_OPENAI_API` selects the wire API of the `openai` provider: `chat` (Chat
Completions, the default) or `responses`. Read
[OpenAI Responses API](../core-modules/services.md#openai-responses-api-llm_openai_api)
before enabling the latter: it has not been exercised against the live API in
CI.

### HuggingFace (Inference API)

```env
LLM_PROVIDER=huggingface
LLM_API_KEY=hf_your-api-key
LLM_MODEL=mistralai/Mistral-7B-Instruct-v0.2
```

---

## Installation Verification

Run the diagnostic command:

```bash
baselith doctor
```

The command runs seven checks — `Environment`, `LLM Provider`, `Redis (Cache)`, `Qdrant` (reported as `Vector Store` when `VECTORSTORE_PROVIDER` is not `qdrant`), `PostgreSQL`, `GraphDB` and `Plugins` — and renders them as a Rich table. Expected output with everything running:

```text
╭──────────────────────────╮
│  🩺 Baselith-Core Doctor │
│    System Diagnostics    │
╰──────────────────────────╯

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

⏱  Completed in 0.42s
```

A failing `GraphDB` or `Plugins` check is reported as `⚠️ WARN` and does not block startup; any other failure is `❌ FAIL`, prints its resolution hint in the last column, and makes the command exit non-zero. Add `--json` for machine-readable output.

---

## Troubleshooting

??? failure "FalkorDB connection refused"
    Verify that FalkorDB is running:
    ```bash
    redis-cli ping
    # Expected output: PONG
    ```

    If it doesn't respond, start the FalkorDB container:
    ```bash
    docker start baselith-core-redis
    ```

??? failure "LLM provider not configured"
    Verify the configuration in `.env`:
    ```bash
    # For Ollama (curl defaults to http://)
    curl localhost:11434/api/tags

    # For OpenAI
    echo $LLM_API_KEY
    ```

??? failure "Import errors"
    Ensure you installed in editable mode:
    ```bash
    pip install -e .
    ```

??? failure "Permission denied errors"
    On Linux/macOS, you may need to adjust permissions:
    ```bash
    chmod +x scripts/*.sh
    ```

??? failure "Port already in use"
    If port 8000 is occupied, change it in the configuration:
    ```env
    PORT=8001
    ```

---

## Platform-Specific Notes

### macOS

- Use Homebrew for dependency management
- Ensure Xcode Command Line Tools are installed: `xcode-select --install`
- If using Apple Silicon, ensure Redis and other dependencies have ARM support

### Linux

- Some distributions may require `python3-venv`: `sudo apt install python3-venv`
- For systemd service management, see [Deployment Guide](../advanced/deployment.md)

### Windows

- Use PowerShell or Windows Terminal
- Consider using Windows Subsystem for Linux (WSL2) for better compatibility
- Redis requires WSL or Docker on Windows

---

---

## Shell Completion

The `baselith` CLI supports autocompletion for Bash and ZSH via `argcomplete`.

### 1. Installation

`argcomplete` is a base dependency of `baselith-core`, so it is already installed
with any standard install. If it is somehow missing, install it explicitly:

```bash
pip install argcomplete
```

### 2. Activation

#### Temporary (Current session)

=== "Bash"

    ```bash
    eval "$(register-python-argcomplete baselith)"
    ```

=== "ZSH"

    ```zsh
    autoload -U bashcompinit
    bashcompinit
    eval "$(register-python-argcomplete baselith)"
    ```

#### Permanent

Add the activation command to your shell profile (`~/.bashrc`, `~/.zshrc`, or `~/.bash_profile`).

Alternatively, use the global registration tool:

```bash
activate-global-python-argcomplete --user
```

---

## Next Steps

1. :material-arrow-right: **Launch the Core**: Follow the [Quick Start](quickstart.md) to start the server.
2. :material-monitor: **Open the Portal**: Navigate to `backstage-portal/` and run `yarn start` to explore your agentic ecosystem.
3. :material-puzzle: **Create a Plugin**: Follow the [First Plugin](first-plugin.md) guide to extend the framework.
