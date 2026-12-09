# Declarative Skills

Plugins can ship **declarative skills**: versioned Markdown instruction
sets (`SKILL.md`) the agentic loop surfaces to the model with
**progressive disclosure** — only the lightweight catalog (name +
description) enters the system prompt; the full body is loaded on demand
when the model activates a specific skill. This scales to 50+ skills
without context explosion.

Skills can also be *generated from experience*: the
[Skill Evolution](skill-evolution.md) loop distills run outcomes into
persistent patterns and compiles recurring ones into managed skills
served through this same catalog.

## Authoring a skill

Convention: a plugin exposes skills by shipping a `skills/` directory at
its top level, one subdirectory per skill:

```text
plugins/<name>/
└── skills/
    └── structured-summary/
        ├── SKILL.md
        ├── scripts/       # optional .py helpers (see Bundled files below)
        ├── references/    # optional supporting documents
        └── assets/        # optional templates/binary assets
```

`SKILL.md` is Markdown with YAML frontmatter:

```markdown
---
name: structured-summary
description: Produce a structured executive summary from retrieved documents.
version: 0.1.0
requires_approval: false
tools: []
---

# Structured summary

Step-by-step instructions the model receives on activation…
```

Frontmatter contract (validated by
`baselith.core.plugins.declarative.DeclarativeSkillLoader`):

| Field | Required | Constraint |
| --- | --- | --- |
| `name` | yes | non-empty string, ≤ 80 chars, unique across the deployment |
| `description` | yes | non-empty string, ≤ 200 chars (this is all the model sees pre-activation — make it decisive) |
| `version` | no | string |
| `requires_approval` | no | boolean; `true` gates activation through human-in-the-loop |
| `tools` | no | list of tool names the skill's instructions rely on |

### What a skill body should contain

The body is what the model follows, and a bare list of steps is followed only
until following it gets inconvenient. A skill written for production carries
three sections around its procedure:

| Section | What it holds |
|---|---|
| **Clarification** | What must be settled *before* starting (which environment, is there a backup), and the instruction to stop and ask when it is not clear instead of inferring it from context |
| **Rationalizations** | The shortcuts the agent will be tempted to take, each with the reason it is refused ("it is only a small change" — small changes break things too) |
| **Verification** | The evidence that proves the work is finished: what to query or run, and the statement that "the command succeeded" is not enough |

```markdown
## Clarification

Before proceeding, confirm the target environment and that a recent backup exists.
If either is unclear, stop and ask.

## Process

1. Run the dry run first and read what it would change.
2. …

## Rationalizations

- **Excuse:** "It is a simple column add, I can skip the dry run."
  **Rebuttal:** Schema locks happen on simple additions too. Run it.

## Verification

Query the schema and confirm the new column exists with the right type.
```

`DeclarativeSkillLoader` checks for them: a heading of level 1 to 3 (outside a
code fence) whose title begins with *clarification*, *rationalizations* or
*verification*, with something under it. A skill that lacks any of the three is
**still loaded and unchanged**; the loader logs one warning per skill, naming
what is missing, and does not repeat it while the skill stays as it is. Pass
`DeclarativeSkillLoader(roots, lint_sections=False)` to silence it. The check is
structural, so it tells you the section is there, not that it is any good.
Skills that `skill_evolution` generates are held to it: a generated skill
without the three sections is dropped before anything is written (see
[Skill Evolution](skill-evolution.md)).

A malformed `SKILL.md` disables that plugin's skills (with a warning) —
never the whole catalog. On duplicate names the first provider wins and the
duplicate is logged. Providers are taken in the order of trust: the plugins,
sorted by name, then the roots added with `register_skill_root` (the managed root
of [Skill Evolution](skill-evolution.md)), then `SkillService(extra_roots=...)`.
A generated or operator-placed skill therefore never replaces one a plugin ships.

