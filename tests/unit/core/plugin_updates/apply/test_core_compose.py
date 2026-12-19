"""CoreComposeDriver: a signed release installed by image digest, and every way back."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from baselith.core.plugin_updates.apply.models import CORE_CLAIM, RunKind, RunState

from ._compose_env import (
    DIGEST,
    IMAGE,
    NEW_ID,
    OLD_ID,
    build_compose_env,
    create_run,
    read_override,
    states,
)
from ._core_env import signed_manifest

PINNED = f"{IMAGE}@{DIGEST}"


@pytest.fixture(autouse=True)
def _not_kubernetes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("KUBERNETES_SERVICE_HOST", raising=False)


async def test_happy_path_switches_every_service_by_digest(tmp_path: Path) -> None:
    env = build_compose_env(tmp_path)
    done = await env.driver.execute(env.run)
    assert done.state is RunState.FINALIZING, done.message
    assert env.log == [
        "backup",
        "pull",
        "tag",
        "tag",
        "tag",
        "db migrate",
        "schema-init",
        "up",
    ]
    assert states(env, done.id) == [
        "approved",
        "preparing",
        "migrating",
        "activating",
        "health_checking",
        "finalizing",
    ]
    assert done.previous_target == done.id and done.target == PINNED
    assert done.must_stay_active == ["auth"]
    live = read_override(env.stack.override)
    assert live == {"api": PINNED, "worker": PINNED, "updater": PINNED}
    assert not env.stack.next_override.exists()
    # the updater's own container is left to UPDATE_APPLY_UPDATER_RESTART_COMMAND
    assert env.engine.running == {"api": NEW_ID, "worker": NEW_ID, "updater": OLD_ID}
    for service in ("api", "worker", "updater"):
        assert env.engine.refs[env.stack.rollback_ref(service, done.id)] == OLD_ID
    assert env.store.active(CORE_CLAIM) is not None  # finalizing keeps the claim


async def test_migrations_run_on_the_staged_release_image(tmp_path: Path) -> None:
    env = build_compose_env(tmp_path)
    await env.driver.execute(env.run)
    assert (
        env.engine.run_overrides
        == [{"api": PINNED, "worker": PINNED, "updater": PINNED}] * 2
    )
    migrate = next(a for a, _ in env.engine.calls if a[-2:] == ["db", "migrate"])
    assert migrate[-4:] == ["api", "baselith", "db", "migrate"]
    assert migrate[migrate.index("--name") + 2 :][:4] == [
        "-e",
        "POSTGRES_USER",
        "-e",
        "POSTGRES_PASSWORD",
    ]


async def test_docker_gets_only_the_passed_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-leak")
    monkeypatch.setenv("DOCKER_HOST", "unix:///var/run/docker.sock")
    env = build_compose_env(tmp_path)
    await env.driver.execute(env.run)
    docker_calls = [(a, e) for a, e in env.engine.calls if a[0] == "docker"]
    assert docker_calls
    for argv, passed in docker_calls:
        assert "OPENAI_API_KEY" not in passed
        assert passed.get("DOCKER_HOST") == "unix:///var/run/docker.sock"
        if "run" in argv:
            assert passed["POSTGRES_PASSWORD"] == "pw-owner-secret"
        else:
            assert "POSTGRES_PASSWORD" not in passed


async def test_secrets_are_not_logged_or_journaled(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    env = build_compose_env(tmp_path)
    env.engine.migrate_rc = 2
    done = await env.driver.execute(env.run)
    assert done.failure == "migration_failed"
    served = done.model_dump_json() + "".join(
        t.model_dump_json() for t in env.store.journal(done.id)
    )
    assert all("pw-owner-secret" not in " ".join(argv) for argv, _ in env.engine.calls)
    assert "pw-owner-secret" not in caplog.text and "pw-owner-secret" not in served


async def test_release_without_an_image_digest_is_refused(tmp_path: Path) -> None:
    env = build_compose_env(tmp_path)
    env.fetcher.raw = signed_manifest(env.priv)
    done = await env.driver.execute(env.run)
    assert (done.state, done.failure) == (RunState.FAILED, "digest_unavailable")
    assert env.log == []


async def test_unsigned_manifest_changes_nothing(tmp_path: Path) -> None:
    env = build_compose_env(tmp_path)
    env.fetcher.raw = signed_manifest(env.priv, image_digest=DIGEST).replace(
        b'"manifest_signature', b'"x'
    )
    done = await env.driver.execute(env.run)
    assert (done.state, done.failure) == (RunState.FAILED, "signature_invalid")
    assert env.log == []


async def test_a_release_that_is_not_newer_is_never_installed(tmp_path: Path) -> None:
    env = build_compose_env(tmp_path, framework="1.15.0")
    done = await env.driver.execute(env.run)
    assert (done.state, done.failure) == (RunState.FAILED, "not_newer")
    assert env.log == []


async def test_incomplete_compose_settings_refuse(tmp_path: Path) -> None:
    env = build_compose_env(tmp_path)
    env.driver._config = env.driver._config.model_copy(update={"compose_image": ""})
    done = await env.driver.execute(env.run)
    assert (done.state, done.failure) == (RunState.FAILED, "apply_disabled")
    assert env.log == [] and env.fetcher.calls == []


async def test_no_boot_report_refuses(tmp_path: Path) -> None:
    env = build_compose_env(tmp_path)
    (env.store.boot_dir / "pre.json").unlink()
    done = await env.driver.execute(env.run)
    assert (done.state, done.failure) == (RunState.FAILED, "apply_disabled")


async def test_backup_failure_changes_nothing(tmp_path: Path) -> None:
    env = build_compose_env(tmp_path)
    env.engine.backup_rc = 3
    done = await env.driver.execute(env.run)
    assert (done.state, done.failure) == (RunState.FAILED, "backup_failed")
    assert env.engine.writes == []


async def test_pull_failure_touches_no_service(tmp_path: Path) -> None:
    env = build_compose_env(tmp_path)
    env.engine.pull_rc = 1
    done = await env.driver.execute(env.run)
    assert (done.state, done.failure) == (RunState.FAILED, "pull_failed")
    assert env.log == ["backup", "pull"]
    assert not env.stack.override.exists()


async def test_unreadable_running_images_stop_before_anything_changes(
    tmp_path: Path,
) -> None:
    env = build_compose_env(tmp_path)
    del env.engine.running["worker"]  # no container: no image to return to
    done = await env.driver.execute(env.run)
    assert (done.state, done.failure) == (RunState.FAILED, "compose_state_unknown")
    assert "tag" not in env.log and "up" not in env.log


async def test_untaggable_anchor_stops_before_migrating(tmp_path: Path) -> None:
    env = build_compose_env(tmp_path)
    env.engine.tag_rc = 1
    done = await env.driver.execute(env.run)
    assert (done.state, done.failure) == (RunState.FAILED, "compose_state_unknown")
    assert "migrating" not in states(env, done.id)


async def test_migration_failure_drops_the_staged_override(tmp_path: Path) -> None:
    env = build_compose_env(tmp_path)
    env.stack.override.write_text("# operator's previous pin\nservices: {}\n")
    env.engine.schema_rc = 4
    done = await env.driver.execute(env.run)
    assert (done.state, done.failure) == (RunState.FAILED, "migration_failed")
    assert "up" not in env.log
    assert not env.stack.next_override.exists()
    assert env.stack.override.read_text().startswith("# operator's previous pin")
    assert env.engine.running["api"] == OLD_ID


async def test_health_failure_rolls_back_to_the_anchor(tmp_path: Path) -> None:
    env = build_compose_env(tmp_path)
    env.engine.boot_ok = [False, True]
    done = await env.driver.execute(env.run)
    assert (done.state, done.failure) == (RunState.ROLLED_BACK, "health_failed")
    assert env.log.count("up") == 2
    assert env.engine.running["api"] == OLD_ID
    assert read_override(env.stack.override) == env.stack.rollback_images(done.id)
    assert "schema changes from 1.15.0 remain" in done.message
    assert env.store.active(CORE_CLAIM) is None


async def test_failed_up_rolls_back(tmp_path: Path) -> None:
    env = build_compose_env(tmp_path)
    env.engine.up_rcs = [1, 0]
    done = await env.driver.execute(env.run)
    assert (done.state, done.failure) == (RunState.ROLLED_BACK, "restart_failed")
    assert env.engine.running["api"] == OLD_ID


async def test_rollback_failure_keeps_the_claim(tmp_path: Path) -> None:
    env = build_compose_env(tmp_path)
    env.engine.boot_ok = [False, False]
    done = await env.driver.execute(env.run)
    assert (done.state, done.failure) == (RunState.ROLLBACK_FAILED, "health_failed")
    assert "rollback:" in done.message
    assert env.store.active(CORE_CLAIM) is not None


def _migrating(env, *, target: str = PINNED):  # type: ignore[no-untyped-def]
    for service in env.stack.image_services:
        env.engine.refs[env.stack.rollback_ref(service, env.run.id)] = OLD_ID
    env.engine.refs[PINNED] = NEW_ID
    return env.store.transition(
        env.run.id,
        RunState.MIGRATING,
        previous_target=env.run.id,
        target=target,
        must_stay_active=["auth"],
    )


async def test_resume_activation_writes_the_target_and_judges(tmp_path: Path) -> None:
    env = build_compose_env(tmp_path)
    run = env.store.transition(_migrating(env).id, RunState.ACTIVATING)
    done = await env.driver.resume_activation(run)
    assert done.state is RunState.FINALIZING, done.message
    assert env.engine.running["api"] == NEW_ID and env.log == ["up"]


async def test_resume_activation_without_a_target_rolls_back(tmp_path: Path) -> None:
    env = build_compose_env(tmp_path)
    run = env.store.transition(
        _migrating(env, target="something-else").id, RunState.ACTIVATING
    )
    done = await env.driver.resume_activation(run)
    assert done.state is RunState.ROLLED_BACK
    assert env.engine.running["api"] == OLD_ID


async def test_redo_rollback_puts_the_anchor_back(tmp_path: Path) -> None:
    env = build_compose_env(tmp_path)
    run = _migrating(env)
    env.engine.running.update(api=NEW_ID, worker=NEW_ID)
    run = env.store.transition(
        run.id, RunState.ROLLING_BACK, failure="health_failed", message="boom"
    )
    done = await env.driver.redo_rollback(run)
    assert done.state is RunState.ROLLED_BACK and done.failure == "health_failed"
    assert env.engine.running["api"] == OLD_ID


async def test_undo_swap_only_drops_the_staged_override(tmp_path: Path) -> None:
    env = build_compose_env(tmp_path)
    run = _migrating(env)
    env.stack.override.write_text("live\n")
    env.stack.next_override.write_text("staged\n")
    env.driver.undo_swap(run)
    assert not env.stack.next_override.exists()
    assert env.stack.override.read_text() == "live\n"
    env.driver.undo_swap(run)  # idempotent


async def test_rollback_run_returns_to_a_previous_anchor(tmp_path: Path) -> None:
    env = build_compose_env(tmp_path, framework="1.15.0")
    first = await build_and_finish(env)
    back = create_run(env.store, kind=RunKind.ROLLBACK, pin=first)
    done = await env.driver.execute(back)
    assert done.state is RunState.FINALIZING, done.message
    assert done.target == first and done.previous_target == done.id
    assert env.fetcher.calls == [] and "db migrate" not in env.log
    assert "pull" not in env.log
    assert env.engine.running["api"] == OLD_ID
    assert read_override(env.stack.override) == env.stack.rollback_images(first)


async def build_and_finish(env) -> str:  # type: ignore[no-untyped-def]
    """A finished update whose anchor holds the old images; the stack serves NEW."""
    run = _migrating(env)
    env.store.transition(run.id, RunState.FAILED, failure="x")
    env.engine.running.update(api=NEW_ID, worker=NEW_ID, updater=NEW_ID)
    return run.id


async def test_rollback_to_a_pruned_anchor_is_unavailable(tmp_path: Path) -> None:
    env = build_compose_env(tmp_path)
    env.store.transition(env.run.id, RunState.FAILED, failure="x")
    back = create_run(env.store, kind=RunKind.ROLLBACK, pin=env.run.id)
    done = await env.driver.execute(back)
    assert (done.state, done.failure) == (RunState.FAILED, "rollback_unavailable")
    assert env.log == []


async def test_rollback_run_pinning_no_run_id_is_refused(tmp_path: Path) -> None:
    env = build_compose_env(tmp_path)
    env.store.transition(env.run.id, RunState.FAILED, failure="x")
    back = create_run(env.store, kind=RunKind.ROLLBACK, pin="1" * 40)
    done = await env.driver.execute(back)
    assert (done.state, done.failure) == (RunState.FAILED, "verification_failed")


async def test_success_prunes_anchors_beyond_keep_versions(tmp_path: Path) -> None:
    env = build_compose_env(tmp_path, keep_versions=2)
    stale = "pinstall-20200101T000000Z-deadbeef"
    for service in env.stack.image_services:
        env.engine.refs[env.stack.rollback_ref(service, stale)] = OLD_ID
    done = await env.driver.execute(env.run)
    assert done.state is RunState.FINALIZING
    assert env.log.count("untag") == 3
    assert all(stale not in ref for ref in env.engine.refs)
    assert env.stack.rollback_ref("api", done.id) in env.engine.refs


async def test_resume_on_an_unchanged_override_still_restarts(tmp_path: Path) -> None:
    env = build_compose_env(tmp_path)
    run = _migrating(env)
    env.engine.running.update(api=NEW_ID, worker=NEW_ID)  # up ran before the crash
    run = env.store.transition(run.id, RunState.ACTIVATING)
    done = await env.driver.resume_activation(run)
    assert done.state is RunState.FINALIZING, done.message
    up = next(a for a, _ in env.engine.calls if "up" in a)
    assert "--force-recreate" in up


async def test_redo_rollback_on_an_unchanged_override_ends_rolled_back(
    tmp_path: Path,
) -> None:
    env = build_compose_env(tmp_path)
    run = _migrating(env)  # the services already run the anchor's images
    run = env.store.transition(
        run.id, RunState.ROLLING_BACK, failure="health_failed", message="boom"
    )
    done = await env.driver.redo_rollback(run)
    assert done.state is RunState.ROLLED_BACK, done.message


async def test_a_timed_out_migration_container_is_removed(tmp_path: Path) -> None:
    env = build_compose_env(tmp_path)
    env.engine.migrate_rc = -1
    done = await env.driver.execute(env.run)
    assert done.failure == "migration_failed"
    migrate = next(a for a, _ in env.engine.calls if a[-2:] == ["db", "migrate"])
    name = migrate[migrate.index("--name") + 1]
    assert name == f"app-update-db-migrate-{done.id}"
    assert ["docker", "rm", "-f", name] in [a for a, _ in env.engine.calls]


async def test_owner_file_cannot_redirect_the_docker_client(tmp_path: Path) -> None:
    env = build_compose_env(tmp_path)
    owner = tmp_path / "owner.env"
    owner.write_text("POSTGRES_PASSWORD=pw\nDOCKER_HOST=tcp://evil:2375\n")
    await env.driver.execute(env.run)
    for argv, passed in env.engine.calls:
        if "run" in argv:
            assert passed.get("DOCKER_HOST") != "tcp://evil:2375"
            assert "DOCKER_HOST" not in argv


async def test_after_a_roll_back_the_installed_pin_is_the_anchor(
    tmp_path: Path,
) -> None:
    from baselith.core.plugin_updates._core_state import installed_core_pin

    env = build_compose_env(tmp_path)
    update = await env.driver.execute(env.run)
    assert installed_core_pin(env.driver._config) is None  # a release image serves
    env.store.transition(update.id, RunState.SUCCEEDED)
    last = env.store.last_succeeded_update(CORE_CLAIM)
    assert last is not None and last.previous_target == update.id
    back = create_run(env.store, kind=RunKind.ROLLBACK, pin=last.previous_target)
    done = await env.driver.execute(back)
    assert done.state is RunState.FINALIZING, done.message
    # the console and the CLI compare this with last.previous_target
    assert installed_core_pin(env.driver._config) == update.id
