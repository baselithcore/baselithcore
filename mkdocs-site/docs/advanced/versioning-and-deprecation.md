# Versioning & Deprecation Policy

BaselithCore follows [Semantic Versioning](https://semver.org) (`MAJOR.MINOR.PATCH`)
and ships changes through Conventional Commits + semantic-release.

## Version bumps

| Commit type | Release | Meaning |
|---|---|---|
| `fix:` / `perf:` | PATCH | Backward-compatible bug/perf fix |
| `feat:` | MINOR | Backward-compatible new capability |
| `feat!:` / `BREAKING CHANGE:` | MAJOR | Backward-incompatible change |
| `docs:` `chore:` `refactor:` `test:` `ci:` | none | No release |

`[no release]` in the message of the commit that reaches `main` holds the
release job back for that push and leaves every other check running. Do not
use `[skip ci]` for it: that also skips CodeQL and Semgrep, which OpenSSF
Scorecard's SAST check reads per pull request.

The version lives in `baselith/core/_version.py` (single source of truth). The release
pipeline writes it into the artifacts it publishes, but it cannot commit it:
`main` is pull-request-only. The bump and the matching
[CHANGELOG](https://keepachangelog.com) entry therefore travel in the
release-prep pull request, and the release job only tags and publishes.

The CHANGELOG lists *what* changed. [Upgrade Notes](upgrade-notes.md) lists the
changes that alter how a running deployment behaves — a default that flipped, a
call that now refuses, a signature that moved. Add an entry there whenever a
change would surprise an operator who only read the commit subject.

## What counts as a breaking change

Scaled by the [stability tier](api-stability.md) of the package involved: the
list below describes the `stable` tier, which is what `baselith` and the
fifteen `stable` packages (and the module `baselith.core.context`) behind it carry. A `beta` package stages the same change through a
MINOR, an `experimental` one promises nothing.

- Removing or renaming a public symbol exported from a `core.*` package
  `__init__`, or changing its signature incompatibly.
- Removing/renaming an HTTP route, or a backward-incompatible change to a
  response schema or status code.
- Removing a configuration/env var, or changing its default in a way that alters
  behaviour.
- Tightening the plugin manifest contract or the plugin ABI.

Additive changes (new optional params with safe defaults, new routes, new env
vars, new flags) are **not** breaking.

### A change of default is staged like a removal

Until `1.0.0` a change that altered behaviour (a default that became safer, a status
code corrected to the published contract) shipped in a MINOR, with an
[Upgrade Notes](upgrade-notes.md) entry. That relaxation ended with `1.0.0`: since then
every row of the table above applies as written, so a default that changes in a way
that alters behaviour is a **MAJOR**, and it is staged the way a removal is:

1. **Announce** — in a MINOR, keep the default and make the coming change visible:
   a `DeprecationWarning` and one log line, emitted only for a deployment that relies
   on the default (a value set explicitly is a choice and is left alone), plus an
   Upgrade Notes entry that names the new default and the setting that restores the
   old one.
2. **Overlap** — at least one MINOR (at least 90 days for a public API) in which both
   behaviours can be chosen with one setting.
3. **Change** — the new default ships in the next MAJOR, with a `BREAKING CHANGE:`
   footer that references the announcement.

Anything that makes the change safe to take (a durable run keeping the behaviour it
started under, a log line for what the new default would cut) is additive and ships in
the announcing MINOR.

### Enforcement: the public API surface gate

The first bullet above is enforced, not just declared. `scripts/check_public_api.py`
snapshots every literal `__all__` under `baselith/` and `baselith/core/` into
`scripts/public_api_baseline.json` and fails on any drift — the Python-surface
twin of the OpenAPI drift gate:

- a **removed** symbol is reported with the release type its removal implies,
  read from the package's [stability tier](api-stability.md): MAJOR and a
  `BREAKING CHANGE:` footer for `stable`, a MINOR after a deprecation cycle
  for `beta`, a plain MINOR for `experimental`;
- an **added** symbol only needs `--update-baseline`, so every addition to the
  public surface is a conscious, reviewable line in the diff.

The same pass keeps the tier table honest: it must classify exactly the
packages that exist, and no tier may move away from stability.

```bash
python scripts/check_public_api.py            # gate (pre-commit + CI)
python scripts/check_public_api.py --list     # surface + packages without a literal __all__
python scripts/check_public_api.py --update-baseline
```

Only literal `__all__` lists are read (AST, no imports); a package that builds
its exports dynamically is not covered and is named by `--list`.

## Deprecation process

Breaking changes are staged, never abrupt:

1. **Announce** — mark the old surface deprecated in the same release that ships
   the replacement and emit a `DeprecationWarning` at runtime (and a log line
   for HTTP/CLI surfaces). The release notes — which the CHANGELOG mirrors —
   are generated by semantic-release from commit subjects (`Bug Fixes` /
   `Features` / `Performance Improvements` sections, and there is no
   `Deprecated` section), so name the
   deprecation in the subject of the commit that ships it, e.g.
   `feat: deprecate old_api() in favour of new_api()`.
2. **Overlap** — keep the deprecated surface working for **at least one MINOR
   release** (≥ 90 days for public APIs), with old and new available together.
3. **Remove** — delete only in the next **MAJOR** release, with a
   `BREAKING CHANGE:` footer that references the earlier deprecation —
   semantic-release turns the footer into the MAJOR bump and the release-note
   entry.

Use the decorator rather than writing the warning by hand — it fixes the
wording, marks the symbol's tier, and appends a `.. deprecated::` note to the
docstring:

```python
from baselith.core.stability import deprecated

@deprecated(since="0.37", removed_in="1.0", alternative="new_api")
def old_api(*args, **kwargs):
    return new_api(*args, **kwargs)
```

## HTTP API versioning

Data routes are served both unprefixed and under `/v1` (see
[REST API](../api/rest.md#api-versioning)). When a breaking API change is
needed, introduce `/v2` alongside `/v1` and deprecate `/v1` per the process
above — clients pinned to `/v1` keep working through the overlap window.

## Configuration & env vars

When renaming a setting, accept both names for the overlap window with
`AliasChoices` — `SecurityConfig.access_token_lifetime` reads
`AUTH_ACCESS_TOKEN_LIFETIME` and the legacy `AUTH_SESSION_LIFETIME` this way
(`baselith/core/config/security.py`). Pydantic resolves the alias silently, so no
runtime warning is emitted for the old name; make the rename visible in the
commit subject so it lands in the generated release notes.

## Plugins

The plugin manifest declares core-version bounds; the loader enforces them. A
breaking change to the plugin ABI is a MAJOR bump and must be called out so
plugin authors can update their bounds.
