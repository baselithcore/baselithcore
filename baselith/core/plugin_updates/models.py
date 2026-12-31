"""Data models for plugin updates: releases, verdicts and check reports."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict

from .upgrade_models import PluginInstallGuidance, UpgradeInstructions


class Refusal(StrEnum):
    """Why a release is not offered or not installable."""

    MANIFEST_INVALID = "manifest_invalid"
    NAME_MISMATCH = "name_mismatch"
    VERSION_MISMATCH = "version_mismatch"
    INTEGRITY_MISMATCH = "integrity_mismatch"
    SIGNATURE_INVALID = "signature_invalid"
    NO_TRUSTED_KEYS = "no_trusted_keys"
    NOT_NEWER = "not_newer"
    INCOMPATIBLE_CORE = "incompatible_core"
    NEEDS_ENVIRONMENT_UPDATE = "needs_environment_update"
    ARTIFACT_MISSING = "artifact_missing"
    ARTIFACT_CHECKSUM = "artifact_checksum"
    LEGACY_RELEASE = "legacy_release"
    FILES_MISMATCH = "files_mismatch"
    SOURCE_ERROR = "source_error"
    #: Provenance mode: the release was not created by the mirror's own
    #: release workflow.
    UNTRUSTED_RELEASE_AUTHOR = "untrusted_release_author"
    #: Provenance mode: the release tag no longer points at the commit the
    #: release was created from.
    TAG_MOVED = "tag_moved"
    #: Provenance mode: the tagged commit is not on the repository's default
    #: branch (a release cut from a side branch, or retargeted to one).
    NOT_ON_DEFAULT_BRANCH = "not_on_default_branch"


#: How a deployment decides that a published plugin release is genuine.
#: ``provenance``: a GitHub release created by the mirror repository's own
#: release workflow, whose manifest at the tagged commit agrees with it.
#: ``signed``: an Ed25519-signed release (``release.json`` plus tarball).
TrustMode = Literal["provenance", "signed"]


class VerificationResult(BaseModel):
    """Outcome of verifying an unpacked release; ``ok`` when nothing refused it."""

    model_config = ConfigDict(frozen=True)

    refusal: Refusal | None = None
    detail: str = ""

    @property
    def ok(self) -> bool:
        """True when the release passed every check."""
        return self.refusal is None


class SignedAssets(BaseModel):
    """Whether a release's signed assets (release.json + tarball) verified here.

    Computed by the check in both trust modes whenever the release carries the
    two assets, and cached with the report. ``tarball_sha256`` pins what an
    install may use; ``host_build_required`` is read from the verified
    manifest (a release that is not self-contained).
    """

    model_config = ConfigDict(frozen=True)

    verified: bool
    refusal: Refusal | None = None
    detail: str = ""
    tarball_sha256: str | None = None
    files_count: int = 0
    host_build_required: bool = False


class ApplyBlocker(StrEnum):
    """Why a one-click install is not offered, in console order."""

    APPLY_DISABLED = "apply_disabled"
    NOT_HOST_INSTALL = "not_host_install"
    OVERLAY_UNCONFIGURED = "overlay_unconfigured"
    UPDATER_OFFLINE = "updater_offline"
    UPDATER_MISMATCH = "updater_mismatch"
    UNSIGNED_RELEASE = "unsigned_release"
    SIGNATURE_FAILED = "signature_failed"
    NEEDS_ENVIRONMENT_UPDATE = "needs_environment_update"
    HOST_BUILD_REQUIRED = "host_build_required"
    #: Core only: no ``UPDATE_APPLY_BACKUP_COMMAND``; a core run needs a backup.
    BACKUP_UNCONFIGURED = "backup_unconfigured"
    #: Core only: no ``UPDATE_APPLY_UPDATER_RESTART_COMMAND``; a core run ends
    #: with the updater restarting itself onto the new version.
    UPDATER_RESTART_UNCONFIGURED = "updater_restart_unconfigured"
    #: Core only: the checkout has tracked changes outside the ignored paths
    #: (or its state cannot be read).
    TREE_DIRTY = "tree_dirty"
    #: Core only: the signed manifest says ``migrations: breaking``.
    BREAKING_MIGRATION = "breaking_migration"
    #: Core only: the release crosses a major version.
    MAJOR_JUMP = "major_jump"
    #: Core only: ``UPDATE_APPLY_CORE_ENABLED`` is off.
    CORE_DISABLED = "core_disabled"
    #: Core only: a host install the core driver cannot update (not a git
    #: checkout, e.g. ``pip``).
    CORE_INSTALL_UNSUPPORTED = "core_install_unsupported"
    #: Core only: the installed public core is older than the release's signed
    #: ``min_core_version`` (upgrade through an intermediate release first).
    CORE_TOO_OLD = "core_too_old"
    #: Core only, compose driver: a ``UPDATE_APPLY_COMPOSE_*`` setting it needs
    #: is missing (project, directory, files, override, image or services).
    COMPOSE_UNCONFIGURED = "compose_unconfigured"
    #: Core only, compose driver: the signed manifest names no image digest, so
    #: there is no verified image to switch the stack to.
    DIGEST_UNAVAILABLE = "digest_unavailable"
    RUN_ACTIVE = "run_active"


class PluginApplyStatus(BaseModel):
    """Whether one available update may be installed with one click here."""

    model_config = ConfigDict(frozen=True)

    installable: bool
    blockers: list[ApplyBlocker] = []
    detail: str = ""
    active_run: str | None = None


class ReleaseInfo(BaseModel):
    """A published release of a plugin, as reported by its source."""

    model_config = ConfigDict(frozen=True)

    plugin: str
    version: str
    tag: str
    published_at: datetime | None
    notes: str = ""
    html_url: str = ""
    tarball_url: str | None = None
    release_json_url: str | None = None
    #: API URL of the ``distribution-release.json`` asset (a distribution
    #: release signed for one-click core installs), when the release has one.
    distribution_manifest_url: str | None = None
    #: Login of the account that created the release (``author.login``).
    author: str | None = None
    #: Numeric id of that account (``author.id``).
    author_id: int | None = None
    #: Account type of that account (``author.type``: ``User``, ``Bot``...).
    author_type: str | None = None
    #: The release's ``target_commitish`` as GitHub reports it.
    target_commitish: str | None = None


class ReleaseProvenance(BaseModel):
    """Where a release came from: who published it, from which commit, when.

    ``commit_url`` is the commit's page on the plugin's repository (https,
    built from the repository slug and a validated SHA, never taken from
    the release body).
    """

    model_config = ConfigDict(frozen=True)

    author: str | None = None
    commit_sha: str | None = None
    commit_url: str | None = None
    published_at: datetime | None = None


class UpdateCandidate(BaseModel):
    """One plugin's update status."""

    plugin: str
    installed_version: str | None
    latest: ReleaseInfo | None
    available: bool
    refusal: Refusal | None = None
    detail: str = ""
    #: How the release reaches this deployment; stamped when served, never
    #: cached (an available update only).
    install: PluginInstallGuidance | None = None
    #: The trust mode the release was checked under (None: not checked).
    trust: TrustMode | None = None
    #: Who published the release, from which commit (when known).
    provenance: ReleaseProvenance | None = None
    #: The signed-asset verification outcome (None: not attempted).
    signed_assets: SignedAssets | None = None
    #: The one-click install verdict; stamped when served, never cached.
    apply: PluginApplyStatus | None = None


