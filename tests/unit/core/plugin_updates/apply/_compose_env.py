"""A fake Docker engine and compose CLI around a CoreComposeDriver."""

from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from baselith.core.config.plugin_update_apply import UpdateApplyConfig
from baselith.core.plugin_updates.apply.boot_report import BootReport, PluginBootState
from baselith.core.plugin_updates.apply.drivers._compose import (
    ComposeStack,
    DockerResult,
)
from baselith.core.plugin_updates.apply.drivers.core_compose import CoreComposeDriver
from baselith.core.plugin_updates.apply.models import (
    CORE_CLAIM,
    CORE_SUBJECT,
    ApplyRun,
    RunKind,
)
from baselith.core.plugin_updates.apply.store import RunStore
from baselith.core.plugins.signing import generate_keypair_hex

from ._core_env import NAME, NEW, FakeDistFetcher, signed_manifest
from ._executor_env import Clock

IMAGE = "ghcr.io/acme/app"
DIGEST = "sha256:" + "d" * 64
OLD_ID = "sha256:" + "a" * 64
NEW_ID = "sha256:" + "b" * 64
#: image id -> the distribution version a container of it serves.
SERVES = {OLD_ID: "1.14.0", NEW_ID: "1.15.0"}
_IMAGE_LINE = re.compile(r"^\s+image: (\S+)$")
_SERVICE_LINE = re.compile(r"^  ([a-z0-9_.-]+):$")


def container_id(service: str) -> str:
    return hashlib.sha256(service.encode()).hexdigest()[:16]


def read_override(path: Path) -> dict[str, str]:
    """Service -> image reference, as the fake compose CLI reads the override."""
    if not path.exists():
        return {}
    images: dict[str, str] = {}
    service = None
    for line in path.read_text().splitlines():
        if m := _SERVICE_LINE.match(line):
            service = m.group(1)
        elif (m := _IMAGE_LINE.match(line)) and service:
            images[service] = m.group(1)
    return images


@dataclass
class FakeEngine:
    """Images, tags and one container per service; ``up`` boots the API."""

    store: RunStore
    stack: ComposeStack
    log: list[str]
    #: reference -> image id
    refs: dict[str, str] = field(default_factory=dict)
    #: service -> image id its container runs
    running: dict[str, str] = field(default_factory=dict)
    pull_rc: int = 0
    backup_rc: int = 0
    migrate_rc: int = 0
    schema_rc: int = 0
    tag_rc: int = 0
    up_rcs: list[int] = field(default_factory=list)
    #: Per ``up``: does the API come up healthy on its image's version?
    boot_ok: list[bool] = field(default_factory=list)
    plugins: tuple[str, ...] = ("auth",)
    calls: list[tuple[list[str], dict[str, str]]] = field(default_factory=list)
    #: The override each ``compose run`` used (the staged one).
    run_overrides: list[dict[str, str]] = field(default_factory=list)

    def _override_arg(self, args: list[str]) -> Path:
        files = [args[i + 1] for i, a in enumerate(args) if a == "-f"]
        return Path(files[-1])

    def _resolve(self, ref: str) -> str | None:
        return self.refs.get(ref) or (ref if ref in self.refs.values() else None)

    # -- the plain runner (exit code only) ----------------------------------

    def __call__(
        self,
        argv: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        timeout: float,
    ) -> int:
        args = list(argv)
        self.calls.append((args, dict(env or {})))
        if args[:1] == ["/usr/local/bin/backup"]:
            self.log.append("backup")
            return self.backup_rc
        if args[:2] == ["docker", "pull"]:
            self.log.append("pull")
            if self.pull_rc == 0:
                self.refs[args[-1]] = NEW_ID
            return self.pull_rc
        if args[:2] == ["docker", "tag"]:
            self.log.append("tag")
            if self.tag_rc == 0:
                self.refs[args[3]] = args[2]
            return self.tag_rc
        if args[:3] == ["docker", "image", "rm"]:
            self.log.append("untag")
            self.refs.pop(args[3], None)
            return 0
        if args[:2] == ["docker", "compose"] and "run" in args:
            label = "schema-init" if args[-1] == "schema-init" else "db migrate"
            self.log.append(label)
            self.run_overrides.append(read_override(self._override_arg(args)))
            return self.schema_rc if label == "schema-init" else self.migrate_rc
        if args[:2] == ["docker", "compose"] and "up" in args:
            return self._up(args)
        if args[:3] == ["docker", "rm", "-f"]:
            self.log.append("rm")
            return 0
        return 1

    def _up(self, args: list[str]) -> int:
        self.log.append("up")
        rc = self.up_rcs.pop(0) if self.up_rcs else 0
        if rc:
            return rc
        live = read_override(self._override_arg(args))
        services = [a for a in args[args.index("--no-deps") + 1 :] if a[:2] != "--"]
        changed = False
        for service in services:
            ref = live.get(service)
            image = self._resolve(ref) if ref else self.running.get(service)
            if image is None:
                return 1
            changed |= self.running.get(service) != image
            self.running[service] = image
        if not changed and "--force-recreate" not in args:
            return 0  # compose leaves an up-to-date container alone: no boot
        ok = self.boot_ok.pop(0) if self.boot_ok else True
        version = SERVES[self.running["api"]] if ok else "0.0.0"
        report = BootReport(
            pid=os.getpid(),
            booted_at=datetime.now(UTC),
            core_version="1.3.1",
            framework_version=version,
            plugins={
                n: PluginBootState(
                    version="1", directory="d", active=True, healthy=True
                )
                for n in self.plugins
            },
        )
        self.store.boot_dir.mkdir(parents=True, exist_ok=True)
        (self.store.boot_dir / f"{len(self.calls)}.json").write_text(
            report.model_dump_json()
        )
        return 0

    # -- the capturing reader ------------------------------------------------

    def read(
        self, argv: Sequence[str], *, env: Mapping[str, str], timeout: float
    ) -> DockerResult:
        args = list(argv)
        self.calls.append((args, dict(env)))
        if args[:3] == ["docker", "image", "inspect"]:
            image = self._resolve(args[-1])
            return DockerResult(0, f"{image}\n") if image else DockerResult(1, "")
        if args[:2] == ["docker", "compose"] and "ps" in args:
            service = args[-1]
            if service not in self.running:
                return DockerResult(0, "")
            return DockerResult(0, f"{container_id(service)}\n")
        if args[:2] == ["docker", "inspect"]:
            cid = args[-1]
            for service, image in self.running.items():
                if cid == container_id(service):
                    return DockerResult(0, f"{image}\n")
            return DockerResult(1, "")
        if args[:3] == ["docker", "image", "ls"]:
            repo = args[-1]
            tags = [r.split(":", 1)[1] for r in self.refs if r.startswith(f"{repo}:")]
            return DockerResult(0, "\n".join(tags))
        return DockerResult(1, "")

    @property
    def writes(self) -> list[str]:
        return [e for e in self.log if e in ("pull", "tag", "up")]


