"""The compose seam: settings, guards, the override file, docker reads and wiring."""

from __future__ import annotations

import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from baselith.core.config.plugin_update_apply import UpdateApplyConfig
from baselith.core.plugin_updates.apply._core_wiring import core_driver_name
from baselith.core.plugin_updates.apply.drivers import (
    CORE_COMPOSE_DRIVER,
    CORE_HOST_DRIVER,
    DriverRegistry,
    DriverRouter,
)
from baselith.core.plugin_updates.apply.drivers import _compose as cmp
from baselith.core.plugin_updates.apply.drivers._core_guards import (
    CoreRelease,
    core_blockers,
)
from baselith.core.plugin_updates.apply.models import UpdaterHeartbeat
from baselith.core.plugin_updates.apply.store import RunStore
from baselith.core.plugin_updates.models import ApplyBlocker

from ._compose_env import (
    DIGEST,
    IMAGE,
    NEW_ID,
    OLD_ID,
    compose_config,
    container_id,
)

B = ApplyBlocker
NOW = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)


def _stack(tmp_path: Path, **over: Any) -> cmp.ComposeStack:
    stack = cmp.ComposeStack.from_config(compose_config(tmp_path, **over))
    assert stack is not None
    return stack


# -- settings -----------------------------------------------------------------


def test_compose_settings_parse_csv_and_report_configured(tmp_path: Path) -> None:
    cfg = compose_config(
        tmp_path, compose_files="/srv/a.yaml,/srv/b.yaml", compose_services="api"
    )
    assert cfg.compose_files == ["/srv/a.yaml", "/srv/b.yaml"]
    assert cfg.compose_services == ["api"]
    assert cfg.compose_configured and cfg.can_restart_api
    assert not cfg.restart_configured


def test_host_driver_is_never_compose_configured(tmp_path: Path) -> None:
    cfg = compose_config(tmp_path, core_driver="host")
    assert not cfg.compose_configured and not cfg.can_restart_api


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("compose_override", "relative.yaml"),
        ("compose_project_dir", "stack"),
        ("compose_project", "Upper Case"),
        ("compose_services", "api,../x"),
        ("compose_image", "ghcr.io/acme/app:latest"),
        ("compose_image", f"ghcr.io/acme/app@{DIGEST}"),
        ("core_driver", "kubernetes"),
    ],
)
def test_unsafe_compose_settings_are_refused(
    tmp_path: Path, field: str, value: str
) -> None:
    with pytest.raises(ValidationError):
        compose_config(tmp_path, **{field: value})


def test_relative_compose_files_are_under_the_project_dir(tmp_path: Path) -> None:
    stack = _stack(tmp_path, compose_files="compose.yaml,/etc/extra.yaml")
    assert stack.files == (str(tmp_path / "stack" / "compose.yaml"), "/etc/extra.yaml")


def test_image_with_registry_port_is_accepted(tmp_path: Path) -> None:
    cfg = compose_config(tmp_path, compose_image="registry.local:5000/team/app")
    assert cfg.compose_image == "registry.local:5000/team/app"


def test_incomplete_settings_build_no_stack(tmp_path: Path) -> None:
    assert (
        cmp.ComposeStack.from_config(compose_config(tmp_path, compose_image="")) is None
    )


# -- guards ---------------------------------------------------------------------


def _hb() -> UpdaterHeartbeat:
    return UpdaterHeartbeat(
        pid=1,
        started_at=NOW - timedelta(minutes=1),
        at=NOW,
        core_version="1.3.1",
        enabled=True,
        overlay_root=None,
        overlay_writable=False,
        restart_configured=False,  # a compose updater has no restart command
        framework_version="1.14.0",
        compose_ready=True,
    )


def _blockers(
    cfg: UpdateApplyConfig,
    *,
    digest: str | None = DIGEST,
    method: str = "docker",
    environ: dict[str, str] | None = None,
) -> list[ApplyBlocker]:
    release = CoreRelease(
        version="1.15.0",
        commit_sha="a" * 40,
        lock_sha256="b" * 64,
        migrations="none",
        image_digest=digest,
    )
    return core_blockers(
        release,
        config=cfg,
        installed_version="1.14.0",
        installed_lock_sha256=None,
        tree_dirty=None,
        install_method=method,  # type: ignore[arg-type]
        heartbeat=_hb(),
        active_run=None,
        core_version="1.3.1",
        now=NOW,
        environ=environ or {},
    )


def test_compose_guards_ignore_the_checkout_and_the_lock(tmp_path: Path) -> None:
    assert _blockers(compose_config(tmp_path)) == []


def test_compose_guards_need_a_signed_digest(tmp_path: Path) -> None:
    assert _blockers(compose_config(tmp_path), digest=None) == [B.DIGEST_UNAVAILABLE]


def test_compose_guards_need_complete_settings(tmp_path: Path) -> None:
    cfg = compose_config(tmp_path, compose_project="")
    assert _blockers(cfg) == [B.COMPOSE_UNCONFIGURED]