class Advisory(BaseModel):
    """A published GitHub Security Advisory for one vulnerable version range."""

    model_config = ConfigDict(frozen=True)

    ghsa_id: str
    severity: str  # "critical" | "high" | "medium" | "low" | "unknown"
    summary: str
    html_url: str
    vulnerable_range: str
    patched_versions: str


class SystemUpdate(BaseModel):
    """Status of the running core against the public core project's releases.

    ``installed_version`` is the public core release the running tree
    corresponds to (``baselith.core._core_version.CORE_VERSION``), never a downstream
    distribution's own version, and ``repo`` is the public core repository.
    ``upgrade_guide_url`` is the operator's upgrade instructions
    (``SYSTEM_UPGRADE_GUIDE_URL``), stamped from the current configuration
    whenever the report is served. ``upgrade_path`` is computed by the check
    from the published releases: the stops, in order, of an upgrade that
    crosses a major version (the latest release of each major on the way, then
    the latest release), empty for a direct upgrade. ``upgrade`` is the
    version-specific instructions for this deployment's installation method,
    stamped when served and never cached. Notice only: nothing is ever
    installed from this data.
    """

    component: str = "core"
    repo: str
    installed_version: str
    latest: ReleaseInfo | None = None
    available: bool = False
    behind: int = 0
    major: bool = False
    security: bool = False
    severity: str | None = None
    advisories: list[Advisory] = []
    error: str | None = None
    upgrade_guide_url: str | None = None
    upgrade_path: list[str] = []
    upgrade: UpgradeInstructions | None = None


class CheckReport(BaseModel):
    """Result of a full update check across plugins and the framework.

    ``system`` compares the public core release the tree contains with the
    public core's releases. ``distribution`` (``component="distribution"``)
    compares a downstream distribution's own version with that
    distribution's releases; it is ``None`` in the public core, when its check
    is off, and in every report saved before it existed.
    """

    checked_at: datetime
    candidates: list[UpdateCandidate]
    error: str | None = None
    system: SystemUpdate | None = None
    distribution: SystemUpdate | None = None


__all__ = [
    "Advisory",
    "ApplyBlocker",
    "CheckReport",
    "PluginApplyStatus",
    "Refusal",
    "ReleaseInfo",
    "ReleaseProvenance",
    "SignedAssets",
    "SystemUpdate",
    "TrustMode",
    "UpdateCandidate",
    "VerificationResult",
]
