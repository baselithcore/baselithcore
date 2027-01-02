---
title: CLI Commands
description: Command line interface commands
---

The framework's **Command Line Interface (CLI)** provides tools to manage the system lifecycle, plugins, work queues, cache, and more. It facilitates development, debugging, and administration operations without directly interacting with the REST API.

---

## Command Menu

The CLI provides a categorized menu powered by Rich for enhanced developer experience.

```bash
baselith --help
baselith --format json <command>  # Global output formatting
```

**Output**:

```text
██████╗  █████╗ ███████╗███████╗██╗     ██╗████████╗██╗  ██╗ ██████╗  ██████╗ ██████╗ ███████╗
 ██╔══██╗██╔══██╗██╔════╝██╔════╝██║     ██║╚══██╔══╝██║  ██║██╔════╝ ██╔═══██╗██╔══██╗██╔════╝
 ██████╔╝███████║███████╗█████╗  ██║     ██║   ██║   ███████║██║      ██║   ██║██████╔╝█████╗
 ██╔══██╗██╔══██║╚════██║██╔══╝  ██║     ██║   ██║   ██╔══██║██║      ██║   ██║██╔══██╗██╔══╝
 ██████╔╝██║  ██║███████║███████╗███████╗██║   ██║   ██║  ██║╚██████╗ ╚██████╔╝██║  ██║███████╗ ██╗
 ╚═════╝ ╚═╝  ╚═╝╚══════╝╚══════╝╚══════╝╚═╝   ╚═╝   ╚═╝  ╚═╝ ╚═════╝  ╚═════╝ ╚═╝  ╚═╝╚══════╝ ╚═╝
  Multi-Agent, Plugin-First Framework  •  v0.36.0  •  https://baselithcore.xyz

╭──────────────────────────────────────── Command Menu ────────────────────────────────────────╮
│   SCAFFOLDING               init            Bootstrap a new project                          │
│                             setup           Prepare a BaselithCore environment               │
│                             plugin          Manage framework plugins                         │
│   DEVELOPMENT               run             Start the development server                     │
│                             up              Download and start the complete Docker runtime   │
│                             shell           Start interactive shell                          │
│                             docs            Generate documentation                           │
│                             workflow        Validate, run and manage workflow definitions    │
│   SYSTEM & HEALTH           doctor          Run system diagnostics                           │
│                             verify          Verify environment configuration                 │
│                             info            View system dashboard                            │
│                             config          Manage configuration                             │
│   INFRASTRUCTURE            db              Manage database systems                          │
│                             cache           Manage Redis cache                               │
│                             queue           Manage task queues                               │
│                             ledger          List and settle tool calls with unknown outcome   │
│                             vectorstore     Manage vector store collections                  │
│                             plugin-updater  Run and operate the one-click plugin updater     │
│   QUALITY & TESTS           test            Run test suite                                   │
│                             lint            Run code linters                                 │
╰──────────────────────────────────────────────────────────────────────────────────────────────╯

Usage: baselith <command>
Use baselith <command> --help for detailed info on any command.

──────────────────────────── Quick Start ─────────────────────────────
  Bootstrap a new project           baselith init my-app
  Check system health               baselith doctor
  Start dev server                  baselith run
  Run the test suite                baselith test
```

---

## Global Options

The framework supports global flags that modify the behavior of all commands.

| Flag        | Description                                                                                            |
| ----------- | ------------------------------------------------------------------------------------------------------ |
| `--format`  | Set the output format: `text` (default, beautiful Rich output) or `json` (machine-readable for CI/CD). Accepted before or after any (sub)command. |
| `--version` | Show the framework version.                                                                            |
| `--help`, `-h` | Show the categorized command menu.                                                                  |

!!! tip "JSON for CI/CD"
    When using `--format json`, all logical output is emitted as a single JSON object to `stdout`. This is the professional standard for automation and pipeline integration. `--format` is the only output-shaping global flag — there is no global `--verbose` flag.

### Log verbosity

A command's output is a user interface — tables, panels, prompts — so the CLI
configures logging for itself and keeps the console at `WARNING`. Library log
records stay out of the way of what you asked for.

Two environment variables override that, and are read from the environment or
`.env`:

| Variable            | Effect                                                                                          |
| ------------------- | ----------------------------------------------------------------------------------------------- |
| `LOG_LEVEL_CONSOLE` | Set the console level explicitly — `DEBUG` to see the framework's own records, `ERROR` to see almost nothing. Naming `INFO` gets you `INFO`; leaving it unset gets you `WARNING`, not the `INFO` a server defaults to. |
| `LOG_JSON`          | `true` renders those records as JSON instead of the readable console format. Unset means readable, whatever a server-side configuration would do. |

```bash
baselith plugin validate my_plugin                      # just the report
LOG_LEVEL_CONSOLE=DEBUG baselith plugin validate my_plugin   # and the plumbing
```

This is separate from `--format`: `--format json` shapes the command's *result*,
`LOG_JSON` shapes the *log records* around it.

### A command that fails to load

A broken command never takes the whole CLI down: it is left out of the menu and
the others keep working. It is not left out silently — every invocation prints
one line to stderr, such as
`baselith: warning: command 'docs' unavailable (ImportError); set BASELITH_CLI_DEBUG=1 for details`.
`BASELITH_CLI_DEBUG=1` adds the full exception, and also reports plugin CLIs
(`plugins/<name>/cli.py`) that failed to register, which stay quiet otherwise.

### Tenant scope under row-level security