def test_compose_guards_refuse_a_source_install(tmp_path: Path) -> None:
    assert _blockers(compose_config(tmp_path), method="source") == [
        B.CORE_INSTALL_UNSUPPORTED
    ]


def test_compose_guards_refuse_kubernetes(tmp_path: Path) -> None:
    found = _blockers(
        compose_config(tmp_path), environ={"KUBERNETES_SERVICE_HOST": "10.0.0.1"}
    )
    assert found == [B.NOT_HOST_INSTALL]


def test_compose_guards_still_need_backup_and_self_restart(tmp_path: Path) -> None:
    cfg = compose_config(tmp_path, backup_command=[], updater_restart_command=[])
    assert _blockers(cfg) == [B.BACKUP_UNCONFIGURED, B.UPDATER_RESTART_UNCONFIGURED]


# -- the override file -----------------------------------------------------------


def test_override_pins_each_service_and_resets_build() -> None:
    text = cmp.override_text({"worker": f"{IMAGE}@{DIGEST}"}, note="run x\n$(evil)")
    assert text.splitlines() == [
        "# run xevil",
        "# Written by the BaselithCore updater: do not edit.",
        "services:",
        "  worker:",
        f"    image: {IMAGE}@{DIGEST}",
        "    build: !reset null",
        "    pull_policy: never",
    ]


@pytest.mark.parametrize(
    "ref",
    [
        f"{IMAGE}@sha256:short",
        "ghcr.io/acme/app\n  privileged: true",
        "app:tag with space",
        "",
    ],
)
def test_override_refuses_a_reference_outside_the_grammar(ref: str) -> None:
    with pytest.raises(ValueError):
        cmp.override_text({"api": ref}, note="x")


def test_promote_replaces_the_live_override(tmp_path: Path) -> None:
    stack = _stack(tmp_path)
    with pytest.raises(FileNotFoundError):
        cmp.promote(stack)
    cmp.write_override(stack.next_override, {"api": f"{IMAGE}@{DIGEST}"}, note="n")
    cmp.promote(stack)
    assert f"{IMAGE}@{DIGEST}" in stack.override.read_text()
    assert not stack.next_override.exists()


def test_compose_argv_names_the_override_last(tmp_path: Path) -> None:
    stack = _stack(tmp_path)
    argv = stack.compose(stack.next_override)
    assert argv[:4] == ["docker", "compose", "-p", "app"]
    assert argv[-2:] == ["-f", str(stack.next_override)]
    assert stack.image_services == ("api", "worker", "updater")


def test_up_never_recreates_the_updater(tmp_path: Path) -> None:
    stack = _stack(tmp_path)
    seen: list[list[str]] = []

    def runner(argv: Any, *, env: Any = None, timeout: float) -> int:
        seen.append(list(argv))
        return 0

    assert cmp.up(runner, stack, timeout=5) == 0
    assert seen[0][-6:] == [
        "up",
        "-d",
        "--no-deps",
        "--force-recreate",
        "api",
        "worker",
    ]


# -- docker reads ------------------------------------------------------------------


def _reader(containers: dict[str, list[str]], images: dict[str, str]):  # type: ignore[no-untyped-def]
    def read(argv: Any, *, env: Any, timeout: float) -> cmp.DockerResult:
        args = list(argv)
        if "ps" in args:
            return cmp.DockerResult(0, "\n".join(containers.get(args[-1], [])))
        image = images.get(args[-1])
        return cmp.DockerResult(0, image) if image else cmp.DockerResult(1, "")

    return read


def test_running_images_maps_each_service(tmp_path: Path) -> None:
    stack = _stack(tmp_path)
    containers = {s: [container_id(s)] for s in stack.image_services}
    images = {container_id(s): OLD_ID for s in stack.image_services}
    assert cmp.running_images(_reader(containers, images), stack) == dict.fromkeys(
        stack.image_services, OLD_ID
    )


def test_running_images_refuses_mixed_replicas(tmp_path: Path) -> None:
    stack = _stack(tmp_path)
    containers = {s: [container_id(s)] for s in stack.image_services}
    containers["worker"] = ["a" * 16, "b" * 16]
    images = {container_id(s): OLD_ID for s in stack.image_services}
    images.update({"a" * 16: OLD_ID, "b" * 16: NEW_ID})
    assert cmp.running_images(_reader(containers, images), stack) is None


def test_docker_env_passes_only_the_allowlist() -> None:
    env = cmp.docker_env(
        {"POSTGRES_USER": "o"},
        environ={"PATH": "/bin", "SECRET_KEY": "x", "DOCKER_HOST": "unix:///s"},
    )
    assert env == {"PATH": "/bin", "DOCKER_HOST": "unix:///s", "POSTGRES_USER": "o"}


def test_subprocess_docker_captures_and_caps(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cmp, "STDOUT_CAP", 8)
    ok = cmp.subprocess_docker(
        [sys.executable, "-c", "print('abc')"], env={}, timeout=30
    )
    assert ok == cmp.DockerResult(0, "abc\n")
    big = cmp.subprocess_docker(
        [sys.executable, "-c", "print('x' * 100)"], env={}, timeout=30
    )
    assert big.returncode == -1
    missing = cmp.subprocess_docker(["/nonexistent/docker"], env={}, timeout=30)
    assert missing == cmp.DockerResult(-1, "")


