---
title: Marketplace
description: Plugin discovery, installation, validation, and publishing
---

The `baselith/core/marketplace` module is the discovery and management engine for
framework extensions. It powers the `baselith plugin marketplace` CLI:
searching and listing the remote registry, installing plugins from Git over
HTTPS, validating downloaded directories, and publishing a local plugin to the
official hub.

## Overview

```mermaid
graph TB
    CLI[baselith plugin marketplace] --> Registry[PluginRegistry]
    CLI --> Installer[PluginInstaller]
    CLI --> Publisher[PluginPublisher]
    CLI --> Auth[CredentialsManager / AuthService]

    Registry --> Remote[(registry.json)]
    Registry --> Cache[(cache/marketplace_registry.json)]
    Installer --> Validator[PluginValidator]
    Publisher --> Validator
    Publisher --> Hub[(Official Marketplace hub)]
```

### Module structure

```text
baselith/core/marketplace/
├── __init__.py       # Public exports
├── models.py         # MarketplacePlugin, PluginCategory, PluginStatus, RegistryData, PluginReview
├── registry.py       # PluginRegistry — discovery + caching
├── installer.py      # PluginInstaller — HTTPS-only Git clone install/uninstall
├── validator.py      # PluginValidator — structure/manifest checks
├── publisher.py      # PluginPublisher — zip + submit to the hub
└── auth.py           # CredentialsManager + AuthService (CLI credentials)
```

!!! note "Configuration lives in `baselith/core/config`"
    The marketplace has no `client.py`/`config.py` of its own. All URLs and
    cache TTLs come from `PluginConfig` (`baselith/core/config/plugins.py`), accessed
    via `get_plugin_config()`.

---

## Public API

Exported from `baselith.core.marketplace`:

```python
from baselith.core.marketplace import (
    PluginRegistry,
    MarketplacePlugin,
    PluginCategory,
    PluginStatus,
    PluginInstaller,
    InstallResult,
    InstallStatus,
    PluginValidator,
    ValidationResult,
    ValidationIssue,
)
```

`PluginPublisher` lives in `baselith.core.marketplace.publisher`; `CredentialsManager`
and `AuthService` live in `baselith.core.marketplace.auth`.

---

## Data models

`baselith/core/marketplace/models.py` defines the Pydantic models exchanged with the
registry.

### `MarketplacePlugin`

Metadata for a single plugin in the registry.

| Field | Type | Notes |
| ----- | ---- | ----- |
| `id` | `str` | Unique id (e.g. `org.plugin`) |
| `name` | `str` | Display name |
| `version` | `str` | Semantic version |
| `description` | `str \| None` | |
| `author` | `str \| None` | Defaults to `"unknown"` |
| `category` | `PluginCategory` | Defaults to `OTHER` |
| `status` | `PluginStatus` | Defaults to `AVAILABLE` |
| `downloads`, `stars`, `rating`, `rating_count` | numeric | Registry stats |
| `git_url` | `str \| None` | Aliased from `repository`; used for install |
| `homepage`, `license`, `tags` | | `license` defaults to `AGPL-3.0` |
| `dependencies`, `python_requires`, `plugin_dependencies` | | `plugin_dependencies` accepts list or dict shapes |
| `min_framework_version` | `str` | Defaults to `2.0.0` |

### Enums

- **`PluginCategory`**: `ALL`, `AGENT`, `TOOL`, `SECURITY`, `UTILITY`,
  `ANALYSIS`, `INTEGRATION`, `WORKFLOW`, `UI`, `OTHER`.
- **`PluginStatus`**: `AVAILABLE`, `INSTALLED`, `DISABLED`, `DEPRECATED`,
  `STABLE`, `BETA`.

### `RegistryData` & `PluginReview`

`RegistryData` is the top-level registry JSON shape (`version`,
`last_updated`, `plugins: list[MarketplacePlugin]`, optional `categories`).
`PluginReview` models a user review (`rating` 1–5, `title`, `content`).

---

## PluginRegistry

