"""Staging area for candidate managed skills.

A generated skill is text a model wrote from observed failures, headed for a
catalog every tenant reads. It must not be in that catalog while it is being
judged, while a person decides about it, or after either has said no. So a
candidate is *staged* in a directory of its own, outside the catalog root, and
only an accepted one is *published* into the catalog, by one rename::

    <staging_root>/<name>/SKILL.md     the candidate
    <staging_root>/<name>/stage.json   {"mode", "sha256", "base_sha256"}
    <staging_root>/<name>/meta.json    (a new skill) the hash and best score
                                       it will be published with

``stage.json`` pins the candidate's SHA-256 when it is staged; publishing
refuses a file that no longer matches it, and an approval request carries the
same digest, so what a reviewer approved is what is published.

A validator that has to run the candidate reads it from :meth:`staged_path`,
or builds an isolated catalog over :attr:`StagingMixin.staging_root`: nothing a
tenant reads can see it. A rejected, denied or failed candidate is deleted.

The default staging root is a hidden sibling of the managed root, so publishing is
a rename on one filesystem. When the two are on different ones (the managed root is
a mount point, or ``staging_root`` was set elsewhere) the move falls back to a
verified copy (:mod:`baselith.core.skill_evolution.staging_move`).

A candidate waiting for a person is marked (``approval.pending``) when the request
is made and unmarked when it is decided. The stale purge leaves a marked candidate
alone, up to :data:`PENDING_APPROVAL_SECONDS`: a person may take longer than the six
hours that mark a dead run's orphan, and the publish that follows must find it.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from baselith.core.observability.logging import get_logger
from baselith.core.plugins.declarative import split_frontmatter
from baselith.core.skill_evolution.staging_move import (
    move_staged_dir,
    replace_staged_file,
)
from baselith.core.skill_evolution.types import SkillProposal
from baselith.core.skill_evolution.writer_io import (
    atomic_write,
    render_skill,
    validate_round_trip,
)

__all__ = [
    "APPROVAL_MARKER",
    "PENDING_APPROVAL_SECONDS",
    "STALE_STAGING_SECONDS",
    "StagingMixin",
]

logger = get_logger(__name__)

#: A staged candidate older than this is an orphan (its run died) and is
#: cleared instead of blocking the next candidate of the same name.
STALE_STAGING_SECONDS: Final[float] = 6 * 3600.0
#: A candidate marked as waiting for a person is kept this long instead: a
#: decision can take days, and the ceiling still clears one nobody ever makes.
PENDING_APPROVAL_SECONDS: Final[float] = 7 * 24 * 3600.0
#: The file inside a staged candidate that says its approval is pending.
APPROVAL_MARKER: Final = "approval.pending"
_RECORD: Final = "stage.json"


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _is_stale(staged: Path, now: float, max_age: float, ceiling: float) -> bool:
    """Whether the candidate in *staged* is an orphan.

    One that is waiting for a person (marked less than *ceiling* ago) never is;
    anything else is when its directory is *max_age* old.
    """
    try:
        if now - (staged / APPROVAL_MARKER).stat().st_mtime < ceiling:
            return False
    except (FileNotFoundError, NotADirectoryError):
        pass
    return now - staged.stat().st_mtime >= max_age


class StagingMixin:
    """Stage, publish and discard candidate skills for a ``ManagedSkillWriter``."""

    if TYPE_CHECKING:
        _root: Path
        _staging_root: Path

        def _skill_dir(self, name: str) -> Path: ...
        def _record_hash(self, skill_dir: Path, content: str) -> None: ...
        def _update_best_score_sync(self, name: str, score: float) -> None: ...
        def _rollback_sync(self, name: str) -> bool: ...
        @staticmethod
        def _current_version(skill_dir: Path) -> int: ...
        @staticmethod
        def _read_meta_file(skill_dir: Path) -> dict[str, Any]: ...
        @staticmethod
        def _write_meta_file(skill_dir: Path, meta: dict[str, Any]) -> None: ...

    @property
    def staging_root(self) -> Path:
        """The directory candidates are staged under (never a catalog root)."""
        return self._staging_root

    def staged_path(self, name: str) -> Path:
        """Where the candidate named *name* is (or would be) staged.

        Raises:
            ValueError: On an unsafe name.
        """
        self._skill_dir(name)  # validates the name
        return self._staging_root / name / "SKILL.md"

    async def stage(self, proposal: SkillProposal) -> Path:
        """Stage *proposal* as a NEW skill. The catalog is not touched.

        Raises:
            ValueError: Unsafe name, a skill of that name already live, a
                candidate of that name already staged, or a body that breaks
                the frontmatter round-trip.
        """
        return await asyncio.to_thread(self._stage_sync, proposal, "create", None)

    async def stage_revision(
        self,
        name: str,
        body: str,
        *,
        source_pattern_ids: list[str] | None = None,
        expected_body: str | None = None,
    ) -> Path:
        """Stage a new body for the existing skill *name*; the live one stays.

        Args:
            name: The existing skill.
            body: The complete new body.
            source_pattern_ids: Patterns that motivated the revision.
            expected_body: The body the revision was made from. A skill that
                differs is left alone and the call raises.

        Raises:
            ValueError: As :meth:`stage`, and no such skill or a skill that no
                longer matches ``expected_body``.
        """
        return await asyncio.to_thread(
            self._stage_revision_sync,
            name,
            body,
            list(source_pattern_ids or []),
            expected_body,
        )

    async def has_staged(self, name: str) -> bool:
        """Whether a candidate named *name* is staged."""
        return await asyncio.to_thread(self.staged_path(name).exists)

    async def read_staged(self, name: str) -> str | None:
        """The staged ``SKILL.md`` text of *name*, or ``None``."""
        return await asyncio.to_thread(self._read_staged_sync, name)

    async def staged_digest(self, name: str) -> str | None:
        """The SHA-256 pinned when *name* was staged, or ``None``."""
        return await asyncio.to_thread(self._staged_digest_sync, name)

    async def publish(self, name: str, *, score: float | None = None) -> Path:
        """Publish the staged candidate *name* into the catalog.

        A new skill arrives by one directory rename, complete (``SKILL.md``,
        hash, best score), so a reader sees all of it or none. A revision
        archives the live version and replaces ``SKILL.md`` atomically.

        Args:
            name: The staged candidate.
            score: The validation score to record as the best so far.

        Returns:
            Path of the published ``SKILL.md``.

        Raises:
            ValueError: Nothing staged under that name, the staged file no
                longer matches its pinned digest, the live skill appeared (new)
                or changed (revision) since staging, or the move failed. The
                candidate stays staged; the caller discards it.
        """
        return await asyncio.to_thread(self._publish_sync, name, score)

    async def discard(self, name: str) -> bool:
        """Delete the staged candidate *name*. ``True`` when there was one.

        Only the staged candidate: the live skill is never touched.
        """
        return await asyncio.to_thread(self._discard_sync, name)

    async def withdraw(self, name: str) -> bool:
        """Undo a candidate that was written straight into the catalog.

        For a version put there with ``write()`` rather than staged: the
        previous version is restored, or, for a first version that was never
        accepted, the skill is removed (a first version has no archive to
        restore, and leaving it would serve a rejected skill). It never touches
        a staged candidate and never a skill that was accepted and has no
        newer version: use :meth:`discard` for a staged one.

        Returns:
            ``True`` when something was restored or removed.
        """
        return await asyncio.to_thread(self._withdraw_sync, name)

    async def mark_approval_pending(self, name: str) -> None:
        """Record that a person is being asked about the candidate *name*.

        While the mark stands the stale purge, and a new candidate of the same
        name, leave the candidate alone (up to :data:`PENDING_APPROVAL_SECONDS`).
        Call :meth:`clear_approval_pending` once the request is decided. Best
        effort: a mark that cannot be written is logged, not raised.
        """
        await asyncio.to_thread(self._mark_pending_sync, name)

    async def clear_approval_pending(self, name: str) -> None:
        """The request for *name* is decided: drop the mark, restart its clock.

        A denied or failed candidate is deleted, not cleared. Never raises.
        """
        await asyncio.to_thread(self._clear_pending_sync, name)

    async def purge_stale_staging(
        self,
        max_age_seconds: float = STALE_STAGING_SECONDS,
        *,
        pending_ceiling_seconds: float = PENDING_APPROVAL_SECONDS,
    ) -> int:
        """Delete candidates staged longer ago than *max_age_seconds*.

        A candidate marked as waiting for a person (see
        :meth:`mark_approval_pending`) is kept until the mark is
        *pending_ceiling_seconds* old; a decided, denied or failed one carries no
        mark and goes by the ordinary age.

        Returns:
            How many were deleted.
        """
        return await asyncio.to_thread(
            self._purge_sync, max_age_seconds, pending_ceiling_seconds
        )

    # ------------------------------------------------------------------
    # Blocking internals (run in a worker thread)
    # ------------------------------------------------------------------

    def _stage_revision_sync(
        self,
        name: str,
        body: str,
        source_pattern_ids: list[str],
        expected_body: str | None,
    ) -> Path:
        live = self._skill_dir(name) / "SKILL.md"
        if not live.exists():
            raise ValueError(
                f"managed skill {name!r} does not exist; nothing to revise"
            )
        text = live.read_text(encoding="utf-8")
        front, current = split_frontmatter(text)
        if expected_body is not None and current != expected_body:
            raise ValueError(
                f"managed skill {name!r} changed since it was read; "
                "refusing to stage a revision of an older version"
            )
        proposal = SkillProposal(
            name=name,
            description=str(front.get("description", "")),
            body=body,
            source_pattern_ids=source_pattern_ids,
        )
        return self._stage_sync(proposal, "revise", _sha256(text.encode("utf-8")))

    def _stage_sync(
        self, proposal: SkillProposal, mode: str, base_sha256: str | None
    ) -> Path:
        skill_dir = self._skill_dir(proposal.name)
        if mode == "create" and (skill_dir / "SKILL.md").exists():
            raise ValueError(
                f"managed skill {proposal.name!r} already exists; refusing to "
                "stage a new skill over it"
            )
        rendered = render_skill(proposal, version=self._current_version(skill_dir) + 1)
        validate_round_trip(proposal, rendered)
        digest = _sha256(rendered.encode("utf-8"))
        target = self._claim(proposal.name)
        try:
            atomic_write(target / "SKILL.md", rendered)
            record = {"mode": mode, "sha256": digest, "base_sha256": base_sha256}
            atomic_write(target / _RECORD, json.dumps(record))
        except BaseException:
            shutil.rmtree(target, ignore_errors=True)
            raise
        return target / "SKILL.md"

    def _claim(self, name: str) -> Path:
        """Create the staging directory of *name*, exclusively."""
        self._staging_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        target = self._staging_root / name
        try:
            target.mkdir(mode=0o700)
        except FileExistsError:
            try:
                stale = _is_stale(
                    target, time.time(), STALE_STAGING_SECONDS, PENDING_APPROVAL_SECONDS
                )
            except FileNotFoundError:
                stale = True
            if not stale:
                raise ValueError(
                    f"a candidate for managed skill {name!r} is already staged"
                ) from None
            shutil.rmtree(target, ignore_errors=True)
            target.mkdir(mode=0o700)
        return target

    def _record(self, name: str) -> dict[str, Any]:
        staged = self.staged_path(name).parent
        try:
            record = json.loads((staged / _RECORD).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise ValueError(f"no staged candidate named {name!r}") from None
        if not isinstance(record, dict) or "sha256" not in record:
            raise ValueError(f"staged candidate {name!r} has no readable record")
        return record

    def _read_staged_sync(self, name: str) -> str | None:
        path = self.staged_path(name)
        return path.read_text(encoding="utf-8") if path.exists() else None

    def _staged_digest_sync(self, name: str) -> str | None:
        try:
            return str(self._record(name)["sha256"])
        except ValueError:
            return None

    def _publish_sync(self, name: str, score: float | None) -> Path:
        record = self._record(name)
        staged_dir = self.staged_path(name).parent
        staged_file = staged_dir / "SKILL.md"
        data = staged_file.read_bytes()
        if _sha256(data) != record["sha256"]:
            raise ValueError(
                f"staged candidate {name!r} no longer matches the digest it "
                "was staged with; refusing to publish it"
            )
        skill_dir = self._skill_dir(name)
        if record.get("mode") == "create":
            return self._publish_new(name, staged_dir, skill_dir, record, score)
        return self._publish_revision(name, staged_dir, skill_dir, record, data, score)

    def _publish_new(
        self,
        name: str,
        staged_dir: Path,
        skill_dir: Path,
        record: dict[str, Any],
        score: float | None,
    ) -> Path:
        if (skill_dir / "SKILL.md").exists():
            raise ValueError(f"managed skill {name!r} appeared since staging")
        self._write_meta_file(
            staged_dir, {"best_score": score, "content_sha256": record["sha256"]}
        )
        (staged_dir / _RECORD).unlink()
        (staged_dir / APPROVAL_MARKER).unlink(missing_ok=True)
        self._root.mkdir(parents=True, exist_ok=True)
        try:
            move_staged_dir(staged_dir, skill_dir, sha256=record["sha256"])
        except OSError as exc:
            raise ValueError(f"cannot publish managed skill {name!r}: {exc}") from exc
        return skill_dir / "SKILL.md"

    def _publish_revision(
        self,
        name: str,
        staged_dir: Path,
        skill_dir: Path,
        record: dict[str, Any],
        data: bytes,
        score: float | None,
    ) -> Path:
        live = skill_dir / "SKILL.md"
        if not live.exists():
            raise ValueError(f"managed skill {name!r} disappeared since staging")
        current = live.read_text(encoding="utf-8")
        if _sha256(current.encode("utf-8")) != record.get("base_sha256"):
            raise ValueError(
                f"managed skill {name!r} changed since the candidate was staged; "
                "refusing to overwrite the newer version"
            )
        next_version = self._current_version(skill_dir) + 1
        versions = skill_dir / ".versions"
        versions.mkdir(exist_ok=True)
        atomic_write(versions / f"{next_version - 1}.md", current)
        try:
            replace_staged_file(staged_dir / "SKILL.md", live, sha256=record["sha256"])
        except OSError as exc:
            raise ValueError(f"cannot publish managed skill {name!r}: {exc}") from exc
        self._record_hash(skill_dir, data.decode("utf-8"))
        if score is not None:
            self._update_best_score_sync(name, score)
        shutil.rmtree(staged_dir, ignore_errors=True)
        return live

    def _discard_sync(self, name: str) -> bool:
        staged_dir = self.staged_path(name).parent
        if not staged_dir.exists():
            return False
        shutil.rmtree(staged_dir, ignore_errors=True)
        return True

    def _withdraw_sync(self, name: str) -> bool:
        if self._rollback_sync(name):
            return True
        skill_dir = self._skill_dir(name)
        never_accepted = self._read_meta_file(skill_dir)["best_score"] is None
        if never_accepted and self._current_version(skill_dir) == 1:
            shutil.rmtree(skill_dir)
            return True
        return False

    def _purge_sync(self, max_age_seconds: float, pending_ceiling: float) -> int:
        if not self._staging_root.is_dir():
            return 0
        now = time.time()
        purged = 0
        for child in self._staging_root.iterdir():
            try:
                if _is_stale(child, now, max_age_seconds, pending_ceiling):
                    shutil.rmtree(child, ignore_errors=True)
                    purged += 1
            except OSError:
                continue
        return purged

    def _mark_pending_sync(self, name: str) -> None:
        staged = self.staged_path(name).parent
        try:
            atomic_write(
                staged / APPROVAL_MARKER, json.dumps({"requested_at": time.time()})
            )
        except OSError as exc:
            logger.warning(
                "skill_approval_marker_not_written", skill=name, error=str(exc)
            )

    def _clear_pending_sync(self, name: str) -> None:
        staged = self.staged_path(name).parent
        try:
            (staged / APPROVAL_MARKER).unlink(missing_ok=True)
            os.utime(staged)
        except FileNotFoundError:
            return  # the candidate is gone: nothing is waiting on it
        except OSError as exc:
            logger.warning(
                "skill_approval_marker_not_cleared", skill=name, error=str(exc)
            )
