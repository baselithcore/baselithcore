"""One-click plugin update (host installs): the updater's and the console's settings.

Off by default (``UPDATE_APPLY_ENABLED=false``). Read by the web process (to
decide whether a candidate is installable) and by ``baselith plugin-updater
serve`` (to execute). Environment prefix ``UPDATE_APPLY_``.
"""

from __future__ import annotations

import os
import re
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from pydantic import Field, ValidationInfo, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from baselith.core.config._collections import csv_list
from baselith.core.config.overrides import overridable

#: A compose project name as ``docker compose -p`` accepts it.
_PROJECT = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")
#: A compose service name usable as an image repository component.
_SERVICE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,62}$")
#: An image repository (optional registry host and port), no tag, no digest.
_REPOSITORY = re.compile(
    r"^[a-z0-9]+(?:[.-][a-z0-9]+)*(?::[0-9]{1,5})?(?:/[a-z0-9]+(?:[._-][a-z0-9]+)*)+$"
)


class UpdateApplyConfig(BaseSettings):
    """Settings of the plugin updater (``UPDATE_APPLY_*``)."""

    model_config = SettingsConfigDict(
        env_prefix="UPDATE_APPLY_", case_sensitive=False, extra="ignore"
    )

    enabled: bool = Field(
        default=False, description="Kill switch: one-click plugin updates on this host"
    )
    state_dir: Path = Field(
        default=Path("data/plugin_updates/apply"),
        description="Run store shared by the API and the updater",
    )
    restart_command: Annotated[list[str], NoDecode] = Field(
        default_factory=list,
        description="argv (JSON list or comma-separated) that restarts the API service; no shell",
    )
    restart_timeout_seconds: int = Field(
        default=60, ge=5, le=600, description="Timeout of the restart command"
    )
    health_url: str = Field(
        default="http://127.0.0.1:8000/health/ready",
        description="Readiness URL probed after a restart",
    )
    health_timeout_seconds: int = Field(
        default=180,
        ge=30,
        le=1800,
        description="Deadline for the post-restart health check",
    )
    stable_seconds: int = Field(
        default=20,
        ge=5,
        le=300,
        description="Readiness must hold this long without a failure",
    )
    keep_versions: int = Field(
        default=2, ge=2, le=10, description="Store entries kept per plugin"
    )
    schema_init: bool = Field(
        default=True,
        description="Run `baselith plugin schema-init --plugin <name>` before the restart",
    )
    schema_env_file: Path | None = Field(
        default=None,
        description="dotenv with the schema owner's DB credentials, for schema-init only",
    )
    heartbeat_seconds: int = Field(
        default=5, ge=1, le=60, description="Updater heartbeat period"
    )
    poll_seconds: float = Field(
        default=2.0,
        ge=0.2,
        le=30.0,
        description="Updater poll period for approved runs",
    )
    approval_ttl_seconds: int = Field(
        default=24 * 3600,
        ge=60,
        le=30 * 24 * 3600,
        description="Expiry of approval requests created without their own window",
    )
    core_enabled: bool = Field(
        default=False,
        description="One-click core (distribution) installs on this host; needs "
        "UPDATE_APPLY_ENABLED too",
    )
    backup_command: Annotated[list[str], NoDecode] = Field(
        default_factory=list,
        description="argv (JSON list or comma-separated) run before a core install; "
        "no shell; a core install is refused without it",
    )
    backup_timeout_seconds: int = Field(
        default=1800, ge=10, le=14400, description="Timeout of the backup command"
    )
    ignored_paths: Annotated[list[str], NoDecode] = Field(
        default_factory=list,
        description="Checkout-relative POSIX paths whose tracked changes do not "
        "make the tree dirty for a core install (e.g. a built ui/dist)",
    )
    updater_restart_command: Annotated[list[str], NoDecode] = Field(
        default_factory=list,
        description="argv that restarts the updater itself after a core install "
        "(non-blocking, e.g. systemctl --no-block restart); no shell; a core "
        "install is refused without it",
    )
    finalize_timeout_seconds: int = Field(
        default=900,
        ge=60,
        le=86400,
        description="How long a core run may stay finalizing (the updater "
        "restarting onto the new version) before it is closed: succeeded when "
        "the API serves the target, else failed with finalize_timeout",
    )
    policy_tick_seconds: int = Field(
        default=60,
        ge=10,
        le=3600,
        description="How often the updater evaluates the auto-apply policy",
    )
    policy_estimate_seconds: int = Field(
        default=300,
        ge=30,
        le=14400,
        description="Run duration the policy assumes for a subject with no "
        "successful run on record (a run must fit in what is left of the window)",
    )
    min_free_mb: int = Field(
        default=512,
        ge=0,
        le=1_048_576,
        description="Free disk space (MB) below which the pre-flight warns "
        "(disk_low); 0 turns the warning off",
    )
    core_driver: Literal["host", "compose"] = Field(
        default="host",
        description="How a core install is applied: host (a git checkout under "
        "systemd) or compose (a Docker Compose stack, switched to the release's "
        "signed image digest)",
    )
    compose_project: str = Field(
        default="", description="Docker Compose project name (docker compose -p)"
    )
    compose_project_dir: Path | None = Field(
        default=None,
        description="Absolute project directory; the updater must see it at the "
        "same path as the host does",
    )
    compose_files: Annotated[list[str], NoDecode] = Field(
        default_factory=list,
        description="Compose files of the stack, in order (JSON list or "
        "comma-separated; a relative path is under UPDATE_APPLY_COMPOSE_PROJECT_DIR); "
        "the override file is added after them",
    )
    compose_override: Path | None = Field(
        default=None,
        description="Absolute path of the override file the updater writes "
        "(the image of each service); include it in every manual docker compose "
        "command of the stack",
    )
    compose_image: str = Field(
        default="",
        description="Image repository of the release (e.g. ghcr.io/acme/app), "
        "without tag or digest; the signed manifest supplies the digest",
    )
    compose_services: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["api", "worker"],
        description="Services that run the release image and are recreated by "
        "a core install",
    )
    compose_updater_service: str = Field(
        default="",
        description="The updater's own service: it gets the release image in "
        "the override and is recreated by UPDATE_APPLY_UPDATER_RESTART_COMMAND",
    )
    compose_migrate_service: str = Field(
        default="api",
        description="Service whose one-off container runs the migrations on the "
        "release image; must be one of UPDATE_APPLY_COMPOSE_SERVICES (only those "
        "are switched to it)",
    )
    compose_pull_timeout_seconds: int = Field(
        default=1800, ge=60, le=7200, description="Timeout of the image pull"
    )
    compose_up_timeout_seconds: int = Field(
        default=600,
        ge=30,
        le=3600,
        description="Timeout of docker compose up when the services are recreated",
    )

    @model_validator(mode="after")
    def _absolute_state_dir(self) -> UpdateApplyConfig:
        # The API and the updater are separate processes that may not share a
        # cwd, so the store must be an absolute path. A relative value (the
        # default included) is resolved against the cwd at load; with the switch
        # on in production it is refused instead, so nothing guesses a location.
        if not self.state_dir.is_absolute():
            if self.enabled and os.environ.get("APP_ENV", "").lower() == "production":
                raise ValueError(
                    "state_dir must be absolute when UPDATE_APPLY_ENABLED and APP_ENV=production"
                )
            self.state_dir = self.state_dir.resolve()
        return self

    @field_validator(
        "restart_command",
        "backup_command",
        "updater_restart_command",
        "ignored_paths",
        "compose_files",
        "compose_services",
        mode="before",
    )
    @classmethod
    def _parse_argv(cls, value: Any) -> Any:
        return csv_list(value)

    @field_validator("restart_command", "backup_command", "updater_restart_command")
    @classmethod
    def _argv(cls, value: list[str], info: ValidationInfo) -> list[str]:
        if any(not item or "\x00" in item for item in value):
            raise ValueError(
                f"{info.field_name} items must be non-empty and contain no NUL"
            )
        return value

    @field_validator("ignored_paths")
    @classmethod
    def _relative_paths(cls, value: list[str]) -> list[str]:
        out: list[str] = []
        for item in value:
            path = item.rstrip("/")
            parts = path.split("/")
            if (
                not path
                or path.startswith("/")
                or "\\" in path
                or "\x00" in path
                or any(part in ("", ".", "..") for part in parts)
            ):
                raise ValueError(
                    "ignored_paths must be relative POSIX paths without '.' or '..'"
                )
            out.append(path)
        return out

    @field_validator("health_url")
    @classmethod
    def _http(cls, value: str) -> str:
        parts = urlsplit(value)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError("health_url must be an http(s) URL with a host")
        return value

    @field_validator("compose_project")
    @classmethod
    def _project(cls, value: str) -> str:
        if value and not _PROJECT.fullmatch(value):
            raise ValueError("compose_project must be a lowercase compose project name")
        return value

    @field_validator(
        "compose_services", "compose_updater_service", "compose_migrate_service"
    )
    @classmethod
    def _services(cls, value: Any, info: ValidationInfo) -> Any:
        names = value if isinstance(value, list) else [value] if value else []
        if any(not _SERVICE.fullmatch(n) for n in names):
            raise ValueError(
                f"{info.field_name} must be lowercase compose service names"
            )
        return value

    @field_validator("compose_files")
    @classmethod
    def _files(cls, value: list[str]) -> list[str]:
        if any(not item or "\x00" in item for item in value):
            raise ValueError("compose_files must be file paths")
        return value

    @field_validator("compose_project_dir", "compose_override")
    @classmethod
    def _absolute(cls, value: Path | None, info: ValidationInfo) -> Path | None:
        if value is not None and not value.is_absolute():
            raise ValueError(f"{info.field_name} must be an absolute path")
        return value

    @field_validator("compose_image")
    @classmethod
    def _repository(cls, value: str) -> str:
        if value and not _REPOSITORY.fullmatch(value):
            raise ValueError(
                "compose_image must be an image repository without tag or digest"
            )
        return value

    @property
    def restart_configured(self) -> bool:
        """True when a restart command is set."""
        return bool(self.restart_command)

    @property
    def compose_configured(self) -> bool:
        """The compose core driver is selected and has everything it needs."""
        return (
            self.core_driver == "compose"
            and bool(self.compose_project)
            and self.compose_project_dir is not None
            and bool(self.compose_files)
            and self.compose_override is not None
            and bool(self.compose_image)
            and bool(self.compose_services)
            and self.compose_migrate_service in self.compose_services
        )

    @property
    def can_restart_api(self) -> bool:
        """The updater can restart the API: a restart command, or compose itself."""
        return self.restart_configured or self.compose_configured

    @property
    def backup_configured(self) -> bool:
        """True when a backup command is set (a core install needs one)."""
        return bool(self.backup_command)


@overridable(UpdateApplyConfig)
@lru_cache(maxsize=1)
def get_update_apply_config() -> UpdateApplyConfig:
    """The cached settings (the updater re-reads nothing else across runs)."""
    return UpdateApplyConfig()


__all__ = ["UpdateApplyConfig", "get_update_apply_config"]