@dataclass
class ComposeEnv:
    driver: CoreComposeDriver
    run: ApplyRun
    store: RunStore
    engine: FakeEngine
    stack: ComposeStack
    fetcher: FakeDistFetcher
    log: list[str]
    priv: str
    tmp: Path


def compose_config(tmp_path: Path, **over: Any) -> UpdateApplyConfig:
    project = tmp_path / "stack"
    project.mkdir(exist_ok=True)
    owner = tmp_path / "owner.env"
    owner.write_text("POSTGRES_USER=owner\nPOSTGRES_PASSWORD=pw-owner-secret\n")
    owner.chmod(0o600)
    settings: dict[str, Any] = {
        "enabled": True,
        "core_enabled": True,
        "core_driver": "compose",
        "backup_command": ["/usr/local/bin/backup"],
        "updater_restart_command": ["docker", "run", "-d", "helper"],
        "schema_env_file": owner,
        "state_dir": tmp_path / "state",
        "compose_project": "app",
        "compose_project_dir": project,
        "compose_files": [str(project / "compose.yaml")],
        "compose_override": project / "compose.update.yaml",
        "compose_image": IMAGE,
        "compose_services": ["api", "worker"],
        "compose_updater_service": "updater",
    }
    settings.update(over)
    return UpdateApplyConfig(**settings).model_copy(
        update={"stable_seconds": 5, "health_timeout_seconds": 30}
    )


def create_run(
    store: RunStore, *, kind: RunKind = RunKind.UPDATE, pin: str = NEW
) -> ApplyRun:
    return store.create(
        kind=kind,
        plugin=CORE_CLAIM,
        subject=CORE_SUBJECT,
        from_version="1.14.0" if kind is RunKind.UPDATE else "1.15.0",
        to_version="1.15.0" if kind is RunKind.UPDATE else "1.14.0",
        tarball_sha256=pin,
        requested_by="cli:op",
        approval_required=False,
        approval_ttl_seconds=60,
    )


def build_compose_env(
    tmp_path: Path, *, framework: str = "1.14.0", **config: Any
) -> ComposeEnv:
    priv, pub = generate_keypair_hex()
    cfg = compose_config(tmp_path, **config)
    stack = ComposeStack.from_config(cfg)
    assert stack is not None
    store = RunStore(tmp_path / "state")
    log: list[str] = []
    engine = FakeEngine(
        store=store,
        stack=stack,
        log=log,
        running={"api": OLD_ID, "worker": OLD_ID, "updater": OLD_ID},
    )
    fetcher = FakeDistFetcher(raw=signed_manifest(priv, image_digest=DIGEST))
    report = BootReport(  # the API booted once with the updater on, before any run
        pid=1,
        booted_at=datetime.now(UTC) - timedelta(hours=2),
        core_version="1.3.1",
        framework_version=framework,
        plugins={"auth": PluginBootState(version="1", directory="d", active=True)},
    )
    store.boot_dir.mkdir(parents=True, exist_ok=True)
    (store.boot_dir / "pre.json").write_text(report.model_dump_json())
    clock = Clock()

    async def probe() -> int:
        return 200

    driver = CoreComposeDriver(
        store=store,
        config=cfg,
        stack=stack,
        runner=engine,
        docker=engine.read,
        fetcher=fetcher,
        probe=probe,
        trusted_keys=lambda name: [pub] if name == NAME else [],
        distribution_name=NAME,
        core_version="1.3.1",
        framework_version=framework,
        install_method="docker",
        clock=clock,
        sleep=clock.sleep,
    )
    run = create_run(store)
    return ComposeEnv(driver, run, store, engine, stack, fetcher, log, priv, tmp_path)


def states(env: ComposeEnv, run_id: str) -> list[str]:
    return [t.state.value for t in env.store.journal(run_id)]
