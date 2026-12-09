"""Environment profile helpers for local setup flows.

**Why these files hold plaintext secrets.** ``ensure_dev_env`` and
``ensure_docker_core_env`` generate a ``DB_PASSWORD`` and a ``SECRET_KEY`` when
the file still carries a placeholder, and write them as ordinary ``KEY=value``
lines. That shape is dictated by the consumer: Docker Compose's ``env_file``
and pydantic-settings both read the file themselves, before any code of ours
runs, so there is nowhere to decrypt. An encrypted value would need its key
stored beside the ciphertext, which protects nothing.

The control that does apply is the filesystem: :func:`_write_env_file` is the
single writer here, and it creates the file ``0600`` and re-applies that mode
on every write, so the generated credentials are unreadable to other accounts
on the machine even when the repository checkout is group- or world-readable.
"""

import os
from hashlib import sha256
from pathlib import Path
from secrets import token_urlsafe

from baselith.core.cli.commands.doctor_checks import is_placeholder_secret

#: Owner read/write only. An env file holds a live database password and the
#: application signing key; the default 0644 of a fresh file hands both to
#: every account on the host.
_ENV_FILE_MODE = 0o600


def _write_env_file(path: Path, text: str) -> None:
    """Write *text* to *path* as an owner-only file.

    Args:
        path: The env file to write. Created when absent.
        text: The full file content, replacing whatever was there.
    """
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, _ENV_FILE_MODE)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)
    # os.open only applies the mode when it CREATES the file, so a file that
    # already existed keeps whatever mode it was given — including the 0644 an
    # earlier version of this module left behind.
    os.chmod(path, _ENV_FILE_MODE)


#: The local-development profile: what ``baselith config env`` merges into an
#: existing ``.env`` and what ``baselith init`` writes into a new project's.
#: Every key here is one a fresh install needs to *start* on a laptop:
#:
#: * ``APP_ENV=development`` — an undeclared environment is assumed to be
#:   production as soon as auth is enforced (the default), and production
#:   refuses to boot without a ``TRUSTED_HOSTS`` perimeter, JWT claim binding
#:   and a reachable, password-protected database.
#: * ``TRUSTED_HOSTS`` / ``HOST`` — validate the Host header for the loopback
#:   names and bind loopback only, so a laptop's dev server is not on the LAN.
#: * ``LLM_PROVIDER=ollama`` — the one provider that needs no API key. Naming
#:   it explicitly is what the LLM preflight asks for; ``LLM_MODEL`` matches
#:   the package default so ``ollama pull`` hints line up.
#:
#: ``SECRET_KEY`` and ``DB_PASSWORD`` are not here: they are generated fresh
#: (``secrets.token_urlsafe``) for every file, never shipped as a value.
DEV_DEFAULTS = {
    "APP_ENV": "development",
    "CORE_DEBUG": "true",
    "CORE_DATA_DIR": "./data",
    "HOST": "127.0.0.1",
    "PORT": "8000",
    "TRUSTED_HOSTS": '["localhost","127.0.0.1","[::1]"]',
    "LLM_PROVIDER": "ollama",
    "LLM_MODEL": "llama3.2",
    "POSTGRES_ENABLED": "true",
    "DB_HOST": "localhost",
    "DB_PORT": "5432",
    "DB_NAME": "baselithcore",
    "DB_USER": "baselithcore",
    "DB_SSL_MODE": "disable",
    "CACHE_BACKEND": "local",
    "CACHE_REDIS_URL": "redis://localhost:6379/1",
    "QUEUE_REDIS_URL": "redis://localhost:6379/2",
    "GRAPH_DB_ENABLED": "true",
    "GRAPH_DB_URL": "redis://localhost:6379",
    "VECTORSTORE_PROVIDER": "qdrant",
    "VECTORSTORE_QDRANT_HOST": "localhost",
    "VECTORSTORE_PORT": "6333",
    "VECTORSTORE_GRPC_PORT": "6334",
    "VECTORSTORE_QDRANT_MODE": "server",
    "TELEMETRY_ENABLED": "false",
    "DB_MIGRATIONS_ON_STARTUP": "false",
}

