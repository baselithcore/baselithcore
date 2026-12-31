"""The compose driver's docker seam and the compose steps it is built from.

A Docker Compose stack is switched between images by one file the updater
owns, the **override** (``UPDATE_APPLY_COMPOSE_OVERRIDE``): for each service
that runs the release image it sets ``image:`` (a digest reference, or a local
rollback tag), resets ``build:`` and forbids pulls, so ``docker compose up``
recreates exactly those services on exactly that image. Every command names
the stack's files, the override last, as the operator's own commands must.

Two seams, as for the host driver: the plain
:class:`~.._io.CommandRunner` (exit code only, output inherited, used for the
pull, the migrations and ``up``) and :class:`DockerRunner`, which captures
stdout for the two reads (``compose ps -q`` and ``inspect``). Each docker
command runs with the environment an operator's clean shell would hand the
CLI (:func:`docker_env`), never the updater's own: compose interpolates the
stack's files from its environment before the project ``.env``, so a value
the updater happens to hold would otherwise leak into the recreated
services. The schema owner's credentials are added only to the migration's
environment and named (``-e NAME``, no value) on its command line.
"""

from __future__ import annotations

import logging
import os
import re
import subprocess  # nosec B404 - argv lists only, never a shell
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple, Protocol

from baselith.core.config.plugin_update_apply import UpdateApplyConfig

from .._io import CommandRunner
from .._store_io import _RUN_ID, _atomic_write, _read
from ._core_steps import SCHEMA_MAY_HAVE_ADVANCED, StepFailure

logger = logging.getLogger(__name__)

#: Largest stdout kept from one docker read.
STDOUT_CAP = 1 << 20
#: What an operator's shell hands the docker CLI; nothing else is passed.
PASSED_ENV = (
    "PATH",
    "HOME",
    "LANG",
    "LC_ALL",
    "TMPDIR",
    "XDG_RUNTIME_DIR",
    "DOCKER_HOST",
    "DOCKER_CONTEXT",
    "DOCKER_CONFIG",
    "DOCKER_CERT_PATH",
    "DOCKER_TLS_VERIFY",
)
#: Local repository of the rollback anchors: ``<prefix>/<project>/<service>``.
ROLLBACK_REPOSITORY = "baselith-rollback"
_READ_TIMEOUT = 60.0
_TAG_TIMEOUT = 60.0
_MIGRATE_TIMEOUT = 1800.0
_SCHEMA_INIT_TIMEOUT = 600.0
#: A reference the override may name: ``repo@sha256:<64 hex>`` or ``repo:tag``.
_REF = re.compile(
    r"^[a-z0-9]+(?:[._/:-][a-z0-9]+)*(?:@sha256:[0-9a-f]{64}|:[A-Za-z0-9_][A-Za-z0-9_.-]{0,127})$"
)
_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
_IMAGE_ID = re.compile(r"^sha256:[0-9a-f]{64}$")
_CONTAINER_ID = re.compile(r"^[0-9a-f]{12,64}$")
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class DockerResult(NamedTuple):
    """Exit code (``-1``: could not run or timed out) and captured stdout."""

    returncode: int
    stdout: str


class DockerRunner(Protocol):
    """Runs one docker command and captures its stdout."""

    def __call__(
        self, argv: Sequence[str], *, env: Mapping[str, str], timeout: float
    ) -> DockerResult: ...


