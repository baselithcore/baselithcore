"""Install a signed core (distribution) release on a Docker Compose stack.

The ``core-compose`` driver: the deployment is a compose project whose
services run one image, so a release is installed by switching them to the
image digest its signed ``distribution-release.json`` names. Nothing is
built on the host: the image carries the code and its dependencies, which is
why ``uv.lock`` and the checkout are not guarded here. ``execute`` journals
every transition first:

1. ``preparing`` (expect ``approved``): the core switch, the kill switch, a
   complete compose configuration and a boot report must exist
   (``apply_disabled``);
2. an update fetches and verifies the manifest of ``to_version`` and holds it
   to the commit pinned at request time (as the host driver does); the
   release must sign an image digest (``digest_unavailable``) and be newer
   than what serves (``not_newer``); a rollback (``kind=rollback``) pins the
   id of the run whose anchor it returns to, and those images must still be
   present (``rollback_unavailable``);
3. the core guards run again, fresh; the schema owner's credentials are read;
4. the backup command runs (``backup_failed``);
5. the release image is pulled by digest (``pull_failed``) and the images the
   services run now are tagged as this run's rollback anchor
   (``compose_state_unknown`` when they cannot be read or tagged); nothing
   that serves has changed yet;
6. ``migrating`` records the anchor (``previous_target``: this run's id), the
   target and the plugins that must stay active; the override is **staged**
   and the migrations run in one-off containers of the release image
   (``migration_failed``: the staged override is dropped, the services were
   never touched);
7. ``activating``: the staged override goes live and ``docker compose up``
   recreates the services; ``health_checking`` judges them
   (:func:`._core_health.wait_core_healthy`); a failure writes the anchor
   back into the override, recreates again and ends ``rolled_back`` (or
   ``rollback_failed``, which keeps the claim);
8. success ends ``finalizing``: the updater's own container still runs the
   old image, so the updater recreates itself through
   ``UPDATE_APPLY_UPDATER_RESTART_COMMAND`` and reconciliation closes the run.

Messages carry codes, versions and exit codes, never paths, image ids or
credentials. This module never imports the ``plugins`` package.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from baselith.core.config.plugin_update_apply import UpdateApplyConfig

from ...upgrade_models import InstallMethod
from .._activation import NO_BOOT_REPORT
from .._io import CommandRunner, SchemaEnvError, schema_owner_values
from .._store_io import _RUN_ID
from ..boot_report import latest_active_plugins
from ..models import CORE_CLAIM, ApplyRun, RunKind, RunState, UpdaterHeartbeat
from ..store import RunStateConflict, RunStore
from . import _compose as cmp
from ._core_guards import CoreRelease, core_blockers, release_is_newer
from ._core_health import CoreExpectation, wait_core_healthy
from ._core_steps import StepFailure, run_backup, verified_manifest
from ._fetch import DistributionFetcher

logger = logging.getLogger(__name__)

_SHA = re.compile(r"^[0-9a-f]{40}$")
FINALIZING_MESSAGE = "the new version serves; the updater recreates itself to finish"
_NO_RESTORE = "the previous images could not be put back"


def _utcnow() -> datetime:
    return datetime.now(UTC)


class CoreComposeDriver:
    """An :class:`~.base.ApplyDriver` for the ``core`` subject on a compose stack."""

    def __init__(
        self,
        *,
        store: RunStore,
        config: UpdateApplyConfig,
        stack: cmp.ComposeStack,
        runner: CommandRunner,
        docker: cmp.DockerRunner,
        fetcher: DistributionFetcher,
        probe: Callable[[], Awaitable[int]],
        trusted_keys: Callable[[str], list[str]],
        distribution_name: str,
        core_version: str,
        framework_version: str,
        install_method: InstallMethod = "docker",
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        """Wire the driver; ``now`` must be the wall clock workers stamp boot reports with."""
        self._store, self._config, self._stack = store, config, stack
        self._runner, self._docker, self._fetcher = runner, docker, fetcher
        self._probe, self._keys = probe, trusted_keys
        self._name = distribution_name
        self._core, self._framework = core_version, framework_version
        self._method = install_method
        self._clock, self._sleep = clock, sleep
        self._now = now or _utcnow

    # -- small helpers --------------------------------------------------------

    async def _step(self, run: ApplyRun, state: RunState, **fields: Any) -> ApplyRun:
        return await asyncio.to_thread(self._store.transition, run.id, state, **fields)

    async def _fail(self, run: ApplyRun, code: str, detail: str = "") -> ApplyRun:
        logger.warning("AUDIT | CORE_UPDATE | failed run=%s code=%s", run.id, code)
        return await self._step(run, RunState.FAILED, message=detail, failure=code)

    def _disabled(self) -> str | None:
        if not self._config.core_enabled:
            return "core installs are off (UPDATE_APPLY_CORE_ENABLED)"
        if not self._config.enabled:
            return "the kill switch is off"
        if not self._config.compose_configured:
            return "the compose settings are incomplete (UPDATE_APPLY_COMPOSE_*)"
        return None

    def _self_beat(self) -> UpdaterHeartbeat:
        at = self._now()
        return UpdaterHeartbeat(
            pid=os.getpid(),
            started_at=at,
            at=at,
            core_version=self._core,
            enabled=self._config.enabled,
            overlay_root=None,
            overlay_writable=False,
            restart_configured=self._config.restart_configured,
            framework_version=self._framework,
            compose_ready=self._config.compose_configured,
        )

    def _blocked(self, release: CoreRelease | None) -> StepFailure | None:
        blockers = core_blockers(
            release,
            config=self._config,
            installed_version=self._framework,
            installed_lock_sha256=None,  # not read by the compose guards
            tree_dirty=None,
            install_method=self._method,
            heartbeat=self._self_beat(),
            active_run=None,  # this run holds the claim
            core_version=self._core,
            now=self._now(),
        )
        if not blockers:
            return None
        names = ", ".join(b.value for b in blockers)
        return StepFailure(blockers[0].value, f"blocked: {names}")

    def _target_images(self, run: ApplyRun) -> dict[str, str] | None:
        """What the override must name for ``run``; None when the run says nothing usable."""
        if run.kind is RunKind.UPDATE:
            ref = run.target or ""
            if not ref.startswith(f"{self._stack.image}@sha256:"):
                return None
            return dict.fromkeys(self._stack.image_services, ref)
        if run.target is None or not _RUN_ID.fullmatch(run.target):
            return None
        return self._stack.rollback_images(run.target)

    def _write_live(self, images: dict[str, str], note: str) -> bool:
        try:
            with self._store.plugin_lock(CORE_CLAIM):
                cmp.write_override(self._stack.override, images, note=note)
        except (OSError, ValueError) as exc:
            logger.error("core_update_override_failed error=%s", type(exc).__name__)
            return False
        return True

    # -- entry points ---------------------------------------------------------

    async def execute(self, run: ApplyRun) -> ApplyRun:
        """Take an APPROVED core run to a terminal state, or ``finalizing``."""
        try:
            run = await self._step(run, RunState.PREPARING, expect=RunState.APPROVED)
        except RunStateConflict:  # someone else moved it: leave it alone
            return await asyncio.to_thread(self._store.get, run.id) or run
        disabled = self._disabled()
        if disabled is not None:
            return await self._fail(run, "apply_disabled", disabled)
        survivors = await asyncio.to_thread(latest_active_plugins, self._store)
        if survivors is None:  # fail closed: nothing known about what must survive
            return await self._fail(run, "apply_disabled", NO_BOOT_REPORT)
        pin = (run.tarball_sha256 or "").strip()
        found = await self._judge(run, pin)
        if isinstance(found, StepFailure):
            return await self._fail(run, found.code, found.detail)
        target, version = found
        owner: dict[str, str] = {}
        if run.kind is RunKind.UPDATE:
            try:  # refused before anything runs: never fall back to runtime creds
                owner = await asyncio.to_thread(schema_owner_values, self._config)
            except SchemaEnvError as exc:
                return await self._fail(run, "migration_failed", str(exc))
        backup = await asyncio.to_thread(run_backup, self._runner, self._config)
        if backup is not None:
            return await self._fail(run, backup.code, backup.detail)
        return await self._install(run, target, version, survivors, owner)

    async def _judge(self, run: ApplyRun, pin: str) -> tuple[str, str] | StepFailure:
        """``(target, version)`` of the run, or why it must not run."""
        if run.kind is RunKind.ROLLBACK:
            if not _RUN_ID.fullmatch(pin):
                return StepFailure("verification_failed", "the run pins no anchor")
            refs = self._stack.rollback_images(pin).values()
            present = await asyncio.to_thread(
                lambda: all(cmp.image_present(self._docker, r) for r in refs)
            )
            if not present:
                return StepFailure(
                    "rollback_unavailable", "the images of that run are no longer here"
                )
            blocked = self._blocked(
                CoreRelease(
                    version=run.to_version or "",
                    commit_sha="0" * 40,
                    lock_sha256="",
                    migrations="none",
                    image_digest="sha256:" + "0" * 64,
                )
            )
            return blocked or (pin, run.to_version or "")
        if not _SHA.fullmatch(pin.lower()):
            return StepFailure("verification_failed", "the run pins no commit")
        keys = await asyncio.to_thread(self._keys, self._name)
        manifest = await verified_manifest(
            self._fetcher,
            keys,
            name=self._name,
            version=run.to_version or "",
            pinned_commit=pin.lower(),
        )
        if isinstance(manifest, StepFailure):
            return manifest
        release = CoreRelease.of(manifest)
        if not release_is_newer(self._framework, release.version):
            return StepFailure(
                "not_newer", "the release is not newer than what runs here"
            )
        blocked = self._blocked(release)
        if blocked is not None:
            return blocked
        if release.image_digest is None:  # the guards say so too; never guess
            return StepFailure("digest_unavailable", "the release signs no image")
        return cmp.digest_ref(self._stack.image, release.image_digest), release.version

    async def _install(
        self,
        run: ApplyRun,
        target: str,
        version: str,
        survivors: list[str],
        owner: dict[str, str],
    ) -> ApplyRun:
        if run.kind is RunKind.UPDATE:
            pulled = await asyncio.to_thread(
                cmp.pull,
                self._runner,
                self._docker,
                target,
                timeout=float(self._config.compose_pull_timeout_seconds),
            )
            if pulled is not None:
                return await self._fail(run, pulled.code, pulled.detail)
        current = await asyncio.to_thread(cmp.running_images, self._docker, self._stack)
        if current is None:
            return await self._fail(
                run, "compose_state_unknown", "the running images cannot be read"
            )
        tagged = await asyncio.to_thread(
            cmp.tag_anchor, self._runner, self._stack, current, run.id
        )
        if tagged is not None:
            return await self._fail(run, tagged.code, tagged.detail)
        run = await self._step(
            run,
            RunState.MIGRATING,
            previous_target=run.id,
            target=target,
            must_stay_active=survivors,
        )
        images = self._target_images(run)
        if images is None:
            return await self._fail(run, "verification_failed", "no target image")
        try:
            await asyncio.to_thread(
                cmp.write_override,
                self._stack.next_override,
                images,
                note=f"run {run.id}",
            )
        except (OSError, ValueError) as exc:
            return await self._fail(
                run,
                "compose_state_unknown",
                f"override not staged ({type(exc).__name__})",
            )
        if run.kind is RunKind.UPDATE:
            migrated = await asyncio.to_thread(
                cmp.migrate,
                self._runner,
                self._stack,
                owner,
                schema_init=self._config.schema_init,
                run_id=run.id,
            )
            if migrated is not None:
                await asyncio.to_thread(cmp.discard_staged, self._stack)
                return await self._fail(run, migrated.code, migrated.detail)
        return await self._activate(run, version, staged=True)

    async def resume_activation(self, run: ApplyRun) -> ApplyRun:
        """Reconcile: the updater died while activating; write the target, recreate, judge."""
        images = self._target_images(run)
        if images is None:
            return await self._roll_back(
                run, "interrupted", "the run recorded no target image"
            )
        if not await asyncio.to_thread(self._write_live, images, f"run {run.id}"):
            return await self._roll_back(run, "interrupted", "override not written")
        await asyncio.to_thread(cmp.discard_staged, self._stack)
        version = run.to_version or ""
        return await self._activate(run, version, staged=False)

    async def redo_rollback(self, run: ApplyRun) -> ApplyRun:
        """Reconcile: the updater died while rolling back; do it again (idempotent)."""
        detail = run.message.partition("; rollback: ")[0]
        if detail.startswith("rollback: "):
            detail = ""
        return await self._roll_back(run, run.failure or "interrupted", detail)

    def undo_swap(self, run: ApplyRun) -> None:
        """Reconcile a ``migrating`` run: only the staged override exists; drop it."""
        cmp.discard_staged(self._stack)

    # -- recreate, verdict, rollback -----------------------------------------

    async def _recreate_and_check(
        self, run: ApplyRun, version: str
    ) -> tuple[bool, str, str]:
        restart_at = self._now()
        rc = await asyncio.to_thread(
            cmp.up,
            self._runner,
            self._stack,
            timeout=float(self._config.compose_up_timeout_seconds),
        )
        if rc != 0:
            return False, "restart_failed", f"docker compose up exited {rc}"
        if run.state is not RunState.ROLLING_BACK:  # a rollback stays ROLLING_BACK
            await self._step(run, RunState.HEALTH_CHECKING)
        expect = CoreExpectation(
            run_id=run.id,
            version=version,
            restart_at=restart_at,
            must_stay_active=list(run.must_stay_active or []),
        )
        verdict = await wait_core_healthy(
            self._store,
            expect,
            self._config,
            probe=self._probe,
            clock=self._clock,
            sleep=self._sleep,
        )
        return verdict.ok, "health_failed", verdict.reason

    def _promote_locked(self) -> bool:
        try:
            with self._store.plugin_lock(CORE_CLAIM):
                cmp.promote(self._stack)
        except OSError as exc:
            logger.error("core_update_promote_failed error=%s", type(exc).__name__)
            return False
        return True

    async def _activate(self, run: ApplyRun, version: str, *, staged: bool) -> ApplyRun:
        run = await self._step(run, RunState.ACTIVATING)
        if staged and not await asyncio.to_thread(self._promote_locked):
            return await self._roll_back(run, "restart_failed", "override not promoted")
        ok, code, detail = await self._recreate_and_check(run, version)
        if not ok:
            current = await asyncio.to_thread(self._store.get, run.id)
            return await self._roll_back(current or run, code, detail)
        logger.info("AUDIT | CORE_UPDATE | serving run=%s version=%s", run.id, version)
        await asyncio.to_thread(self._prune)
        return await self._step(run, RunState.FINALIZING, message=FINALIZING_MESSAGE)

    def _prune(self) -> None:
        """Keep the anchors of the newest runs (a roll back needs them); untag the rest."""
        try:
            recent = self._store.history(CORE_CLAIM, self._config.keep_versions + 1)
            last = self._store.last_succeeded_update(CORE_CLAIM)
            keep = {r.id for r in recent} | {
                r.previous_target for r in recent if r.previous_target
            }
            if last is not None and last.previous_target:  # the roll back offer
                keep.add(last.previous_target)
            removed = cmp.prune_anchors(self._runner, self._docker, self._stack, keep)
        except Exception as exc:  # housekeeping never fails a run
            logger.warning("core_update_prune_failed error=%s", type(exc).__name__)
            return
        if removed:
            logger.info("core_update_pruned anchors=%d", removed)

    def _rolled_back_note(self, run: ApplyRun, detail: str) -> str:
        if run.kind is not RunKind.UPDATE:
            return detail
        note = f"schema changes from {run.to_version} remain"
        return f"{detail}; {note}" if detail else note

    async def _roll_back(self, run: ApplyRun, code: str, detail: str) -> ApplyRun:
        """Write the anchor back and recreate; ROLLBACK_FAILED keeps the claim."""
        run = await self._step(run, RunState.ROLLING_BACK, failure=code, message=detail)
        anchor = run.previous_target
        if anchor is None or not _RUN_ID.fullmatch(anchor):
            return await self._rollback_failed(run, code, detail, _NO_RESTORE)
        images = self._stack.rollback_images(anchor)
        if not await asyncio.to_thread(self._write_live, images, f"rollback {run.id}"):
            return await self._rollback_failed(run, code, detail, _NO_RESTORE)
        await asyncio.to_thread(cmp.discard_staged, self._stack)
        ok, _, why = await self._recreate_and_check(run, run.from_version or "")
        if ok:
            return await self._step(
                run,
                RunState.ROLLED_BACK,
                message=self._rolled_back_note(run, detail),
                failure=code,
            )
        return await self._rollback_failed(run, code, detail, why)

    async def _rollback_failed(
        self, run: ApplyRun, code: str, detail: str, why: str
    ) -> ApplyRun:
        logger.critical("AUDIT | CORE_UPDATE | rollback_failed run=%s: %s", run.id, why)
        message = f"{detail}; rollback: {why}" if detail else f"rollback: {why}"
        return await self._step(
            run, RunState.ROLLBACK_FAILED, message=message, failure=code
        )


__all__ = ["FINALIZING_MESSAGE", "CoreComposeDriver"]