DOCKER_CORE_DEFAULTS = {
    "CORE_APP_NAME": "Baselith-Core",
    "CORE_DEBUG": "false",
    "CORE_PLUGIN_DIR": "/app/plugins",
    "CORE_DATA_DIR": "/app/data",
    "CORE_DOCUMENTS_DIR": "/app/documents",
    "CORE_DETERMINISTIC_MODE": "false",
    # Container bind address and port are fixed by docker-compose.core.yml.
    # Host interface the API port is published on. Loopback by default: this
    # stack runs with AUTH_REQUIRED=false, so it must not be reachable from the
    # network unless the operator says so (0.0.0.0).
    "BASELITH_BIND_ADDRESS": "127.0.0.1",
    "BASELITH_HTTP_PORT": "8000",
    "BASELITH_POSTGRES_PORT": "5432",
    "BASELITH_REDIS_PORT": "6379",
    "BASELITH_QDRANT_PORT": "6333",
    "WEB_CONCURRENCY": "1",
    "LOG_LEVEL_CONSOLE": "INFO",
    "LOG_LEVEL_FILE": "INFO",
    "LOG_JSON": "true",
    "LOG_MASKING_ENABLED": "true",
    "TELEMETRY_ENABLED": "false",
    "POSTGRES_ENABLED": "true",
    "DB_HOST": "postgres",
    "DB_PORT": "5432",
    "DB_NAME": "baselithcore",
    "DB_USER": "baselithcore",
    "DB_SSL_MODE": "disable",
    "DB_POOL_MIN_SIZE": "1",
    "DB_POOL_MAX_SIZE": "5",
    "DB_POOL_TIMEOUT": "30.0",
    "GRAPH_DB_ENABLED": "true",
    "GRAPH_DB_URL": "redis://redis:6379",
    "GRAPH_DB_NAME": "agent_graph",
    "GRAPH_RAG_ENABLED": "false",
    "GRAPH_DB_TIMEOUT": "2.0",
    "CACHE_BACKEND": "redis",
    "CACHE_REDIS_URL": "redis://redis:6379/1",
    "QUEUE_REDIS_URL": "redis://redis:6379/2",
    "CACHE_REDIS_PREFIX": "baselithcore",
    "VECTORSTORE_PROVIDER": "qdrant",
    "VECTORSTORE_QDRANT_HOST": "qdrant",
    "VECTORSTORE_PORT": "6333",
    "VECTORSTORE_GRPC_PORT": "6334",
    "VECTORSTORE_COLLECTION_NAME": "documents",
    "VECTORSTORE_QDRANT_MODE": "server",
    "VECTORSTORE_EMBEDDING_MODEL": "BAAI/bge-m3",
    "VECTORSTORE_EMBEDDING_DIM": "1024",
    "VECTORSTORE_EMBEDDING_FALLBACK_MODEL": "sentence-transformers/all-MiniLM-L6-v2",
    "VECTORSTORE_EMBEDDING_FALLBACK_DIM": "384",
    "DOCUMENTS_PDF_READER": "auto",
    "DOCLING_TARGET_CHUNK_TOKENS": "240",
    "DOCLING_CONTEXT_TOKENS": "520",
    "LLM_PROVIDER": "openai",
    "LLM_MODEL": "gpt-6-luna",
    "LLM_OPENAI_REASONING_EFFORT": "none",
    "LLM_API_KEY": "",
    "LLM_API_BASE": "",
    "LLM_ENABLE_CACHE": "true",
    "LLM_TEMPERATURE": "0.7",
    "VISION_PROVIDER": "openai",
    "VISION_OPENAI_API_KEY": "",
    "VISION_OLLAMA_HOST": "http://host.docker.internal:11434",
    "PLUGIN_ENABLED": "true",
    "PLUGIN_AUTO_LOAD": "true",
    "PLUGIN_CONFIG_PATH": "/app/configs/plugins.yaml",
    "AUTH_REQUIRED": "false",
    "ALLOW_ORIGINS": '["*"]',
    "CHAT_GUARDRAILS_ENABLED": "false",
    "BASELITH_RUN_MIGRATIONS": "true",
}


def ensure_dev_env(
    env_path: Path | None = None, *, seed: str | None = None
) -> list[str]:
    """Ensure a ``.env`` has portable developer defaults.

    Adds every :data:`DEV_DEFAULTS` key the file lacks (or leaves blank) and
    replaces a blank or placeholder ``SECRET_KEY``/``DB_PASSWORD`` with a
    freshly generated one. A value the file already sets is never changed, so
    running it again is a no-op.

    Args:
        env_path: The file to create or normalize; ``./.env`` by default.
        seed: Text a *new* file starts from. ``None`` copies the working
            directory's ``.env.example`` (or ``configs/.env.base``) — the
            behaviour a repository checkout wants — and an explicit seed is
            how ``baselith init`` keeps a checkout's template out of a new
            project.

    Returns:
        The keys that were added or generated.
    """
    path = env_path or Path.cwd() / ".env"
    if not path.exists():
        if seed is not None:
            _write_env_file(path, seed)
        else:
            source = Path.cwd() / ".env.example"
            if not source.exists():
                source = Path.cwd() / "configs" / ".env.base"
            if source.exists():
                _write_env_file(path, source.read_text(encoding="utf-8"))
            else:
                _write_env_file(path, "")

    lines = path.read_text(encoding="utf-8").splitlines()
    values = _parse_env(lines)
    changed: list[str] = []

    for key, value in DEV_DEFAULTS.items():
        if key not in values or values[key] == "":
            lines.append(f"{key}={value}")
            values[key] = value
            changed.append(key)

    current_password = values.get("DB_PASSWORD")
    if is_placeholder_secret(current_password):
        generated = token_urlsafe(32)
        lines, replaced = _set_env_value(lines, "DB_PASSWORD", generated)
        if not replaced:
            lines.append(f"DB_PASSWORD={generated}")
        changed.append("DB_PASSWORD")

    current_secret = values.get("SECRET_KEY")
    if is_placeholder_secret(current_secret):
        generated = token_urlsafe(48)
        lines, replaced = _set_env_value(lines, "SECRET_KEY", generated)
        if not replaced:
            lines.append(f"SECRET_KEY={generated}")
        changed.append("SECRET_KEY")

    if changed:
        _write_env_file(path, "\n".join(lines).rstrip() + "\n")
    return changed