See [baselith/plugins/example-plugin/skills/structured-summary/SKILL.md](https://github.com/baselithcore/baselithcore/blob/main/baselith/plugins/example-plugin/skills/structured-summary/SKILL.md)
for the reference skill; it carries the three sections above.

## Runtime flow

`baselith.core.plugins.skills_service.SkillService` aggregates every plugin's
skill root (via `PluginRegistry.get_all_skill_roots()`, cached with a
30 s TTL) and the orchestrator wires it into the loop:

1. **Catalog injection** — `ExecutionMixin` places the service on the
   request context (`context["skill_service"]`) plus a prompt-ready
   Markdown catalog (`context["skills_catalog"]`), alongside
   `memory_context` and the other capabilities. The reasoning handler
   renders the catalog **query-aware**: `render_catalog(query=...)`
   pre-filters a large catalog by BM25 relevance (see below).
2. **Activation tool** — the reasoning handler exposes
   `activate_skill(<name>)` to both execution strategies:
   * **ReAct** gets an extra `ToolDefinition` and the catalog appended to
     its system prompt; the loaded body arrives as the tool observation.
   * **`parallel_tools`** gets `activate_skill` registered in the tool
     registry (unless the caller already provided one), so the same
     autonomy/budget/contract gates apply.
3. **Envelope** — `SkillService.activate()` returns the canonical
   [`SkillResult`](plugins.md) envelope: `ok` with
   `{name, plugin, version, tools, body}`, `partial`
   (`skill_tools_unavailable`) when declared `tools` are missing from the
   current run, `fail` otherwise (`skill_not_found`,
   `skill_approval_required`, `skill_approval_denied`,
   `skill_load_error`).

## Catalog relevance pre-filter

LLM-in-prompt skill selection degrades once the catalog grows past ~50
entries, so `render_catalog(query=...)` pre-filters large catalogs: when a
query is provided **and** the catalog exceeds
`SKILL_CATALOG_PREFILTER_THRESHOLD` (default `50`, env
`BASELITH_SKILL_CATALOG_PREFILTER_THRESHOLD`), only the
`SKILL_CATALOG_PREFILTER_TOP_K` (default `25`, env
`BASELITH_SKILL_CATALOG_PREFILTER_TOP_K`) most relevant cards — BM25 over
`name + description`, the card text the model would see anyway — are
rendered, with a one-line note that the catalog was filtered. Without a
query, or under the threshold, output is **byte-identical** to the
unfiltered render. When fewer than top-k cards score positively, the
remainder is padded with the name-sorted rest, so an off-vocabulary query
never collapses the catalog to nothing. Malformed or non-positive env
overrides fall back to the defaults with a warning.

## Bundled files: scripts, references, assets

A skill directory may ship supporting files in three same-named
subdirectories; `DeclarativeSkillLoader.activate()` enumerates them onto the
`LoadedSkill` (`scripts`, `references`, `assets` — sorted POSIX-style paths
relative to each subdirectory; empty lists when a subdirectory is absent).
Every enumerated file is sandbox-validated against the loader roots, so a
symlink escaping the roots fails the activation with `SkillSandboxError`.

### Running bundled scripts (`run_skill_script`)

`baselith.core.plugins.skill_scripts.run_skill_script` executes a `.py` helper from an
activated skill's `scripts/` directory non-interactively — *model proposes,
code disposes*: the model only ever names a skill and a relative script
filename, resolution and validation happen in code.

```python
from baselith.core.plugins import run_skill_script

result = await run_skill_script(loader, "code-review", "lint.py", ["--fix"])
result.exit_code     # negative signal number when killed (e.g. timeout)
result.stdout        # capped at 64KB with a truncation marker
result.stderr        # capped at 64KB; carries a timeout marker when killed
result.parsed_json   # json.loads of stdout when it is valid JSON, else None
```

Guarantees, all enforced in `_resolve_script_path` / the runner:

* **Path containment** — absolute paths, `..` traversal, and symlink escapes
  out of the skill's `scripts/` directory raise `SkillSandboxError`; only
  `.py` files run (via `sys.executable`), unknown skills/scripts raise
  `ValueError`.
* **Non-interactive** — stdin is closed (`DEVNULL`); the working directory is
  the skill directory.
* **Bounded** — stdout and stderr are each capped at 64KB
  (`MAX_OUTPUT_CHARS`), and the process is **killed** after `timeout_s`
  (default `30.0`).

#### Scripts run with a scrubbed environment {#scripts-run-with-a-scrubbed-environment}

A bundled script is third-party code, and the settings loader exports every
`.env` secret (`SECRET_KEY`, database and LLM credentials) to the process
environment. The script therefore does **not** inherit it: it is started with
[`scrubbed_env(PYTHON_IO_ENV)`](security.md#child-process-environment), i.e.
`PATH`, `HOME`, `USER`, `LOGNAME`, the locale (`LANG`, `LANGUAGE`, `LC_*`), the
temp directory, `TZ`, `TERM`, the Windows system variables and the interpreter's
output-encoding switches (`PYTHONUTF8`, `PYTHONIOENCODING`, ...), and nothing
else. A `SKILL.md` has no key for declaring more, so a script that needs a value
reads it from its own files or from its arguments. A script that used to read a
credential from the process environment now finds it missing.

`make_run_skill_script_tool(loader)` packages this as a `run_skill_script`
`ToolDefinition` for tool registries (the callable returns a JSON report as
plain text, or an `Error:` string). It is registered with autonomy category
**`mutating`** — bundled scripts execute code, so the
[`AutonomyPolicy`](orchestration.md#autonomypolicy-three-tier-spectrum)
approval gates apply.

## Safety posture

* **Sandboxed reads** — every load re-validates the path against the
  discovered plugin skill roots (`SkillSandboxError` on escape): *model
  proposes, code disposes*.
* **Signed bodies** — `SKILL.md` files are part of the plugin integrity
  surface (`integrity_sha256`): a tampered skill body fails
  `verify_plugin_integrity` just like tampered source. Re-sign after
  editing a skill: `python scripts/sign_changed_plugins.py`.
* **Approval gate** — `requires_approval: true` routes activation through
  `baselith.core.human.HumanIntervention` and **fails closed** when no approval
  channel is configured.
* **Injection scan** — activated bodies pass the indirect-injection
  scanner (`baselith.core.guardrails.scan_external_content`, detection-first)
  before reaching the model.
* **Telemetry** — every activation emits a `skill.activate` span with
  `gen_ai.operation.name=execute_tool` and
  `gen_ai.baselith.skill_name`/`skill_plugin` attributes.

## Relationship to plugin-local skill systems

A plugin may still build its own skill machinery, and can reuse the core
frontmatter parser (`baselith.core.plugins.declarative.split_frontmatter`) so `SKILL.md`
frontmatter semantics stay uniform across the stack. New plugins should prefer
the declarative `skills/` convention and only build custom machinery for
genuinely domain-specific needs.