`baselith/core/marketplace/registry.py` — the discovery client. Fetches and caches the
remote registry, then provides listing and search.

```python
from baselith.core.marketplace import PluginRegistry, PluginCategory

registry = PluginRegistry()

# List everything, optionally filtered by category
plugins = await registry.list_plugins(category=PluginCategory.AGENT)

# Fetch one plugin by id
plugin = await registry.get_plugin("org.example")

# Weighted text search (name > id > description > tags)
results = await registry.search(query="scraper", force=False)
```

### Caching

- `fetch(force=False)` returns in-memory data, then the on-disk cache
  (`cache/marketplace_registry.json`) if it is fresher than
  `registry_cache_ttl` (default 3600s), then the remote URL. The cache's
  file `mtime` and the current time are both read as UTC-aware timestamps
  for that comparison.
- `file://` registry URLs are supported for testing/air-gapped use.
- On a failed remote fetch, the registry falls back to an existing (even
  expired) cache before raising `RuntimeError`.

---

## PluginInstaller

`baselith/core/marketplace/installer.py` — installs and removes plugins on disk.

```python
from baselith.core.marketplace import PluginInstaller

installer = PluginInstaller()
result = await installer.install(plugin, branch="main")
if result.status is InstallStatus.SUCCESS:
    print("Installed to", result.destination)

await installer.uninstall("example-plugin")
```

`install()` returns an `InstallResult` (`status`, `plugin_id`, `destination`,
`error`) with status drawn from `InstallStatus` (`SUCCESS`, `FAILED`,
`ALREADY_INSTALLED`, `VALIDATION_ERROR`).

### Install flow & hardening

1. **HTTPS-only Git URLs.** `_validate_git_url()` rejects any scheme other than
   `https`, URLs that embed credentials, or URLs without a host.
2. **Path containment.** `_resolve_plugin_dir()` treats the plugin name as a
   single directory segment and resolves it inside the configured plugins root,
   rejecting absolute paths and `..` traversal.
3. **Shallow clone.** `git clone --depth 1 -b <branch>` into the destination,
   then the `.git` directory is removed.
4. **Integrity + signature gate (before any build hook runs).**
   `_verify_integrity_pre_install()` runs **before** `pip install`, because
   `pip install <dir>` executes the plugin's build backend — arbitrary code — so
   a tampered or untrusted plugin must be rejected here, not only later at load
   time. It applies two checks, both fail-closed on any error:
    - **Integrity** — the tree matches the manifest's `integrity_sha256`
      (`verify_plugin_integrity`). This alone is weak against a hostile registry:
      the hash is self-declared, so whoever tampered with the tree also
      recomputed it.
    - **Publisher signature** — `enforce_plugin_signature` requires the
      manifest's `signature_ed25519` to verify against a pinned trust root when
      `BASELITH_REQUIRE_PLUGIN_SIGNATURES=true`. This is what actually stops
      registry-supplied RCE: an attacker who forges the hash cannot forge the
      signature. It is a **no-op when signature enforcement is disabled**, so the
      default behaviour is unchanged. A failed gate rolls back the cloned
      directory and returns `FAILED`.
5. **Dependencies.** If the cloned plugin has a `pyproject.toml`, its
   dependencies are installed with the running interpreter's pip
   (`sys.executable -m pip install`). A failed install rolls back the directory.