def write_project_env(
    path: Path, header: str = "", *, force: bool = False
) -> list[str]:
    """Write a new project's ``.env`` from the development profile.

    The same profile ``baselith config env`` applies (:func:`ensure_dev_env`),
    starting from *header* instead of a checkout's ``.env.example``.

    Args:
        path: The ``.env`` to create; written ``0600``.
        header: Comment block the file starts with.
        force: Replace an existing file. Without it an existing ``.env`` is
            refused: it may hold the only copy of a credential.

    Returns:
        The keys written.

    Raises:
        FileExistsError: *path* exists and *force* is false.
    """
    if path.exists():
        if not force:
            raise FileExistsError(f"{path} already exists; refusing to overwrite it")
        path.unlink()
    return ensure_dev_env(path, seed=header)


def ensure_docker_core_env(env_path: Path | None = None) -> list[str]:
    """Create or normalize the local Docker core env file."""
    path = env_path or Path.cwd() / "configs" / ".env.docker.core"
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        source = Path.cwd() / "configs" / ".env.docker.core.example"
        if source.exists():
            _write_env_file(path, source.read_text(encoding="utf-8"))
        else:
            _write_env_file(path, "")

    lines = path.read_text(encoding="utf-8").splitlines()
    values = _parse_env(lines)
    changed: list[str] = []

    if "COMPOSE_PROJECT_NAME" not in values:
        project_name = _compose_project_name(Path.cwd())
        lines.append(f"COMPOSE_PROJECT_NAME={project_name}")
        values["COMPOSE_PROJECT_NAME"] = project_name
        changed.append("COMPOSE_PROJECT_NAME")

    for key, value in DOCKER_CORE_DEFAULTS.items():
        if key not in values:
            lines.append(f"{key}={value}")
            values[key] = value
            changed.append(key)

    current_password = values.get("DB_PASSWORD")
    if is_placeholder_secret(current_password):
        generated = token_urlsafe(32)
        lines, replaced = _set_env_value(lines, "DB_PASSWORD", generated)
        if not replaced:
            lines.append(f"DB_PASSWORD={generated}")
        changed.append("DB_PASSWORD")

    current_secret = values.get("SECRET_KEY")
    if is_placeholder_secret(current_secret):
        generated = _local_secret_key() or token_urlsafe(48)
        lines, replaced = _set_env_value(lines, "SECRET_KEY", generated)
        if not replaced:
            lines.append(f"SECRET_KEY={generated}")
        changed.append("SECRET_KEY")

    if changed:
        _write_env_file(path, "\n".join(lines).rstrip() + "\n")
    return changed


def set_docker_core_image(image: str, env_path: Path | None = None) -> bool:
    """Persist the API base image used by the standalone Docker runtime."""
    path = env_path or Path.cwd() / "configs" / ".env.docker.core"
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    values = _parse_env(lines)

    if values.get("BASELITH_CORE_IMAGE") == image:
        return False

    lines, replaced = _set_env_value(lines, "BASELITH_CORE_IMAGE", image)
    if not replaced:
        lines.append(f"BASELITH_CORE_IMAGE={image}")
    _write_env_file(path, "\n".join(lines).rstrip() + "\n")
    return True


def _local_secret_key() -> str | None:
    local_env = Path.cwd() / ".env"
    if not local_env.is_file():
        return None
    values = _parse_env(local_env.read_text(encoding="utf-8").splitlines())
    secret_key = values.get("SECRET_KEY")
    if is_placeholder_secret(secret_key):
        return None
    return secret_key


def _compose_project_name(project_root: Path) -> str:
    digest = sha256(str(project_root.resolve()).encode("utf-8")).hexdigest()[:8]
    stem = "".join(
        char.lower() if char.isalnum() else "-" for char in project_root.name
    ).strip("-")
    return f"{stem or 'baselithcore'}-{digest}"


def _parse_env(lines: list[str]) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        values[key.strip()] = value.strip().strip("'\"")
    return values


def _set_env_value(lines: list[str], key: str, value: str) -> tuple[list[str], bool]:
    updated: list[str] = []
    replaced = False
    for line in lines:
        stripped = line.strip()
        if not stripped.startswith("#") and "=" in stripped:
            current, _ = stripped.split("=", 1)
            if current.strip() == key:
                updated.append(f"{key}={value}")
                replaced = True
                continue
        updated.append(line)
    return updated, replaced


__all__ = [
    "DEV_DEFAULTS",
    "ensure_dev_env",
    "ensure_docker_core_env",
    "set_docker_core_image",
    "write_project_env",
]