def docker_env(
    extra: Mapping[str, str] | None = None,
    environ: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """:data:`PASSED_ENV` from ``environ`` (default: this process's), plus ``extra``."""
    source = os.environ if environ is None else environ
    env = {k: source[k] for k in PASSED_ENV if k in source}
    env.update(extra or {})
    return env


def subprocess_docker(
    argv: Sequence[str], *, env: Mapping[str, str], timeout: float
) -> DockerResult:
    """Run ``argv`` (``docker ...``) without a shell; stdout capped at :data:`STDOUT_CAP`."""
    with tempfile.TemporaryFile() as out:
        try:
            done = subprocess.run(  # nosec B603 - argv list, shell=False
                list(argv),
                env=dict(env),
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=subprocess.DEVNULL,
                timeout=timeout,
                check=False,
                shell=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            logger.error("core_update_docker_failed error=%s", type(exc).__name__)
            return DockerResult(-1, "")
        out.seek(0)
        raw = out.read(STDOUT_CAP + 1)
    if len(raw) > STDOUT_CAP:
        return DockerResult(-1, "")
    return DockerResult(done.returncode, raw.decode("utf-8", "replace"))


def digest_ref(image: str, digest: str) -> str:
    """``<image>@<digest>``; ``ValueError`` for a digest that is not ``sha256:<hex>``."""
    if not _DIGEST.fullmatch(digest):
        raise ValueError("not a sha256 image digest")
    return f"{image}@{digest}"


@dataclass(frozen=True)
class ComposeStack:
    """The stack the compose driver switches, from ``UPDATE_APPLY_COMPOSE_*``."""

    project: str
    project_dir: Path
    files: tuple[str, ...]
    override: Path
    image: str
    services: tuple[str, ...]
    updater_service: str | None
    migrate_service: str

    @classmethod
    def from_config(cls, config: UpdateApplyConfig) -> ComposeStack | None:
        """The configured stack, or None while a setting is missing."""
        if (
            not config.compose_configured
            or config.compose_project_dir is None
            or config.compose_override is None
        ):
            return None
        return cls(
            project=config.compose_project,
            project_dir=config.compose_project_dir,
            files=tuple(
                str(config.compose_project_dir / f) for f in config.compose_files
            ),
            override=config.compose_override,
            image=config.compose_image,
            services=tuple(config.compose_services),
            updater_service=config.compose_updater_service or None,
            migrate_service=config.compose_migrate_service,
        )

    @property
    def next_override(self) -> Path:
        """Where the override of a run is staged before it goes live."""
        return self.override.with_name(f"{self.override.name}.next")

    @property
    def image_services(self) -> tuple[str, ...]:
        """Every service that runs the release image (the updater's own included)."""
        extra = (self.updater_service,) if self.updater_service else ()
        return tuple(dict.fromkeys((*self.services, *extra)))

    def compose(self, override: Path | None = None) -> list[str]:
        """``docker compose`` with the project, its files and ``override`` (default: live)."""
        argv = ["docker", "compose", "-p", self.project]
        argv += ["--project-directory", str(self.project_dir)]
        for path in (*self.files, str(override or self.override)):
            argv += ["-f", path]
        return argv

    def rollback_ref(self, service: str, anchor: str) -> str:
        """The local tag that keeps ``service``'s image from before run ``anchor``."""
        return f"{ROLLBACK_REPOSITORY}/{self.project}/{service}:{anchor}"

    def rollback_images(self, anchor: str) -> dict[str, str]:
        """Each image service mapped to its rollback tag of ``anchor``."""
        return {s: self.rollback_ref(s, anchor) for s in self.image_services}


def override_text(images: Mapping[str, str], *, note: str) -> str:
    """The override YAML pinning each service to its reference.

    Raises:
        ValueError: A reference outside the safe grammar (never written).
    """
    if any(not _REF.fullmatch(ref) for ref in images.values()):
        raise ValueError("refusing to write an image reference outside the grammar")
    safe_note = re.sub(r"[^A-Za-z0-9 ._:@-]", "", note)
    lines = [f"# {safe_note}", "# Written by the BaselithCore updater: do not edit."]
    if not images:
        return "\n".join([*lines, "services: {}", ""])
    lines.append("services:")
    for service, ref in sorted(images.items()):
        lines += [
            f"  {service}:",
            f"    image: {ref}",
            "    build: !reset null",
            "    pull_policy: never",
        ]
    return "\n".join([*lines, ""])


def write_override(path: Path, images: Mapping[str, str], *, note: str) -> None:
    """Write the override atomically (``OSError`` / ``ValueError`` when it cannot)."""
    _atomic_write(path, override_text(images, note=note))


def promote(stack: ComposeStack) -> None:
    """Make the staged override live (one rename), then drop the staged copy.

    Raises:
        OSError: Nothing is staged, or the rename failed.
    """
    text = _read(stack.next_override)
    if text is None:
        raise FileNotFoundError("no staged override")
    _atomic_write(stack.override, text)
    stack.next_override.unlink(missing_ok=True)


def discard_staged(stack: ComposeStack) -> None:
    """Remove a staged override (a run that stopped before activating)."""
    stack.next_override.unlink(missing_ok=True)


def pull(
    runner: CommandRunner, docker: DockerRunner, ref: str, *, timeout: float
) -> StepFailure | None:
    """Pull ``ref`` (a digest reference) and check it is present (``pull_failed``)."""
    rc = runner(["docker", "pull", "--quiet", ref], env=docker_env(), timeout=timeout)
    if rc != 0:
        return StepFailure("pull_failed", f"docker pull exited {rc}")
    if not image_present(docker, ref):
        return StepFailure("pull_failed", "the pulled image is not present")
    return None


def image_present(docker: DockerRunner, ref: str) -> bool:
    """``ref`` resolves to a local image."""
    found = docker(
        ["docker", "image", "inspect", "--format", "{{.Id}}", ref],
        env=docker_env(),
        timeout=_READ_TIMEOUT,
    )
    return found.returncode == 0 and bool(_IMAGE_ID.fullmatch(found.stdout.strip()))


def running_images(docker: DockerRunner, stack: ComposeStack) -> dict[str, str] | None:
    """The image id each image service's container runs; None when one is unknown.

    A service without a running container, or two containers on different
    images, leaves no single image to return to, so the anchor is unknown.
    """
    env = docker_env()
    found: dict[str, str] = {}
    for service in stack.image_services:
        listed = docker(
            [*stack.compose(), "ps", "-q", service], env=env, timeout=_READ_TIMEOUT
        )
        ids = [c for c in listed.stdout.split() if _CONTAINER_ID.fullmatch(c)]
        if listed.returncode != 0 or not ids:
            return None
        images = set()
        for cid in ids:
            seen = docker(
                ["docker", "inspect", "--format", "{{.Image}}", cid],
                env=env,
                timeout=_READ_TIMEOUT,
            )
            image = seen.stdout.strip()
            if seen.returncode != 0 or not _IMAGE_ID.fullmatch(image):
                return None
            images.add(image)
        if len(images) != 1:
            return None
        found[service] = images.pop()
    return found


def tag_anchor(
    runner: CommandRunner, stack: ComposeStack, images: Mapping[str, str], anchor: str
) -> StepFailure | None:
    """Tag each running image as the rollback anchor of run ``anchor``."""
    for service, image in images.items():
        rc = runner(
            ["docker", "tag", image, stack.rollback_ref(service, anchor)],
            env=docker_env(),
            timeout=_TAG_TIMEOUT,
        )
        if rc != 0:
            return StepFailure(
                "compose_state_unknown", f"the running image could not be tagged ({rc})"
            )
    return None


def migrate(
    runner: CommandRunner,
    stack: ComposeStack,
    owner: Mapping[str, str],
    *,
    schema_init: bool,
    run_id: str,
) -> StepFailure | None:
    """``baselith db migrate`` then ``plugin schema-init`` in one-off containers.

    They run on the **staged** override, so on the release image, while the
    live services keep serving the old one. ``owner`` (the schema owner's
    credentials) travels in the environment only, named by ``-e NAME``; a
    name the docker client itself reads (:data:`PASSED_ENV`) is never taken
    from it. Each container is named after the run, so one the CLI lost on a
    timeout is removed instead of migrating on after the run has failed.
    """
    names = [k for k in owner if _ENV_NAME.fullmatch(k) and k not in PASSED_ENV]
    passed = [arg for name in names for arg in ("-e", name)]
    base = [*stack.compose(stack.next_override), "run", "--rm", "--no-deps", "-T"]
    env = docker_env({k: owner[k] for k in names})
    steps: list[tuple[list[str], float, str]] = [
        (["baselith", "db", "migrate"], _MIGRATE_TIMEOUT, "db migrate")
    ]
    if schema_init:
        steps.append(
            (["baselith", "plugin", "schema-init"], _SCHEMA_INIT_TIMEOUT, "schema-init")
        )
    for command, timeout, label in steps:
        name = f"{stack.project}-update-{label.replace(' ', '-')}-{run_id}"
        rc = runner(
            [*base, "--name", name, *passed, stack.migrate_service, *command],
            env=env,
            timeout=timeout,
        )
        if rc < 0:  # the CLI is gone, the container may not be
            runner(["docker", "rm", "-f", name], env=docker_env(), timeout=_TAG_TIMEOUT)
        if rc != 0:
            return StepFailure(
                "migration_failed", f"{label} exited {rc}; {SCHEMA_MAY_HAVE_ADVANCED}"
            )
    return None


def live_anchor(stack: ComposeStack) -> str | None:
    """The run whose anchor the live override pins on every image service, or None.

    None as well when the override is missing, unreadable, or pins a release
    image: the stack then runs no roll back.
    """
    text = _read(stack.override)
    if text is None:
        return None
    pinned = dict(
        re.findall(r"^  ([a-z0-9][a-z0-9_.-]*):\n    image: (\S+)$", text, re.MULTILINE)
    )
    anchors = set()
    for service in stack.image_services:
        prefix = f"{ROLLBACK_REPOSITORY}/{stack.project}/{service}:"
        ref = pinned.get(service, "")
        if not ref.startswith(prefix):
            return None
        anchors.add(ref.removeprefix(prefix))
    anchor = anchors.pop() if len(anchors) == 1 else None
    return anchor if anchor and _RUN_ID.fullmatch(anchor) else None


def prune_anchors(
    runner: CommandRunner, docker: DockerRunner, stack: ComposeStack, keep: set[str]
) -> int:
    """Untag every rollback anchor whose run id is not in ``keep``; how many went.

    Best effort: a tag that cannot be listed or removed stays, and an image
    still used by a container is never removed (no ``--force``).
    """
    removed = 0
    env = docker_env()
    for service in stack.image_services:
        repo = f"{ROLLBACK_REPOSITORY}/{stack.project}/{service}"
        listed = docker(
            ["docker", "image", "ls", "--format", "{{.Tag}}", repo],
            env=env,
            timeout=_READ_TIMEOUT,
        )
        if listed.returncode != 0:
            continue
        for tag in listed.stdout.split():
            if tag in keep or not _RUN_ID.fullmatch(tag):
                continue
            if (
                runner(
                    ["docker", "image", "rm", f"{repo}:{tag}"],
                    env=env,
                    timeout=_TAG_TIMEOUT,
                )
                == 0
            ):
                removed += 1
    return removed


def up(runner: CommandRunner, stack: ComposeStack, *, timeout: float) -> int:
    """Recreate the stack's services on the live override (the updater's excluded).

    ``--force-recreate``: the health verdict counts only workers that booted
    after the restart, so a service whose override did not change (a resumed
    activation, a redone roll back) must restart all the same.
    """
    return runner(
        [
            *stack.compose(),
            "up",
            "-d",
            "--no-deps",
            "--force-recreate",
            *stack.services,
        ],
        env=docker_env(),
        timeout=timeout,
    )


__all__ = [
    "PASSED_ENV",
    "ROLLBACK_REPOSITORY",
    "ComposeStack",
    "DockerResult",
    "DockerRunner",
    "digest_ref",
    "discard_staged",
    "docker_env",
    "image_present",
    "live_anchor",
    "migrate",
    "override_text",
    "promote",
    "prune_anchors",
    "pull",
    "running_images",
    "subprocess_docker",
    "tag_anchor",
    "up",
    "write_override",
]