6. **Scrubbed child environment.** `git clone`, `pip install` and `pip uninstall`
   run with
   [`scrubbed_env(PACKAGE_INSTALL_ENV)`](security.md#child-process-environment),
   not a copy of `os.environ`. `pip install <dir>` executes the cloned tree's
   build backend, third-party code, and the settings loader has exported every
   `.env` secret (`SECRET_KEY`, database and LLM credentials) to the process
   environment; those no longer reach it. What installs need still does: `PATH`,
   `HOME`, the locale and temp directory, proxy and CA settings
   (`HTTP(S)_PROXY`, `NO_PROXY`, `SSL_CERT_FILE`, `REQUESTS_CA_BUNDLE`, ...),
   `PIP_*` and the usual compiler variables. If a private index needs a
   variable that is not on that list, put it in `pip.conf`/`PIP_*` rather than
   in an unrelated name.

`uninstall()` attempts a `pip uninstall` (same scrubbed environment) then removes
the directory (with the same path-containment guard).

---

## PluginValidator

`baselith/core/marketplace/validator.py` — validates a plugin directory's structure and
manifest before install/publish.

```python
from pathlib import Path
from baselith.core.marketplace import PluginValidator

result = PluginValidator().validate(Path("baselith/plugins/example-plugin"))
if not result.is_valid:
    for issue in result.errors:
        print(issue.level, issue.message)
```

`validate()` returns a `ValidationResult` (`is_valid`, `issues`, `metadata`)
exposing `.errors` and `.warnings` helpers over a list of `ValidationIssue`
(`level`, `message`, optional `file`).

Checks performed:

- **Errors**: missing `__init__.py`; missing both `manifest.yaml` and
  `pyproject.toml`; unparseable manifest; manifest without a `name`.
- **Warnings**: an incomplete manifest for marketplace indexing; a missing
  `router.py` (no API exposure).

When a valid manifest is present, its fields are extracted into a
`MarketplacePlugin` and returned as `result.metadata`.

---

## PluginPublisher

`baselith/core/marketplace/publisher.py` — packages a local plugin and submits it to the
official marketplace hub.

```python
from baselith.core.marketplace.publisher import PluginPublisher

publisher = PluginPublisher()
result = await publisher.publish(
    plugin_path="baselith/plugins/example-plugin",
    auth_token="<jwt>",        # or admin_key="<legacy key>"
)
```

Publish flow:

1. **Validate** the directory with `PluginValidator`; abort on errors.
2. **Compute the integrity hash** over the shipped, executable surface
   (`baselith.core.plugins.integrity.compute_plugin_hash`) and inject it into the
   manifest that ships in the archive. Since 0.27 that surface includes the
   compiled front-end bundle `ui/dist/**` and any `static/**` assets the
   console serves, so build the UI *before* publishing — see
   [Packaging › What is hashed](../plugins/packaging.md#what-is-hashed).
3. **Zip** the directory, excluding dev-only trees (`__pycache__`,
   `node_modules`, `.ruff_cache`, `.mypy_cache`, `.pytest_cache`, `build`,
   `dist`, `*.egg-info`, dotfiles, UI sources under `ui/src/`). Only compiled
   `ui/dist/` ships — and, from 0.27, only what ships is hashed.
4. **Submit** the archive to `/api/marketplace/plugins/submit` on the hub, using
   a Bearer `auth_token` or a legacy `admin_key`.

!!! warning "Publishing is locked to the official hub"
    `PluginPublisher` always uses `PluginConfig.OFFICIAL_MARKETPLACE_URL` for
    submission. The `registry_url` override is ignored for the submit endpoint
    to prevent redirection to a rogue registry. There is **no** Ed25519
    publisher-signing step — integrity is a SHA-256 hash injected into the
    manifest and verified by the loader.

---

## Authentication

`baselith/core/marketplace/auth.py` manages CLI credentials and remote identity
verification.

### `CredentialsManager`

Stores credentials in `~/.baselith/credentials.json` with restrictive
permissions (directory `0700`, file `0600`).

```python
from baselith.core.marketplace.auth import CredentialsManager

mgr = CredentialsManager()
await mgr.save_token(jwt, user_data={"email": "me@example.com"})
token = await mgr.load_token()
await mgr.save_api_key(api_key)
await mgr.delete_credentials()
```

`verify_token()` calls the Identity Provider's `/api/auth/verify` with the
Bearer token and returns the user profile or an error dict.

### `AuthService`

Higher-level helper over `CredentialsManager`:

- `get_current_identity(auth_url=None)` — loads the saved token and verifies
  it.
- `login_with_github(github_token, hub_url=None)` — exchanges a GitHub token
  (a PAT that can read the user's profile) for a marketplace JWT via the hub's
  `/api/marketplace/plugins/auth/github/exchange` endpoint and persists the
  JWT (plus the returned user profile) through `save_token`. The GitHub token
  is used once for the exchange and never stored. Returns
  `{"status": "success", "token", "user"}` or `{"status": "error", "message"}`.
- `sync_user_profile(auth_url=None)` — verifies the token and caches the user
  profile.

---

## Configuration

Marketplace URLs and cache behaviour come from `PluginConfig`
(`baselith/core/config/plugins.py`, env prefix `PLUGIN_`):

| Setting | Env var(s) | Default |
| ------- | ---------- | ------- |
| Official hub URL (publishing) | `OFFICIAL_MARKETPLACE_URL` (hardcoded source of truth) | `https://marketplace.baselithcore.xyz` |
| Registry URL (discovery/install) | `MARKETPLACE_CENTRAL_URL`, `PLUGIN_REGISTRY_URL`, `REGISTRY_URL` | `…/api/marketplace/plugins/registry.json` |
| Auth/IdP URL | `MARKETPLACE_AUTH_URL`, `PLUGIN_AUTH_URL`, `AUTH_URL` | `https://marketplace.baselithcore.xyz` |
| Registry cache TTL (seconds) | `PLUGIN_REGISTRY_CACHE_TTL` | `3600` |
| Plugin root (install target and runtime scan) | `PLUGIN_PLUGINS_PATH` | `plugins` |

The registry/auth URLs may be overridden (e.g. for local mirrors), but the
publish endpoint always targets `OFFICIAL_MARKETPLACE_URL`.

`PLUGIN_PLUGINS_PATH` is also the directory the runtime loads plugins from, so
a plugin installed there is picked up on the next start. Installs resolve it
through `baselith.core.config.plugins.plugin_install_root()`, which **never writes into
the installed package**: an explicit `PLUGIN_PLUGINS_PATH` is used as given (a
relative value against the working directory, created if missing); unset, the
target is `./plugins` under the working directory, created on first install.
Reading is broader — with no `./plugins` the runtime falls back to the bundled
`plugins` package in `site-packages` — and once `./plugins` exists the loader
scans it *and* the bundled package, the project's copy winning a name clash.
See [Plugins › PluginLoader](plugins.md#pluginloader).

!!! warning "Registry URL scheme + SSRF"
    The registry feeds the installer, so two guards apply. **Transport**:
    plaintext `http://` registry URLs are **rejected** on non-loopback hosts
    (MITM could redirect installs to attacker-controlled packages) — use
    `https://` or `file://`; `http://localhost` works for local testing, and
    `BASELITH_MARKETPLACE_ALLOW_HTTP=true` opts in on trusted networks only.
    **SSRF**: the registry host must not resolve to a loopback/private/
    link-local/cloud-metadata address (e.g. `https://169.254.169.254/…`),
    which would pivot the server into the internal network. The check is
    the framework's shared guard, `assert_url_safe` from
    [`baselith.core.security.ssrf`](security.md#ssrf-protection) (it used to
    go through the now-deprecated `baselith.core.webhooks.ssrf` shim; the
    behaviour is unchanged). Internal registries (on-prem/air-gapped) opt in
    via `BASELITH_MARKETPLACE_ALLOW_INTERNAL=true`. Both opt-ins are read by
    the shared boolean parser: an unrecognised value keeps the guard on and
    logs a warning ([Configuration › Boolean environment flags](config.md#boolean-environment-flags)).

!!! tip "Publish credentials"
    `baselith plugin marketplace publish` resolves its admin key in this
    order: the `--key` flag, the `MARKETPLACE_API_KEY` environment variable
    (handy in CI), then the credentials saved by `CredentialsManager`
    (`load_api_key()` for a legacy admin key, `load_token()` for the login
    JWT). The key is not a field on `PluginConfig`. Without any source the
    command aborts and asks you to run `baselith plugin marketplace login` or
    pass `--key`.

## Related

Detecting newer signed releases of installed plugins is covered in
[Plugin Updates](plugin-updates.md).