def test_digest_ref_refuses_a_non_digest() -> None:
    assert cmp.digest_ref(IMAGE, DIGEST) == f"{IMAGE}@{DIGEST}"
    with pytest.raises(ValueError):
        cmp.digest_ref(IMAGE, "latest")


# -- wiring -------------------------------------------------------------------------


def test_core_driver_name_follows_the_setting(tmp_path: Path) -> None:
    assert core_driver_name(compose_config(tmp_path)) == CORE_COMPOSE_DRIVER
    assert core_driver_name(compose_config(tmp_path, core_driver="host")) == (
        CORE_HOST_DRIVER
    )


async def test_router_hands_core_runs_to_the_configured_driver(
    tmp_path: Path,
) -> None:
    from ._compose_env import create_run

    store = RunStore(tmp_path / "state")
    registry = DriverRegistry()
    seen: list[str] = []

    class Spy:
        overlay_root = None

        async def execute(self, run: Any) -> Any:
            seen.append(run.id)
            return run

    registry.register(CORE_COMPOSE_DRIVER, Spy)
    router = DriverRouter(store, resolve=registry.get, core_driver=CORE_COMPOSE_DRIVER)
    run = create_run(store)
    await router.execute(run)
    assert seen == [run.id]


def test_migrate_service_must_be_a_switched_service(tmp_path: Path) -> None:
    cfg = compose_config(tmp_path, compose_migrate_service="migrate")
    assert not cfg.compose_configured
    assert _blockers(cfg) == [B.COMPOSE_UNCONFIGURED]


def test_live_updater_restarts_through_compose_not_a_restart_command(
    tmp_path: Path,
) -> None:
    beat = _hb()
    cfg = compose_config(tmp_path)

    def found(hb: UpdaterHeartbeat, config: UpdateApplyConfig) -> list[ApplyBlocker]:
        return core_blockers(
            CoreRelease(
                version="1.15.0",
                commit_sha="a" * 40,
                lock_sha256="b" * 64,
                migrations="none",
                image_digest=DIGEST,
            ),
            config=config,
            installed_version="1.14.0",
            installed_lock_sha256="b" * 64,
            tree_dirty=False,
            install_method="docker" if config.core_driver == "compose" else "source",
            heartbeat=hb,
            active_run=None,
            core_version="1.3.1",
            now=NOW,
            environ={},
        )

    assert found(beat, cfg) == []
    stale = beat.model_copy(update={"compose_ready": False})
    assert found(stale, cfg) == [B.APPLY_DISABLED]
    # the host driver still needs the restart command, whatever compose says
    host = compose_config(tmp_path, core_driver="host", restart_command=["true"])
    assert B.APPLY_DISABLED in found(beat, host)


async def test_compose_updater_beats_no_restart_command(tmp_path: Path) -> None:
    """Plugin installs need a restart command; compose readiness is its own flag."""
    import asyncio

    from baselith.core.plugin_updates.apply.updater import _heartbeat

    cfg = compose_config(tmp_path)
    store = RunStore(cfg.state_dir)
    stop = asyncio.Event()
    task = asyncio.create_task(_heartbeat(cfg, store, None, "1.3.1", stop))
    for _ in range(100):
        if store.read_heartbeat() is not None:
            break
        await asyncio.sleep(0.01)
    stop.set()
    await task
    beat = store.read_heartbeat()
    assert beat is not None
    assert beat.restart_configured is False and beat.compose_ready is True


def test_live_anchor_reads_only_a_whole_rollback_pin(tmp_path: Path) -> None:
    stack = _stack(tmp_path)
    run_id = "pinstall-20261219T120000Z-0123abcd"
    assert cmp.live_anchor(stack) is None  # no override yet
    cmp.write_override(stack.override, stack.rollback_images(run_id), note="n")
    assert cmp.live_anchor(stack) == run_id
    mixed = {**stack.rollback_images(run_id), "worker": f"{IMAGE}@{DIGEST}"}
    cmp.write_override(stack.override, mixed, note="n")
    assert cmp.live_anchor(stack) is None
    cmp.write_override(stack.override, {}, note="n")
    assert cmp.live_anchor(stack) is None


async def test_policy_installs_a_compose_patch_by_digest_alone(
    tmp_path: Path,
) -> None:
    from baselith.core.plugin_updates.apply.policy_runner import PolicyRunner

    release = CoreRelease(
        version="1.14.1",
        commit_sha="a" * 40,
        lock_sha256="b" * 64,
        migrations="none",
        image_digest=DIGEST,
    )
    runner = PolicyRunner.__new__(PolicyRunner)
    runner._config = compose_config(tmp_path)
    assert runner._installs_unattended(None, release)
    assert not runner._installs_unattended(
        None, release.model_copy(update={"image_digest": None})
    )
    runner._config = compose_config(tmp_path, core_driver="host")
    assert not runner._installs_unattended(None, release)
    assert runner._installs_unattended("b" * 64, release)
