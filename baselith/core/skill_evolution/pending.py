"""The mark that says a staged candidate is waiting for a person.

The mark is a file beside the candidate (``approval.pending``). It keeps the
stale purge away, and it carries what the decision needs later, possibly in
another process: the validation score and the patterns the candidate came from.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from baselith.core.observability.logging import get_logger
from baselith.core.skill_evolution.writer_io import atomic_write

__all__ = ["APPROVAL_MARKER", "PendingApprovalMixin"]

logger = get_logger(__name__)

#: The file inside a staged candidate that says its approval is pending.
APPROVAL_MARKER: Final = "approval.pending"


class PendingApprovalMixin:
    """Mark, read and clear the approval a staged candidate is waiting for."""

    if TYPE_CHECKING:
        _staging_root: Path

        def staged_path(self, name: str) -> Path: ...
        def _record(self, name: str) -> dict[str, Any]: ...

    async def mark_approval_pending(
        self,
        name: str,
        *,
        score: float | None = None,
        source_pattern_ids: list[str] | None = None,
    ) -> None:
        """Record that a person is being asked about the candidate *name*.

        While the mark stands the stale purge, and a new candidate of the same
        name, leave the candidate alone (up to ``PENDING_APPROVAL_SECONDS``).
        Call :meth:`clear_approval_pending` once the request is decided. Best
        effort: a mark that cannot be written is logged, not raised.

        Args:
            name: The staged candidate.
            score: The validation score it is published with if approved.
            source_pattern_ids: Patterns to promote if it is approved.
        """
        request = {
            "requested_at": time.time(),
            "score": score,
            "source_pattern_ids": list(source_pattern_ids or []),
        }
        await asyncio.to_thread(self._mark_pending_sync, name, request)

    async def clear_approval_pending(self, name: str) -> None:
        """The request for *name* is decided: drop the mark, restart its clock.

        A denied or failed candidate is deleted, not cleared. Never raises.
        """
        await asyncio.to_thread(self._clear_pending_sync, name)

    async def pending_approval(self, name: str) -> dict[str, Any] | None:
        """What is waiting for a person under *name*, or ``None``.

        Returns:
            ``{"name", "mode", "sha256", "requested_at", "score",
            "source_pattern_ids"}``; ``mode`` is ``create`` or ``revise``, and
            ``sha256`` is the digest of the text a decision is about.
        """
        return await asyncio.to_thread(self._pending_sync, name)

    async def list_pending_approvals(self) -> list[dict[str, Any]]:
        """Every candidate waiting for a person, oldest request first."""
        return await asyncio.to_thread(self._list_pending_sync)

    def _mark_pending_sync(self, name: str, request: dict[str, Any]) -> None:
        staged = self.staged_path(name).parent
        try:
            atomic_write(staged / APPROVAL_MARKER, json.dumps(request))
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

    def _pending_sync(self, name: str) -> dict[str, Any] | None:
        marker = self.staged_path(name).parent / APPROVAL_MARKER
        try:
            request = json.loads(marker.read_text(encoding="utf-8"))
            record = self._record(name)
        except (OSError, ValueError):
            return None
        if not isinstance(request, dict):
            return None
        return {
            "name": name,
            "mode": record.get("mode"),
            "sha256": str(record["sha256"]),
            "requested_at": request.get("requested_at"),
            "score": request.get("score"),
            "source_pattern_ids": list(request.get("source_pattern_ids") or []),
        }

    def _list_pending_sync(self) -> list[dict[str, Any]]:
        if not self._staging_root.is_dir():
            return []
        markers = self._staging_root.glob(f"*/{APPROVAL_MARKER}")
        found = [self._pending_sync(marker.parent.name) for marker in markers]
        return sorted(
            (request for request in found if request is not None),
            key=lambda request: float(request["requested_at"] or 0.0),
        )