With `DB_RLS_ENABLED=true` most commands run inside
[`system_tenant_scope()`](../advanced/multi-tenancy.md#system-tenant-scope);
the exempt ones are listed under
[Multi-Tenancy](../advanced/multi-tenancy.md#cli-commands-that-deliberately-run-unbound).
Whether RLS is on is read from the storage settings, and the database pool
module is loaded only when it is: with RLS off, dispatching a scoped command
(`info`, `docs`, `update status`) does not import the database driver and its
pool. Storage settings that cannot be read count as RLS off, and the first
real database touch reports the configuration error.

---

## General

### `doctor` - System Diagnostics

Verify system health, checking connections to external services and configuration.

```bash
baselith doctor
```

**Options**:

| Flag            | Description                                                          |
| --------------- | -------------------------------------------------------------------- |
| `--json`        | Emit machine-readable JSON output for CI/CD pipelines                |
| `--format json` | Same output, through the global formatting flag                      |
| `--fix`         | Apply the safe local repairs: create `.env` and the data directories |
| `--core-only`   | Skip the three plugin checks and validate only the core runtime      |

`--fix` is deliberately narrow: it creates `.env` from `.env.example` (falling
back to `configs/.env.base`) and creates the missing data directories. It never
starts a service, never installs a dependency and never recovers a credential
from a running container.

A failed check carries the command that fixes it in its Details column. Those
hints name the backing store they need — for the bundled stack that is
`docker compose up -d postgres redis qdrant` from `compose.yaml`, the Compose v2
command (`docker-compose`, the v1 Python wrapper, is deprecated and the hints no
longer suggest it). The environment check is the one exception: it accepts
configuration from the environment as readily as from a `.env` file, because a
container deployment injects a ConfigMap and Secret through `envFrom` and has
deliberately no file on disk.

**Checks**: project runtime (Python, Docker, core dependencies, `.env`, data
directories), infrastructure (LLM provider, Redis, Qdrant, PostgreSQL, GraphDB),
runtime configuration (telemetry, migrations mode) and plugin readiness
(plugins, plugin dependencies, plugin frontends). The last three are the ones
`--core-only` skips. `DB Migrations` first loads the packaged Alembic scripts
and **fails** when they cannot be located or a revision does not load — an
installation without its migrations cannot create its schema, whatever the
startup mode says; when they load, it names the head revision.

*Plugin Frontends* reads each manifest's `frontend` block and checks that the
declared build output is on disk, resolving it the way the Docker installer
does: `path` against the plugin directory (default `ui`), then `output_dir`
against `path` (default `dist`); the older `dist`/`dist_path` spellings stay
relative to the plugin directory. A plugin that declares no `frontend` block is
not checked, so a UI plugin only gets the unbuilt-SPA warning once it declares
its build contract.

**Example Output** (a host with Qdrant and PostgreSQL down, dependency list
elided):

```text
╭─────────────────────────╮
│ 🩺 Baselith-Core Doctor │
│   System Diagnostics    │
╰─────────────────────────╯

┏━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┓
┃  Status  ┃ Component           ┃ Message                        ┃ Details/Resolution             ┃
┡━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┩
│ ✅ PASS  │ Python              │ Python 3.12.13                 │ /opt/homebrew/…/bin/python     │
│ ❌ FAIL  │ Environment         │ .env file not found            │ Run: cp .env.example .env, or  │
│          │                     │                                │ use: baselith doctor --fix     │
│ ❌ FAIL  │ Data Directories    │ 2 data director(y/ies) missing │ Run: baselith doctor --fix     │
│ ✅ PASS  │ Docker              │ Docker daemon reachable        │                                │
│ ✅ PASS  │ Core Dependencies   │ Common local extras installed  │                                │
│ ✅ PASS  │ LLM Provider        │ Ollama connected               │                                │
│          │                     │ (localhost:11434)              │                                │
│ ✅ PASS  │ LLM Fallback        │ Chain: ollama:llama3.2         │ A primary failure runs         │
│          │                     │                                │ inference locally on this host │
│ ❌ FAIL  │ LLM Local Models    │ model 'llava:7b' is not        │ Run: ollama pull llava:7b      │
│          │                     │ installed at localhost:11434   │                                │
│ ✅ PASS  │ Redis (Cache)       │ Connected (localhost:6379)     │                                │
│ ❌ FAIL  │ Qdrant              │ Cannot connect                 │ Run: docker compose up -d      │
│          │                     │ (localhost:6333)               │ qdrant                         │
│ ❌ FAIL  │ PostgreSQL          │ Cannot connect (postgres:5432) │ Run: docker compose up -d      │
│          │                     │                                │ postgres                       │
│ ✅ PASS  │ GraphDB             │ Connected (localhost:6379)     │                                │
│ ✅ PASS  │ Telemetry           │ Disabled                       │                                │
│ ✅ PASS  │ DB Migrations       │ Run during application startup │ Head 015_mcp_tasks. For        │
│          │                     │                                │ predictable startup, prefer    │
│          │                     │                                │ false and run: baselith db     │
│          │                     │                                │ migrate                        │
│ ✅ PASS  │ Plugins             │ 10 plugin(s) found             │                                │
│ ❌ FAIL  │ Plugin Dependencies │ 15 missing plugin dependency   │ Run: baselith plugin deps      │
│          │                     │ declaration(s)                 │ install <plugin>. Missing: …   │
│ ✅ PASS  │ Plugin Frontends    │ Declared frontend builds       │                                │
│          │                     │ present                        │                                │
└──────────┴─────────────────────┴────────────────────────────────┴────────────────────────────────┘

Results: 11 passed, 6 failed

⚠️  Some critical checks failed. Fix them before running the server.

⏱  Completed in 508ms
```

`LLM Fallback` and `LLM Local Models` answer the question the provider row
does not: where a failure sends inference, and whether what it would land on
actually exists. Both read configuration and probe **local** endpoints only —
a diagnostic must not spend money or depend on a vendor being reachable. The
same checks run once at startup (`LLM_PREFLIGHT`, see
[LLM service](../core-modules/services.md)). A vLLM primary or chain stage is
probed with `GET {LLM_VLLM_API_BASE}/models`, which names a model the server does not serve
under that id; an unconfigured vLLM provider is reported as *not configured*
and points at `LLM_VLLM_API_BASE` rather than at an API key it does not need.

The `Updates` check reads the last saved update report, as the server serves it
(it never contacts GitHub). `No update report yet` (also when the saved report is about another core
version, for example right after an upgrade), `Up to date`, `Update checks
off` (neither `CORE_UPDATE_REPO` nor `PLUGIN_UPDATE_SOURCES_FILE` is set) and
`Last check failed (<error>)` pass; `Update available: core <version>` passes
and names the plugin updates. A security advisory that affects the installed
core is a non-blocking warning (`Security advisory affects core <version>`,
plus `; fixed in <version>` when a fixed release exists) that does not change
the exit code, whether or not a fixed release is published yet. An unreadable
report passes with a note. The same checks run at the startup preflight of
`baselith run`, so a security warning is printed there in yellow at every boot;
it never blocks the start.

**JSON Output** (`baselith doctor --json`, or `baselith --format json doctor`):

```json
{
  "passed": 4,
  "warnings": 1,
  "failed": 0,
  "checks": [...],
  "elapsed_seconds": 1.23
}
```

**When to use**:

- At startup to verify all dependencies are ready
- After configuration changes
- For troubleshooting connectivity issues
- In CI/CD pipelines with `--json` for automated health gates

---

### `setup` - Environment Bootstrap

Prepare a local environment from a profile, without starting the server.

```bash
baselith setup                 # dev profile (default)
baselith setup docker-core     # Docker runtime profile
```

`setup dev` writes the developer defaults into the root `.env` (copying
`.env.example` when the file is absent), then runs the flags you asked for —
services, migrations — followed by `doctor --fix`, and prints a step table with
one row per stage. It exits `1` when any row needs attention, so it doubles as
the check you run after changing a local service.

`setup docker-core` is the narrower one: it prepares `.env` and
`configs/.env.docker.core`, the env file the Docker Compose runtime reads, and
stops there. Its LLM defaults are `LLM_MODEL=gpt-6-luna` with
`LLM_OPENAI_REASONING_EFFORT=none`.

The generated Docker Core profile also pins the document-ingestion defaults
used by the runtime image: `VECTORSTORE_EMBEDDING_MODEL=BAAI/bge-m3`,
`VECTORSTORE_EMBEDDING_DIM=1024`, MiniLM as the explicit fallback model, and
`DOCUMENTS_PDF_READER=auto` so PDF ingestion uses Docling when the documents
runtime includes it and falls back to the legacy pypdf/OCR path otherwise.

It also sets `BASELITH_BIND_ADDRESS=127.0.0.1`. The quickstart stack runs with
`AUTH_REQUIRED=false`, so the API port is published on the loopback interface
only; set `0.0.0.0` only behind a firewall or after turning authentication on.

Both preserve a credential that is already valid and generate a `DB_PASSWORD`
and a `SECRET_KEY` only where a placeholder is still in place. A placeholder is
whatever the shipped templates use (`__CHANGE_ME__`, `changeme`, `todo`, ...),
read by the same predicate the startup posture check uses: in production a
deployment still on one does not boot. Neither downloads
the core image nor builds it — `baselith up` does that — and neither starts a
backing service unless `setup dev` is given `--start-services`.

**Options** (dev profile only; `docker-core` ignores them):

| Flag              | Description                                                  |
| ----------------- | ------------------------------------------------------------ |
| `--install-deps`  | Install missing plugin dependencies instead of a dry run     |
| `--with-plugins`  | Include the local plugin checks in the flow                  |
| `--start-services`| Start PostgreSQL, Redis and Qdrant with Docker Compose       |
| `--migrate`       | Apply database migrations once the services answer           |
| `--wait-timeout`  | Seconds to wait for the services to become ready (default 60)|
| `--json`          | Machine-readable output (`docker-core` profile only)         |

!!! warning "`--json` and the dev profile"
    `baselith setup --json` on the dev profile exits `1` with
    `JSON output is not supported for setup orchestration yet.` The flag is
    implemented for `setup docker-core`.

See the [Docker Core runbook](../getting-started/docker-core.md) for the
`docker-core` profile end to end.

---

### `up` - Docker Runtime

Prepare a standalone Docker runtime project and start BaselithCore with
PostgreSQL, FalkorDB/Redis, and Qdrant.

```bash
baselith up
baselith up --image ghcr.io/baselithcore/baselithcore:<tag>
```

The command creates the missing runtime files, prepares
`configs/.env.docker.core`, persists the selected `BASELITH_CORE_IMAGE`, pulls
the backing service images, builds the API image, starts the stack, and waits
for `/health`.

Persisting the image is important for plugin workflows: later calls to
`baselith plugin add <repo-or-path> --docker` reuse the same base image instead
of falling back to the package version default.

!!! note "Generated env files are owner-only"
    `baselith up` and `baselith setup` generate a `DB_PASSWORD` and a
    `SECRET_KEY` whenever the file still holds a placeholder, and write them as
    plain `KEY=value` lines — Docker Compose's `env_file` and pydantic-settings
    read the file before any of our code runs, so there is nothing that could
    decrypt them. Both writers therefore create `.env` and
    `configs/.env.docker.core` with mode `0600` and re-apply that mode on every
    write, including to a file an older version left `0644`. Keep it that way
    when you edit the file by hand, and never commit it.

**Options**:

| Flag        | Description                                               |
| ----------- | --------------------------------------------------------- |
| `--image`   | Core image used as the API base image                     |
| `--timeout` | Seconds to wait for the Core health check (default: 300) |

---

### `info` - System Dashboard

Show a high-level overview of the system architecture, versions, and active plugins.

**Plugins** counts the directories under `plugins/` that actually hold a plugin
— a `plugin.py` or a `manifest.yaml`/`.yml`/`.json` — the same rule `doctor`
applies. A removed or renamed plugin leaves gitignored residue behind
(`__pycache__`, a built `ui/`, local data); those directories are not counted.

```bash
baselith info
baselith --format json info   # Machine-readable JSON for CI
```

**Options**:

| Flag            | Description                                           |
| --------------- | ----------------------------------------------------- |
| `--json`        | Emit machine-readable JSON output for CI/CD pipelines |
| `--format json` | Same output, through the global formatting flag       |

**Example Output**:

```text
╭────── Framework ───────╮╭── Current Workspace ───╮
│   Version      0.36.0  ││   Name       app      │
│   Core release 0.36.0  ││   In Project ✅ Yes   │
│   Python       3.12.6  ││   Plugins    2        │
│   OS           Linux   ││                       │
╰────────────────────────╯╰────────────────────────╯

Completed in 42ms
```

The `Core release` row is the public core release this tree corresponds to, the one the update notice compares. A downstream distribution versions independently, so `Version` can differ from it; such a distribution also gets a `Distribution` row. In JSON, `framework.core_version` carries the public core release and `framework.distribution` the distribution name (`null` when there is none); `framework.version` keeps its meaning.

---

### `verify` - Installation Check

Perform a rigorous check of the installation, including file structure, python version, and core module availability.

```bash
baselith verify
baselith --format json verify   # Machine-readable JSON for CI
```

**Options**:

| Flag            | Description                                           |
| --------------- | ----------------------------------------------------- |
| `--json`        | Emit machine-readable JSON output for CI/CD pipelines |
| `--format json` | Same output, through the global formatting flag       |

---

## Plugin

The commands that act on plugins already present (`list`, `status`, `info`,
`validate`, `tree`, `deps`, `enable`/`disable`, `export-manifest`,
`schema-init`, and the subcommands a plugin adds through its own `cli.py`) read
the same plugin root the application loads: `PLUGIN_PLUGINS_PATH` when set,
else `./plugins` when the current directory has one, else the installed
`baselith/plugins` package. A source checkout therefore works from its root
with no `plugins/` directory of its own. `create` and `add` still write into
`./plugins` (or `PLUGIN_PLUGINS_PATH`).

### `plugin list` / `plugin status` - List & Status

Show all available plugins with health, readiness, and config alignment.

```bash
baselith plugin list
baselith plugin status [--name <name>]
```

**Enhanced columns**: Status, Plugin Name, Version, Type, Readiness (stable/beta/alpha), Config alignment (✓ / WARN / —), Components.

**Example Output**:

```text
                                Local Plugin Status
┏━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━┳━━━━━━━━━┳━━━━━━━━┳━━━━━━━━━━━┳━━━━━━━━┳━━━━━━━━━━━━━━━━━┓
┃ Status       ┃ Plugin Name    ┃ Version ┃ Type   ┃ Readiness ┃ Config ┃ Components      ┃
┡━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━╇━━━━━━━━━╇━━━━━━━━╇━━━━━━━━━━━╇━━━━━━━━╇━━━━━━━━━━━━━━━━━┩
│ ✅ Active    │ auth           │ 0.29.0  │ Agent  │ stable    │   ✓    │ Agent, Router   │
│ -- Disabled  │ test-feature   │ 0.29.0  │ Agent  │ beta      │  WARN  │ Agent           │
│ ❌ Broken    │ legacy-module  │ ?       │ Unknown│ stable    │   —    │ None            │
└──────────────┴────────────────┴─────────┴────────┴───────────┴────────┴─────────────────┘
Config column: ✓ = aligned   WARN = mismatch   — = not in plugins.yaml
```

---

### `plugin add` - Install into Docker

```bash
baselith setup docker-core
baselith plugin add <repository> --docker
```

`--docker` validates build inputs, prepares dependencies, builds declared frontends
with a temporary Node container, installs Python requirements in the API image,
starts Compose and checks HTTP. It does not check for plugin packages in the host
Python environment. Invalid declared Core bounds, failed builds and failed probes
return a nonzero exit code. Missing Core bounds remain a legacy warning.

If a plugin ships a prebuilt frontend and declares `integrity_sha256`, the Docker
installer first verifies that the existing output still matches the manifest. A
matching bundle is reused instead of rebuilt, avoiding non-deterministic frontend
asset hashes from invalidating the plugin integrity check.

Use `--ref <branch-or-tag>` on the initial clone; existing directories are reused.
`--force` replaces only a verifiably clean Git checkout. `--install-deps` without
`--docker` installs Python dependencies in the host environment.

An HTTP 200 is a reachability check, not a complete application test. The current
installer does not implement transactional rollback or fingerprint-based sync.
See the [Docker Core runbook](../getting-started/docker-core.md) for configuration,
local plugin development and retry instructions.

### `plugin sync` - Reconcile the Docker Runtime

Rebuild the Docker core runtime from whatever is enabled under `plugins/` right
now, instead of reinstalling one plugin at a time.

```bash
baselith plugin sync --docker
```

A plugin counts as enabled by the same rule the runtime applies
(`baselith.core.plugins.config_file.plugin_enabled`), read from the same file
(`configs/plugins.yaml`, or the path in `PLUGIN_CONFIG_PATH`): with no config
file every plugin is enabled; otherwise a plugin must have an entry — under its
name or its `-`/`_` variant — that does not say `enabled: false`. An entry
without an `enabled` key counts as enabled.

For every enabled plugin the command validates the installation manifest and
the declared core bounds, writes the combined Python requirements, builds the
declared frontends, rebuilds and restarts the `api` service, waits for
`/health`, then probes each plugin that declares `health_endpoint` or a
`frontend` contract. A plugin whose manifest is missing or invalid stops the
sync with a nonzero exit code rather than being skipped.

The frontend step follows the same integrity rule as `plugin add --docker`: a
prebuilt, integrity-verified bundle is reused; unsigned or missing output is
built in the temporary Node container.

`--docker` is what selects the Docker runtime; without it the command only
prints the local plugin status, exactly like `plugin status`. The sync has no
fingerprinting — it rebuilds every time and relies on Docker layer reuse for the
cost.

### `plugin create` - Scaffold a Plugin

Generate scaffolding for a new plugin with the correct structure.

```bash
baselith plugin create <name> --type [agent|router|graph]
baselith plugin create --interactive  # Interactive wizard
```

**Parameters**:

- `<name>`: Plugin name (e.g. `finance-assistant`)
- `--type`: Plugin type (`agent`, `router`, `graph`)
- `-i, --interactive`: Launch the interactive creation wizard

**Interactive Wizard** prompts for:

- Plugin name, type, description, author, tags
- Environment variables
- Auto-registration in `configs/plugins.yaml`

**Generated code**:

- The scaffolded `manifest.yaml` sets `min_core_version` to the public core
  release of the framework that ran the command (`CORE_VERSION` in
  `baselith/core/_core_version.py`, the number every compatibility check compares with;
  a downstream distribution's own `baselith.core._version` never applies). It used to be
  a hard-coded `0.31.0`, six minor releases behind. That value is the version
  you scaffolded against. Raise it on purpose when you start relying on newer
  APIs. Never lower it without testing against the older release.
- The generated Python uses PEP 585/604 builtins (`dict[...]`, `list[...]`,
  `X | None`), sorted import blocks and no placeholder-less f-strings. A fresh
  scaffold of any type (`agent`, `router`, `graph`) passes the repository's
  own ruff configuration as generated.

---

### `plugin validate` - Validate Plugin

Comprehensive validation of a local plugin's syntax, structure, manifest, and dependencies.

```bash
baselith plugin validate <name>
baselith --format json plugin validate <name>
```

**Checks performed**:

| Check           | Description                                       |
| --------------- | ------------------------------------------------- |
| Python Syntax   | AST parsing for correctness                       |
| Plugin Class    | Inheritance from framework interfaces             |
| Manifest Schema | Required fields: `name`, `version`, `description` |
| Env Variables   | Environment variable presence check               |
| Python Deps     | Package importability verification                |
| Plugin Deps     | Sibling plugin existence check                    |

---

### `plugin schema-init` - Build Plugin Schemas at Deploy Time

Run every enabled plugin's `init_schema()` **as the role that owns the tables**,
before the application starts.

The serving process must not hold DDL. A deployment that isolates tenants at the
database connects as a least-privilege role — `NOSUPERUSER NOBYPASSRLS`, owning
nothing — because PostgreSQL exempts a superuser, a `BYPASSRLS` role and a
table's *owner* from that table's own row-level-security policy. A plugin that
builds its schema from the serving process cannot run there: it fails with
`permission denied for schema public`, or, once granted that, with
`must be owner of table …` — and ownership is not a privilege that can be
granted. Worse, a plugin that *did* own its tables would be exempt from their
policies.

```bash
baselith plugin schema-init                # every enabled plugin
baselith plugin schema-init --plugin my-plugin   # just one
baselith plugin schema-init --format json  # machine-readable summary
```

Plugins are loaded **cold** — instantiated, never initialised — so no runtime
client is opened. A plugin with no schema of its own implements nothing and is
reported as such. The exit code is the number of plugins that failed, so a
deploy job stops instead of starting an application against a half-built
schema.

The command ends once its report is printed. Plugins open database pools
while they build their schema (a plugin's own database included), and a pool
that cannot reach its host keeps retrying: the command closes every pool still
open (each within 5 s), gives the executor's threads 10 s instead of the five
minutes `asyncio.run` would wait, and if a non-daemon thread is still alive
after that it ends the process with the run's own exit code, naming the
threads on stderr. The schema work is already committed by then. This is what
lets `docker compose run --rm ... baselith plugin schema-init` return instead
of hanging after its JSON.

Verified plugin updates in `$BASELITH_PLUGIN_OVERLAY_DIR` are registered
before discovery, so the schema that runs is the overlay release's, not the
bundled copy's. A failure to read the overlay is reported as a warning and the
bundled plugins still get their schema.

In Kubernetes the chart runs this for you: set
`database.pluginSchemaInit.enabled` and the Job lands after the migrations and
after the runtime role exists. See
[Multi-Tenancy](../advanced/multi-tenancy.md#defense-in-depth-row-level-security).

---

### `plugin sign` - Sign Plugin Integrity

Compute the SHA-256 hash of everything a plugin ships and runs and write it into
the manifest's `integrity_sha256` field. The loader verifies this hash before
executing plugin code (and rejects unsigned plugins when
`BASELITH_REQUIRE_SIGNED_PLUGINS=true`).

Since 0.27 the surface also covers native modules, shell scripts and the
front-end assets served from the plugin's origin (`ui/dist/**`, `static/**`), so
re-run `sign` after `npm run build` — see
[Packaging › What is hashed](../plugins/packaging.md#what-is-hashed).

```bash
baselith plugin sign <path>            # Compute and write into the manifest
baselith plugin sign <path> --check    # Compute and print the hash only
```

**Options**:

- `path`: Path to the local plugin directory.
- `--check`: Print the computed hash without modifying the manifest.

---

### `plugin deps` - Dependency Management

Verify and install plugin dependencies.

```bash
baselith plugin deps check <name>     # Check all dependencies
baselith plugin deps install <name>   # Install missing Python packages
baselith plugin deps install <name> -y  # Skip confirmation
```

**`deps check`** verifies: Python packages, sibling plugins, environment variables, and required resources.

A manifest `python_dependencies` entry must be a plain PEP 508 requirement
resolved from the configured index. Pip options (`--index-url=…`) and
direct references (`pkg @ https://…`, `pkg @ git+https://…`) are rejected by
both `deps install` and install-time manifest validation: they would send pip
to an origin of the manifest's choosing, outside the lock and every scan.

**Example Output**:

```text
                    Dependencies: my-plugin
┏━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━┓
┃ Category         ┃ Dependency       ┃   Status   ┃
┡━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━┩
│ Python Package   │ requests         │  ✅ OK     │
│ Plugin           │ auth             │  ✅ OK     │
│ Environment Var  │ API_KEY          │  ❌ Missing│
└──────────────────┴──────────────────┴────────────┘
```

---

### `plugin config` - Configuration Management

Manage `configs/plugins.yaml` directly from the CLI.

```bash
baselith plugin config show [name]         # Show all or specific plugin config
baselith plugin config set <name> <key> <value>  # Set a value (auto-coerces types)
baselith plugin config get <name> <key>    # Get specific value
baselith plugin config reset <name>        # Reset to defaults
```

**Type coercion**: Values like `true`/`false` are auto-converted to booleans, numbers to int/float.

---

### `plugin logs` - View Plugin Logs

Display filtered runtime logs from the `logs/` directory.

```bash
baselith plugin logs <name> [-n 50] [-l ERROR]
baselith --format json plugin logs <name>
```

**Options**:

| Flag          | Description                                              |
| ------------- | -------------------------------------------------------- |
| `-n, --lines` | Max lines to display (default: 50)                       |
| `-l, --level` | Minimum log level: DEBUG, INFO, WARNING, ERROR, CRITICAL |

Supports both JSON structured logs and standard text format.

---

### `plugin tree` - Dependency Tree

Visualize the inter-plugin dependency graph.

```bash
baselith plugin tree             # Full ecosystem tree
baselith plugin tree <name>      # Single plugin tree
baselith --format json plugin tree
```

**Example Output**:

```text
  Baselith Plugin Ecosystem
├── ✅ auth v0.29.0  [security, core]
├──  langchain v0.29.0
├── ✅ rag v0.29.0  [ai, retrieval]
│   ├── ✅ auth v0.29.0
│   └──  langchain v0.29.0
└──  experimental v0.0.1  [alpha]
    └── ❌ missing-plugin (missing)
```

---

### `plugin disable` / `plugin enable` - Toggle Plugins

Disable or enable plugins with individual or bulk operations.

```bash
baselith plugin disable <name>      # Disable single plugin
baselith plugin enable <name>       # Enable single plugin
baselith plugin disable --all       # Bulk disable all
baselith plugin enable --all        # Bulk enable all
```

Both commands auto-sync state with `configs/plugins.yaml`.

A plugin shipped inside the installed `baselith-core` wheel (no `./plugins/<name>`
directory) is toggled by the config entry alone — its code in `site-packages`
is never renamed or copied. Bundled plugins are opt-in, so on a `pip install`
`baselith plugin enable <name>` is how one is turned on; restart the server to
apply it. `--all` acts on `./plugins` only.

---

### `plugin delete` - Delete Plugin

Definitively remove a local plugin directory from the filesystem.

```bash
baselith plugin delete <name> [--force]
```

**Options**:

- `--force`: Skip the confirmation prompt.

### `plugin export-manifest` - Export Metadata

Generate a `manifest.json` file from a legacy plugin's Python metadata definition. This command is primarily a compatibility bridge for older plugins and older scaffold flows; hand-maintained plugins may prefer `manifest.yaml`.

```bash
baselith plugin export-manifest <name>
```

---

### `plugin info` - Local Plugin Details

Examine detailed metadata for a local plugin.

```bash
baselith plugin info <name>
baselith --format json plugin info <name>
```

---

### Marketplace commands and exit codes

Every `plugin marketplace` subcommand returns a real exit code, so a script or
a CI step can branch on it:

| Code | Meaning |
| --- | --- |
| `0` | The command did what was asked. An install that finds the plugin **already installed** counts, so re-running a provisioning script does not fail. A search that matches nothing counts too: the query ran, and "none" is an answer. |
| `1` | The command did not. The plugin is unknown to the marketplace, the install or publish was rejected, the credentials were missing or no longer verify, or the category was invalid. |

`marketplace identity` follows the same rule: it exits `1` when nothing is
stored or the stored token no longer verifies, so `baselith plugin marketplace
identity` can be used as an "am I logged in?" check.

!!! warning "This changed"
    These commands used to print their outcome and return nothing, which the
    CLI coerced to `0`. A failed install, an unknown plugin, a rejected
    publish and a failed login all reported **success**. A pipeline that
    treated a green exit as "the plugin is installed", or as "the release went
    out", was not being told the truth.

### `plugin marketplace list` - List Marketplace Plugins

List all plugins available in the Baselith Marketplace, optionally filtered by
category.

```bash
baselith plugin marketplace list [--category <category>] [--refresh]
```

**Options**:

- `--category`: Filter by category (default: `all`).
- `--refresh`: Bypass the local registry cache and force a refresh.

---

### `plugin marketplace search` - Search Marketplace

Search for plugins available in the Baselith Marketplace.

```bash
baselith plugin marketplace search <query> [--category <category>]
```

**Options**:

- `--category`: Filter by category (default: `all`).

---

### `plugin marketplace info` - Marketplace Plugin Details

Get detailed metadata for a specific marketplace plugin.

```bash
baselith plugin marketplace info <plugin_id>
```

---

### `plugin marketplace install` - Install Plugin

Install a plugin directly from the marketplace, including its dependencies.

For supply-chain hardening, the installer only accepts marketplace entries whose `git_url` uses `https` and does not embed credentials.

```bash
baselith plugin marketplace install <plugin_id> [--version <v>] [--force]
```

**Options**:

- `--version`: Install a specific version instead of the latest
- `--force`: Force reinstallation even if already installed

---

### `plugin marketplace uninstall` - Uninstall Plugin

Remove an installed plugin from the system.

```bash
baselith plugin marketplace uninstall <plugin_id>
```

---

### `plugin marketplace update` - Removed

This command no longer updates anything and always exits `1`. It used to
uninstall the plugin and install it again, which deleted the plugin's
directory, including its `.env` and runtime state. Use
`baselith update status` to see what is available, then
`baselith plugin-updater request <plugin> --version <v> --sha256 <sha>` (see
[Update report](#update-report) and [Plugin updater](#plugin-updater)).

```bash
baselith plugin marketplace update <plugin_id>
```

---

### `plugin marketplace login` / `logout` / `identity` - Authentication

Manage marketplace credentials, stored under `~/.baselith/credentials.json`
(mode `0600`). `login` can exchange a GitHub token for a marketplace session, or
accept a pasted JWT (auto-detected by structure) or a legacy API key.

```bash
baselith plugin marketplace login --github-token <token>   # Exchange a GitHub token for a session JWT
baselith plugin marketplace login      # Prompt to paste a JWT or API key
baselith plugin marketplace logout     # Remove all cached credentials
baselith plugin marketplace identity   # Show the current identity / token status
```

**Options**:

- `--github-token`: A GitHub token (a classic PAT with no scopes suffices) that
  is exchanged with the hub for a ~7-day marketplace session JWT. The GitHub
  token is used once and never stored; only the resulting JWT is saved.

---

### `plugin marketplace publish` - Publish Plugin

Submit a local plugin to the official marketplace.

```bash
baselith plugin marketplace publish <path> [--key <api_key>]
```

**Options**:

- `--key`: Optional authentication key (otherwise the saved login credentials
  or `MARKETPLACE_API_KEY` are used).

!!! note "Security Restriction"
    The `publish` command is locked to the official marketplace URL for security. Unlike search and install, it cannot be overridden via `MARKETPLACE_CENTRAL_URL`.

---

## Project

### `init` - Initialize Project

Create a new project based on the framework with pre-defined templates.

```bash
baselith init [name] [--template <template>]
```

**Interactive Mode**:
If you run `baselith init` without arguments, the CLI will enter an **Interactive Scaffolding Wizard** powered by `Rich.prompt`. It will guide you through project naming and template selection with real-time validation.

**Available Templates**:

The wizard and the `--template` choices in `baselith init --help` offer
exactly what this invocation can scaffold (`available_templates()`): the
built-in templates, plus every directory under `templates/` that is a project
starter (a `README.md` and one of `pyproject.toml`, `requirements.txt` (or its `.tmpl` source),
`main.py`, `agent.py`). The directory starters are looked up in the checkout
around the current directory first, then in the installed package
(`baselith/core/cli/scaffold_templates/`, where the wheel carries them), then in the
checkout the `core` package was imported from (an editable install used from
any directory).

- `minimal` — built in: one agent, wired to the public API.
- `rag-system`, `multi-agent-collab`, `baselith-core-template`,
  `custom-agent-template` — directories under `templates/` in the
  repository. A build hook (`build_support/scaffold_templates.py`, wired as the
  `build_py` command in `pyproject.toml`) copies them into the wheel, so a
  `pip install baselith-core` offers them too.
  `plugin-template` and `backstage` live in `templates/` as well but are not
  project starters: they are neither offered nor shipped.

A template that would write no files is refused (exit code `1`) instead of
creating an empty project.

**Rendering**: `init` replaces `{project_name}` and `{framework_version}` in
every file it copies, and writes a file whose name ends in `.tmpl` without
that suffix. The directory starters keep their dependency list as
`requirements.txt.tmpl` (`baselith-core>={framework_version}`), which the new
project receives as `requirements.txt` pinned to the installed framework
version (`baselith-core>=<version>`). A checked-in manifest carrying an
unrendered placeholder is not a valid PEP 508 requirement and breaks tools
that parse every `requirements.txt` in a repository, such as GitHub's
dependency graph; `tests/unit/templates/test_manifests.py` requires every
`requirements*.txt` and `pyproject.toml` under `templates/` to parse as is.

!!! warning "`full`, `chat-only` and `baselith-core` are gone"
    The prompt used to offer a hardcoded five. `full` and `chat-only` carried
    an empty `files` dict, so each created an empty directory and then printed
    "Created project at …"; `baselith-core` matched neither a built-in
    template nor a directory under `templates/` (the directory is
    `baselith-core-template`). Three of the five choices were dead ends.
    Scripts pinning `--template full` or `--template chat-only` are now
    rejected by argument parsing (`invalid choice`), which lists what
    exists — pass `--template minimal`.

**What every template gets**: after copying the template's files, `init`
writes the project's `.env` from the development profile — the same one
[`config env`](#config-env---create-or-normalize-an-env-profile) applies — so
the printed commands work without editing anything:

| Key | Value | Why |
| --- | --- | --- |
| `APP_ENV` | `development` | Undeclared, the environment is treated as production once auth is enforced (the default), and production refuses to start without `TRUSTED_HOSTS`, JWT claim binding and a reachable database |
| `SECRET_KEY`, `DB_PASSWORD` | `secrets.token_urlsafe(48)` / `(32)` | Generated per project, never a shipped value; `SECRET_KEY` must be at least 32 characters |
| `HOST`, `PORT`, `TRUSTED_HOSTS` | `127.0.0.1`, `8000`, `["localhost","127.0.0.1","[::1]"]` | Loopback only: a laptop's dev server is not on the LAN, and the Host header is validated |
| `LLM_PROVIDER`, `LLM_MODEL` | `ollama`, `llama3.2` | The provider that needs no API key, named explicitly as the LLM preflight asks |
| `DB_*`, `CACHE_REDIS_URL`, `VECTORSTORE_*`, ... | `localhost` | Local services; the server starts without them and reports them on `/health/ready` |

The file is created with mode `0600` and `.gitignore` lists `.env` and
`data/`; `init` also creates the `data/` directories `baselith doctor` checks.
No template ships a `.env` or `.env.example` of its own. To regenerate or top
up the file of an existing project, run `baselith config env` in it: it adds
the missing keys and never changes a value already set.

**What `minimal` scaffolds**: a project that depends on `baselith-core`
(`requires-python = ">=3.12"`, its own `version = "0.1.0"`) and runs as it
stands — `README.md`, `pyproject.toml`, `.gitignore`, `backend.py` (the
server `baselith run` serves: `app = create_app()`), a Compose file
for PostgreSQL, Redis (FalkorDB) and Qdrant on loopback (the database password
is interpolated from `.env`), an `app/` package holding `agent.py`, a `tests/`
package holding `test_agent.py`, and a `.gitkeep` under `plugins/`.
`app/agent.py` builds an [`Agent`](../core-modules/agent.md) with one tool
over the public facade and runs it:

```python
from baselith import Agent

agent = Agent(system_prompt="You are a concise assistant.", tools=[current_time])
```

The "Next steps" panel prints the commands in the order they work:

```bash
cd my-assistant
pip install -e .
docker compose up -d        # optional: local services
ollama pull llama3.2        # LLM_PROVIDER=ollama: a local model, no API key
baselith run                # then open http://127.0.0.1:8000/health
python -m app.agent         # ask the agent
```

The model comes before the server because `baselith run`'s preflight refuses
to start while the model `LLM_MODEL` names is missing from Ollama; PostgreSQL,
Redis and Qdrant are only warned about. `baselith-core-template` prints the
same sequence with `pip install -r requirements.txt`; `rag-system` and
`multi-agent-collab` start with `python main.py` (bound to `HOST`/`PORT`);
`custom-agent-template` with `python agent.py`.

The generated `pyproject.toml` used to carry the framework's own version
number and pin `fastapi`/`uvicorn`/`pydantic` directly, with no
`baselith-core` dependency and no code at all: a project that could not import
the framework that generated it.

!!! note "A `plugins/` directory in the working directory redirects the target"
    `init` creates the project under `plugins/<name>/` when the directory it
    is run from already contains a `plugins/` folder — which is what makes the
    command usable for scaffolding inside a checkout. Run it anywhere else and
    the project is created as `<name>/`.

**Example**:

```bash
baselith init my-assistant --template rag-system
```

---

## System

### `run` - Start Server

```bash
baselith run --host 0.0.0.0 --port 8000 --reload --workers 1 --log-level info
```

**Options**:

| Flag          | Description                                               |
| ------------- | --------------------------------------------------------- |
| `--host`      | Network interface to bind the server to                   |
| `--port`      | Network port to listen on                                 |
| `--reload`    | Enable hot-reloading for rapid development                |
| `--no-reload` | Disable hot-reloading (production-like behavior)          |
| `--workers`   | Number of parallel worker processes (ignored with reload) |
| `--log-level` | Set the verbosity of system logs (info, debug, etc.)      |
| `--skip-preflight`   | Start Uvicorn without running the doctor checks first |
| `--check-plugins`    | Include plugin readiness in the startup preflight     |
| `--require-services` | Block startup when preflight cannot reach a backing service |

By default `run` executes the core doctor checks before handing over to
Uvicorn and starts anyway when a backing service is unreachable — the preflight
reports, it does not gate. `--require-services` turns that report into a gate;
`--skip-preflight` removes it entirely.

Uvicorn is started with the same proxy and shutdown settings as `backend.py`
and the container's own command, so the three entry points behave alike:

| Setting | Value | Why it is not optional |
| --- | --- | --- |
| `proxy_headers` | on | Without it every caller behind a proxy reports the proxy's address, which collapses the per-IP rate limiter, the failed-auth throttle and the admin lockout into one shared bucket. |
| `forwarded_allow_ips` | `$FORWARDED_ALLOW_IPS`, default `127.0.0.1` | The trusted source for those headers. Widen it to your proxy's address; never to `*`, which makes the header caller-controlled and the limiter bypassable by spoofing it. |
| `timeout_graceful_shutdown` | `$GRACEFUL_SHUTDOWN_TIMEOUT`, default 30s | Bounds the drain so a Ctrl-C or `SIGTERM` with open streams still runs lifespan cleanup before the supervisor kills the process. |
| `timeout_keep_alive` | `$UVICORN_KEEP_ALIVE`, default 75s | uvicorn's own 5s is shorter than the upstream idle timeout of every common proxy (nginx, ALB, Envoy: 60s), so the proxy reuses sockets the app already closed and surfaces sporadic `502`s. Keep the app side longer than the proxy side. |
| `limit_concurrency` | `$UVICORN_LIMIT_CONCURRENCY`, unset by default | Load shedding: above this many concurrent connections uvicorn answers `503` at once instead of queueing until something times out. Only passed when the variable is set, so the default stays uvicorn's (no limit). |
| `access_log` | `$UVICORN_ACCESS_LOG`, on by default | `false`/`0`/`no`/`off` drops uvicorn's per-request line — for a gateway that already logs every request. |
| `limit_max_requests` (+ `_jitter`) | `$UVICORN_LIMIT_MAX_REQUESTS` (+ `$UVICORN_LIMIT_MAX_REQUESTS_JITTER`), unset by default | Recycles a worker after that many requests. Only passed with `--workers` above one and no `--reload`: a lone server process has no supervisor to restart it, so the limit would end the command. Otherwise ignored, with a warning in the log. |
| `ws_max_size` | `$UVICORN_WS_MAX_SIZE`, default 1 MiB | Largest single WebSocket message. uvicorn's own 16 MiB default is parsed in memory by the chat socket before its query-length check runs, and the HTTP body cap never sees a WebSocket frame. |

With `--workers` above one (and no `--reload`), `run` also splits the CPUs
between the workers' math thread pools before it spawns them: each worker gets
`cpus // workers` threads (at least one) through `OMP_NUM_THREADS`,
`MKL_NUM_THREADS` and `OPENBLAS_NUM_THREADS`, so four workers loading an
embedding model on 8 cores run 8 threads rather than 32. A value you exported
yourself always wins. See
[Config › Web concurrency](../core-modules/config.md#web-concurrency-and-cpu-thread-pools).

The preflight first creates any missing data directory (`$CORE_DATA_DIR` plus
its `catalog/` and `compliance/` subdirectories) and prints what it created.
A directory that is merely absent is a `mkdir`, not a reason to refuse to boot:
left fatal under a supervisor that restarts the process, it is an endless crash
loop whose only remedy is `baselith doctor --fix`. A directory that cannot be
created — a read-only mount, wrong ownership — still fails the check and stops
startup. `baselith doctor` itself never creates anything; the diagnostic only
reports, and `--fix` is what repairs on demand.

Not every failed check blocks the boot. A check may report at `warn` severity,
which prints a yellow **Startup preflight warnings** panel and starts anyway:
the feature behind it is degraded, the deployment is not. The distinction is
per-dependency, not per-check — `LLM Local Models` blocks when the model that
answers every request is missing from a local endpoint, and only warns when the
gap is a model just one feature asks for, such as the vision provider's
(`VISION_PROVIDER=ollama`). A vision model nobody pulled costs image
understanding; it must not cost a deployment its whole plugin surface, which is
what a fatal check plus `Restart=always` amounts to. Warnings are printed once
per start, never hidden: an invisible degradation is the failure mode this
tier exists to avoid.

### `test` - Run Tests

Execute the pytest suite with coverage reporting in a structured output. Displays execution timing on completion.

```bash
baselith test [path] [--no-cov] [-v] [-m MARKERS] [-x] [--parallel] [--format json]
```

**Options**:

| Flag            | Description                                            |
| --------------- | ------------------------------------------------------ |
| `path`          | Specific test file or directory to execute             |
| `--no-cov`      | Omit code coverage analysis for faster execution       |
| `-v`            | Provide detailed output for each test case             |
| `-m`            | Filter tests by pytest markers                         |
| `-x`            | Terminate immediately upon the first test failure      |
| `--parallel`    | Harness multiple CPU cores for parallel test execution |
| `--format json` | Output test status and execution metadata as JSON      |

### `lint` - Lint Code

Run `ruff` and `mypy` across the codebase. Displays execution timing on completion.

```bash
baselith lint [--fix] [--no-mypy]
```

**Options**:

| Flag        | Description                                             |
| ----------- | ------------------------------------------------------- |
| `--fix`     | Automatically resolve formatting and linting violations |
| `--no-mypy` | Bypass static type checking with MyPy                   |

---

### `workflow` - Workflow Definitions

Work with [workflow](../core-modules/workflows.md) definition files (YAML or JSON). Nothing here needs a running server.

```bash
baselith workflow validate workflows/*.yaml          # exit code 1 if any is invalid
baselith workflow run workflows/support.yaml --input '{"question": "How do I reset my password?"}'
baselith workflow export workflows/support.json --to yaml -o workflows/support.yaml
baselith workflow list --dir ./workflows             # default: WORKFLOWS_DIR
baselith workflow generate "answer support questions from the knowledge base" -o workflows/support.yaml
baselith workflow trigger-secret support-answer      # signing key of that workflow's trigger
printf '%s' '{"a": 1}' | baselith workflow trigger-sign support-answer
```

| Subcommand | Description |
| ---------- | ----------- |
| `validate FILE…` | Parse and validate each file; reports every error and exits `1` if any file is invalid |
| `run FILE` | Run once with the configured LLM, vector store and plugin tools. `--input` is JSON when it parses and text otherwise; `--input-file` reads it from a file. A `HUMAN` gate fails closed (no checkpoint store in a one-shot run) |
| `export FILE` | Convert between YAML and JSON (`--to yaml\|json`, `-o` to write a file) |
| `list` | Load a catalog directory and show id, name, node count, schedule and trigger flag; rejected files are listed and exit `1` |
| `generate "…"` | Draft a definition from a description with the configured language model. It is validated, with errors fed back to the model for up to `--attempts` tries (1 to 5), before it is shown; warnings go to stderr so `> file.yaml` stays valid. `--revise FILE` changes an existing definition instead, `-o` writes a file |
| `trigger-secret ID` | Print the signing key derived from `WORKFLOWS_TRIGGER_SECRET` for one workflow |
| `trigger-sign ID` | Print the `X-Baselith-Signature` header for a body (`--body-file`, or stdin) |

The catalog, the HTTP API and the signed trigger are described in
[Workflow Catalog & API](../core-modules/workflow-catalog.md).

---

### `shell` - Interactive REPL

Start an interactive Python shell pre-loaded with the Baselith-Core context (e.g., configurations, vector stores, LLM instances). If IPython is installed, it is used by default.

```bash
baselith shell
```

**Features**:

- Auto-loads `settings` (the core config), `LLMService` / `get_llm_service`, and `VectorStoreProtocol`; each import is best-effort, so anything that fails to import is left out and the prompt lists what was actually loaded
- Ideal for quick testing of connections and logic

---

## Database

### `db status` - Database Status

Show the connection status of all persistent data stores (Redis, Qdrant, PostgreSQL, GraphDB).

```bash
baselith db status
baselith --format json db status
```

---

### `db reset` - Clear Databases

Wipe all collections within VectorStores and flush the Cache completely.

```bash
baselith db reset
```

!!! danger "Warning"
    This operation is irreversible. You will lose all embeddings and cached configurations.

### `db migrate` - Apply Migrations

Apply the packaged Alembic migrations (`upgrade head`) to the configured
PostgreSQL database.

```bash
baselith db migrate
baselith db migrate --json
```

The command checks that the migration scripts shipped with the installed
package can be located and that PostgreSQL answers before it starts, so an
unreachable database fails with the connection error rather than a migration
traceback. It needs no `alembic.ini` or checkout in the working directory: it
runs `python -m baselith.core.db.migrate` in a child process, which resolves the
scripts through the package and holds the same advisory lock as the startup
upgrade, so it cannot race an app worker onto the same DDL. It is the explicit counterpart of
`DB_MIGRATIONS_ON_STARTUP`: set that to `false` and run this at deploy time for
a startup that cannot race two processes onto the same schema.

On a database that a later release has already migrated (the code was rolled
back) the command applies nothing, logs `database_schema_newer_than_package` and
exits 0. A revision that is neither packaged nor a later one exits 1. See the
[rollback runbook](../advanced/runbooks.md#rolling-back-a-release).

---

## Config

### `config show` - Show Configuration

Displays the current active configuration across all system layers (Core, LLM, Chat, VectorStore) in a beautiful split-layout dashboard.

```bash
baselith config show
```

**Example Output**:

```text
╭──────────────────────────╮
│  Current Configuration   │
╰──────────────────────────╯
╭────── Core Settings ───────╮╭────── LLM Settings ───────╮
│                            ││                           │
│ Log Level      info        ││ Provider     ollama       │
│ Debug          False       ││ Model        llama3.2     │
│ Data Dir       data        ││ Cache Enable True         │
╰────────────────────────────╯╰───────────────────────────╯
╭────── Chat Settings ───────╮╭─── VectorStore Settings ──╮
│                            ││                           │
│ Streaming      True        ││ Provider     qdrant       │
│ Initial Search 10          ││ Host         localhost    │
│ Final Top K    3           ││ Collection   agents       │
╰────────────────────────────╯╰───────────────────────────╯
```

### `config validate` - Validate Settings

Validates that all current configuration settings are valid and that services are accessible.

```bash
baselith config validate
```

### `config env` - Create or Normalize an Env Profile

Write the profile defaults into the local env file, leaving every value you
have already set in place.

```bash
baselith config env                 # dev profile -> .env
baselith config env docker-core     # docker-core profile -> configs/.env.docker.core
baselith config env --json
```

This is the step `baselith setup` runs first, exposed on its own for the case
where the env file has drifted and nothing else needs doing. The `dev` profile
is also what [`init`](#init---initialize-project) writes into a new project's
`.env`, so running it in a freshly scaffolded project changes nothing. It reports the
keys it added or changed; a file that already matches the profile is left
untouched. Generated files are written `0600` — see the note under the
[`up`](#up---docker-runtime) command.

For `docker-core`, the normalized profile includes the same RAG/document
defaults as `setup docker-core`: bge-m3/1024 for embeddings, MiniLM/384 as the
operator fallback, and `DOCUMENTS_PDF_READER=auto` for Docling-first PDF
ingestion with pypdf/OCR fallback.

### `config check-env` - Detect Misspelled Variables

Report environment variables that look like a misspelled setting — a name close
to a real one, which pydantic-settings would silently ignore.

```bash
baselith config check-env
```

---

## Cache

### `cache stats` - Cache Statistics

Show Redis cache usage statistics.

```bash
baselith cache stats
```

**Example Output**:

```text
╭─────────────────────────────────────────────────────────────╮
│                                                             │
│                     Cache Statistics                      │
│                Redis Database Memory Info                   │
│                                                             │
╰─────────────────────────────────────────────────────────────╯

┏━━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━┓
┃ Metric               ┃ Value    ┃
┡━━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━┩
│ Total Keys           │ 1247     │
│ Used Memory (Human)  │ 12.4M    │
│ Peak Memory (Human)  │ 14.2M    │
│ Memory Fragmentation │ 1.05     │
└──────────────────────┴──────────┘
```

---

### `cache clear` - Clear Cache

Delete all keys from cache (useful for debugging).

```bash
baselith cache clear
```

!!! danger "Warning"
    This operation is irreversible and may cause temporary performance degradation.

---

## Error Handling & Reliability

### Global Exception Interceptor

BaselithCore features a professional-grade global exception handler. In the event of an unexpected crash, the CLI will not pollute your terminal with raw tracebacks. Instead:

1. A clean, user-friendly error message is displayed.
2. A detailed **Crash Report** containing the full traceback and environment metadata is automatically saved to:
    `~/.baselith/crash-report.log`

This allows for easier debugging by developers without overwhelming end-users.

---

## Update report

`status`, `check` and `preflight` never install, remove or restart anything;
`apply core` and `rollback core` only create a run that the host updater
executes. `status` and
`preflight` are read-only: `status` prints the last saved report as the server
serves it. `check`
contacts GitHub and refreshes the cache (and, in signed mode, downloads and
keeps verified plugin tarballs), and may announce a new update on the event
bus. It never loads plugin code.
See [From the shell](../core-modules/plugin-updates.md#from-the-shell) for what each line means.

| Subcommand | What it does |
| --- | --- |
| `status` | Prints the report of the last check (the distribution, when `DISTRIBUTION_UPDATE_REPO` is set in a distribution, then the core, then each plugin with its pinned SHA-256, or `notice only` when the release has no signed package). With no report yet it says so and exits `0`. |
| `check` | Runs a check now and prints the report. When none of `CORE_UPDATE_REPO`, `DISTRIBUTION_UPDATE_REPO` and `PLUGIN_UPDATE_SOURCES_FILE` is set it says checks are off, writes nothing and exits `0`. Exit `1` when the check failed: the plugin part reported an error, a plugin's release could not be fetched (`source_error`), or the core or distribution release lookup failed (for example no network, even when an older report is shown). An unavailable advisories endpoint alone is printed but does not fail it. |
| `preflight <subject> [--version V]` | Prints the [pre-flight](../core-modules/plugin-updates.md#pre-flight) of `core` or a plugin (`plugin:<name>` or the bare name): one `[level] code: message` line per item, `[ok] ready: …` last when nothing blocks and no `info` item stands. Read-only: reads the saved report, the run store, the task queue and the disk; never contacts GitHub. Exit `1` when any item blocks or is `info` (such as `in_tree_release`: a plugin of this tree whose unsigned release arrives with the next distribution release), or the pre-flight could not be built, `2` without a subject. `--format json` prints the list of `{code, level, message}`. |
| `apply core --version V [--yes]` | Requests a [one-click core install](../core-modules/plugin-updates.md#one-click-core-updates) of `V`, which must be the latest known release. Downloads and verifies the release's signed `distribution-release.json` (read-only), prints the pre-flight with that verdict, refuses (exit `1`) on any `block` item, asks `[y/N]` unless `--yes`, then creates a pre-approved run pinned to the manifest's commit, requested by `cli:<user>`, and prints its id. A declined prompt creates nothing (exit `1`). Plugins keep `baselith plugin-updater request` (exit `2` for another subject). |
| `rollback core [--yes]` | Requests a return to the commit the newest successful core update replaced, or on a Docker Compose stack (`UPDATE_APPLY_CORE_DRIVER=compose`) to the images it replaced (exit `1` when there is none, `0` with nothing done when the checkout, or the stack, is already there); asks `[y/N]` unless `--yes`. |
| `policy get` | Prints the live [auto-apply policy](../core-modules/plugin-updates.md#update-policy-document) (`policy: off` when none is set or the file is invalid) and a pending proposal, if any. `--format json` prints `{policy, proposal}`, the proposal with its `digest`. |
| `policy set --core off\|patch --plugins off\|patch [--allow NAME ...] [--days mon,tue,.. --start HH:MM --end HH:MM --tz ZONE]` | Replaces the live policy directly: the host shell is trusted, as with `plugin-updater request`, so there is no second approval (a console change is a proposal another administrator approves). A channel other than `off` needs the four window flags together; `--end` before `--start` spans midnight. Prints what changed. The change is journaled in the run store with the actor `cli:<user>` and logged as `AUDIT \| UPDATE_POLICY \| set`. Exit `2` on invalid input (an unknown zone or day, a bad time, a channel without a window; the message comes from the model), `1` when the store cannot be written. |
| `runs [--subject S] [--limit N]` | Lists update runs of the core and the plugins, newest first: id, subject, kind, state, versions and `requested_by` (`policy:auto-patch` for the runs the policy created). `--subject` is `core` or a plugin name; `--limit` defaults to 20. |
| `resolve <run_id>` | Frees a `rollback_failed` run of any subject, core included, once the operator has put it right, or closes a core run stuck in `finalizing` (`succeeded` when the API serves its target, else `failed` with `finalize_timeout`): the `plugin-updater resolve` semantics (exit `1` for any other state). |

All accept `--format {text,json}` (default `text`) in any position, for
example `baselith --format json update status`. Exit codes: `0` ok,
`1` refused or operational failure, `2` usage error. `apply` and `rollback`
log `AUDIT | PLUGIN_UPDATE | request|rollback run=<id> plugin=baselith_core by=cli:<account>`.

```bash
baselith update status
baselith update check --format json
baselith update preflight core
baselith update preflight aura --version 0.27.0
baselith update apply core --version 1.15.0
baselith update rollback core --yes
baselith update policy set --plugins patch --core patch --days sat,sun \
  --start 01:30 --end 05:00 --tz Europe/Rome
baselith update policy get --format json
baselith update runs --subject core
```

## Plugin updater

`baselith plugin-updater` runs and operates the one-click plugin updater
(host installs only; see
[One-click plugin updates](../core-modules/plugin-updates.md#one-click-plugin-updates-host-installs)
for setup and
[the updater service](../core-modules/plugin-updates.md#the-updater-service)
for its internals).
It never imports plugin code: the CLI skips its `plugins/*/cli.py` scan for
this command. Exit codes: `0` ok, `1` refused or failed, `2` invalid input or
a configuration the updater cannot start with. `request`, `rollback` and
`resolve` log `AUDIT | PLUGIN_UPDATE | <op> run=<id> plugin=<name> by=cli:<account>`,
the account taken from the process's uid (not `$USER`).

| Subcommand | What it does |
| --- | --- |
| `serve` | The service (run by systemd): heartbeat, crash reconciliation, then approved runs one at a time. Between runs it also ticks the [auto-apply policy](../core-modules/plugin-updates.md#auto-apply-the-policy-runner) every `UPDATE_APPLY_POLICY_TICK_SECONDS`, which may create one pre-approved patch run requested by `policy:auto-patch` inside the maintenance window. Exit `2` when `BASELITH_PLUGIN_OVERLAY_DIR` is unset or another updater holds the lock. |
| `status` | Prints the heartbeat and every unfinished run (`--format json` for JSON). |
| `request <plugin> --version V --sha256 S` | Queues an update to `V` pinned to the tarball SHA-256 `S`, requested by `cli:<user>`, with no approval step (a shell on the host is already trusted with it). |
| `rollback <plugin>` | Queues a rollback to the link target before the plugin's last successful update, with no approval step. Exit `1` when there is none; when the plugin already runs that target it prints so and queues nothing (no restart). |
| `resolve <run_id>` | Moves a `rollback_failed` run to `failed` ("resolved by operator") and frees the plugin for new runs, once the operator has put the plugin right. A core run stuck in `finalizing` is closed by what the API serves: `succeeded` when the newest boot report shows its target (the updater then shows `updater_mismatch` until it is restarted), else `failed` with `finalize_timeout`; either is journaled as resolved by the operator. Exit `1` for any other state. |

```bash
baselith plugin-updater status
baselith plugin-updater request my_plugin --version 1.4.0 --sha256 <64 hex>
baselith plugin-updater rollback my_plugin
baselith plugin-updater resolve pinstall-20260930T120000Z-0a1b2c3d
```

## Queue

### `queue status` - Queue Status

Show task queue status (RQ).

```bash
baselith queue status
```

**Example Output**:

```text
╭─────────────────────────────────────────────────────────────╮
│                                                             │
│                       Queue Status                        │
│               Background Task Orchestration                 │
│                                                             │
╰─────────────────────────────────────────────────────────────╯

┏━━━━━━━━━━━━━━━━┳━━━━━━━┓
┃ Metric         ┃ Value ┃
┡━━━━━━━━━━━━━━━━╇━━━━━━━┩
│ Active Workers │ 2     │
│ Pending Jobs   │ 12    │
│ Running Jobs   │ 3     │
│ Completed Jobs │ 1847  │
│ Failed Jobs    │ 0     │
└────────────────┴───────┘

Worker Details:
1. baselith-worker-1 - idle
2. baselith-worker-2 - busy
```

---

### `queue worker` - Start Worker

Start worker process(es) to consume tasks from the queue.

```bash
baselith queue worker --concurrency 4
```

**Parameters**:

- `--concurrency`: Number of worker **processes** to run (default: 1). With
  1 the worker runs in the foreground process. With more, the foreground
  process supervises that many child workers: it forwards SIGTERM/SIGINT to
  them (an orchestrator signals PID 1 only), waits up to 100 s for their warm
  shutdown before terminating them, and restarts a child that exits
  unexpectedly, with exponential backoff (1 s doubling to 60 s; a child that
  ran for a minute restarts at once).

A worker logs like the API (the configured level and format, secrets masked), and it
refuses to start where the API would: without the audit key its configuration requires, or
with a gap under a strict compliance profile. It also loads the enabled plugins. See
[Task queue › What a worker sets up](../core-modules/task-queue.md#what-a-worker-sets-up).

Workers started this way are tenant-aware (they restore `tenant_id`/`user_id`
context before running a job), record terminal failures to the dead-letter
queue, and **run RQ's scheduler**.

!!! warning "The scheduler is not optional"
    `enqueue_in`/`enqueue_at` park jobs in RQ's `ScheduledJobRegistry`. A
    worker started without the scheduler consumes immediate jobs and silently
    ignores delayed ones — so anything that reschedules itself (retry with
    backoff, a simulation tick chain) runs exactly once and then stops, with
    no error anywhere. Every worker this command starts runs the scheduler.

!!! tip "Production"
    In production, use a process manager like `supervisor` or `systemd` to manage workers.

!!! note "Running from a source checkout"
    The `baselith` console script lives in the environment's `bin/`, so
    `import core` resolves to the **installed** distribution even when you are
    standing in a newer checkout — while `plugins.*` (whose package path is
    extended via `pkgutil`) resolves from the checkout. That mix breaks plugins
    with an `ImportError` for a symbol the old core lacks, and inside an RQ
    worker it surfaces as the misleading `ValueError: Invalid attribute name:
    <job function>`. The CLI detects the mismatch at start-up and re-execs
    itself with the checkout first on `PYTHONPATH`, printing one line to
    stderr. Set `BASELITH_CLI_NO_REEXEC=1` to keep the installed copy.

---

## Runs

### `runs` - What happened in an agent run

List the runs, explain one, or say where two part. The same answers as `GET /runs` and
`GET /runs/{run_id}` ([Orchestration](../core-modules/orchestration.md#explaining-a-run)),
read from the checkpoint store directly. The question, the answer, arguments and results
are never printed. They need a store another process can read:
`ORCHESTRATOR_CHECKPOINT_BACKEND` at `postgres` or `sqlite`, or at `auto` with Postgres on.

```bash
baselith runs list --status failed --limit 20
baselith runs show chat-3fa9c1d2
baselith runs compare chat-3fa9c1d2 7be1a04c
baselith --format json runs show chat-3fa9c1d2
```

| Option of `list` | Meaning |
|---|---|
| `--tenant ID` | Only this tenant's runs (default: every tenant's) |
| `--status STATUS` | `not_started`, `running`, `awaiting_approval`, `completed` or `failed` |
| `--limit N` | Most runs to show (default 50, at most 500 on Postgres) |

`show` prints why the run stopped, how long it took, what it cost, and every model turn,
tool call and refused call with its outcome. `compare` prints the differences and the
first step at which the two runs did something else: useful for a fork, or for the same
question asked again. The exit code is `1` when a run does not exist.

---

## Tool ledger

### `ledger` - Settle calls with no known outcome

A tool call with effects whose answer was lost (a time limit, a broken connection, a
process that stopped) is recorded as `unknown` and never repeated. These two commands are
how a person settles it. They need the durable ledger: Postgres on, and
`ORCHESTRATOR_TOOL_LEDGER` at `auto` or `postgres`.

```bash
baselith ledger list
baselith ledger list --older-than 600 --status in_flight
baselith --format json ledger list
```

| Option of `list` | Meaning |
|---|---|
| `--run ID` | Only the calls of this run |
| `--status unknown` or `in_flight` | Only this state. An `in_flight` call may still be running, or its process may have died |
| `--older-than SECONDS` | Leave out calls touched more recently |
| `--limit N` | Most calls to show (default 50) |

Check in the other system what happened, then record it:

```bash
baselith ledger resolve 3fa9c1d2 --happened --result '{"charge": "ch_123"}' --note "seen in the bank"
baselith ledger resolve 3fa9c1d2 --did-not-happen
```

The key can be shortened to its first 8 characters or more. After `--happened`, a later
attempt of the run gets `--result` (JSON or plain text) instead of repeating the call; after
`--did-not-happen` it may make the call. The name of the system user and the note are kept
with the call and written to the log. The exit code is `1` when the key does not name
exactly one open call.

---

## Vector store

### `vectorstore status` - Keyword Index of a Collection

Show whether a collection can be searched by keyword
([hybrid search](../core-modules/services.md#hybrid-search)).

```bash
baselith vectorstore status --collection documents
baselith --format json vectorstore status
```

`--collection` defaults to `VECTORSTORE_COLLECTION_NAME`. With `--format json`:

```json
{
  "collection": "documents",
  "hybrid_search": true,
  "keyword_index": true,
  "points": 7086,
  "indexed": 7086
}
```

A collection that does not exist, or a store that cannot be reached, exits `1`.

### `vectorstore enable-hybrid` - Add a Keyword Index

Give an existing collection the keyword index hybrid search needs, and fill it from
the stored text. Nothing is embedded again.

```bash
baselith vectorstore enable-hybrid --collection documents
```

- The first run waits 30 seconds between adding the index and filling it, the time the
  running processes take to notice it: a chunk one of them rewrote unaware would keep
  its old words. `--no-wait` skips this when nothing else is writing.
- It can be stopped and run again at any time: only the chunks still missing are read.
  Run it again if a replica on an older release wrote to the collection meanwhile.
- It works on every tenant's chunks, and searches go on while it runs.
- On pgvector, a keyword table without a `tenant_id` column (one created by an
  earlier release) is not used: `vectorstore status` shows `keyword_index: false` and
  the collection is searched by vector. Running the command again adds the column and
  fills it from each chunk's stored payload, then indexes the chunks still missing.

---

## Docs

### `docs generate` - Generate Documentation

Generate OpenAPI documentation for all registered REST endpoints.

```bash
baselith docs generate
```

**Output**:

```text
✅ Found 59 endpoints
✅ Generated: mkdocs-site/docs/api/specs/openapi.json
✅ Generated: mkdocs-site/docs/api/specs/openapi.yaml

To import into Postman, use the generated openapi.json file.
```

The endpoint count depends on the enabled feature flags. `openapi.yaml` is
only written when PyYAML is installed; no Postman collection is produced.
Run the command from the repository root — files are written under
`./mkdocs-site/docs/api/specs/`.

---

## Common Workflows

### Initial Setup

```bash
# 1. Verify environment
baselith doctor

# 2. List available plugins
baselith plugin list

# 3. Generate docs
baselith docs generate
```

---

### Plugin Development

```bash
# 1. Create plugin
baselith plugin create my-plugin --type agent

# 2. Check local plugin info
baselith plugin info my-plugin

# 3. Develop...
```

---

### Troubleshooting

```bash
# Verify health
baselith doctor

# Check problematic plugin status
baselith plugin status --name auth

# Clear cache if anomalies
baselith cache clear

# Check queue for stuck tasks
baselith queue status
```

---

## Tips & Best Practices

!!! tip "Bash Alias"
    Create an alias for speed:
    ```bash
    alias cli="baselith"
    cli doctor
    ```

!!! tip "JSON output"
    Use `--format json` for machine-readable output, before or after any
    subcommand:
    ```bash
    baselith --format json plugin list
    baselith plugin list --format json
    ```

!!! note "Hot-reload is REST-only"
    There is no `reload` subcommand under `baselith plugin`. Plugin hot-reload is
    exposed through the REST API (`POST /api/plugins/{name}/reload`).
