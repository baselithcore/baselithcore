"""File primitives shared by the managed-skill writer and its staging area.

Every write goes through a temp file and a rename, so a reader sees the old
content or the new one and never a torn file; a create-only write is a hard
link, which refuses an existing target.
"""

from __future__ import annotations

import contextlib
import os
import tempfile
from pathlib import Path

import yaml

from baselith.core.plugins.declarative import split_frontmatter
from baselith.core.skill_evolution.types import SkillProposal

__all__ = ["atomic_create", "atomic_write", "render_skill", "validate_round_trip"]


def atomic_write(path: Path, content: str) -> None:
    """Write *content* to *path* via temp file + rename (no torn writes)."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def atomic_create(path: Path, content: str) -> None:
    """Create *path* with *content*, failing if it already exists.

    The content is written to a temp file and hard-linked into place: the link
    is atomic and refuses an existing target, so two writers racing to create
    the same skill cannot both succeed, and a reader never sees a torn file.
    """
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        try:
            os.link(tmp, path)
        except FileExistsError:
            raise ValueError(
                f"managed skill file {path.parent.name!r} already exists; "
                "refusing to replace it (create-only write)"
            ) from None
    finally:
        with contextlib.suppress(OSError):
            os.unlink(tmp)


def render_skill(proposal: SkillProposal, *, version: int) -> str:
    """Render frontmatter + body for one skill version."""
    front = yaml.safe_dump(
        {
            "name": proposal.name,
            "description": proposal.description,
            "version": str(version),
        },
        sort_keys=False,
        allow_unicode=True,
    ).strip()
    return f"---\n{front}\n---\n\n{proposal.body.rstrip()}\n"


def validate_round_trip(proposal: SkillProposal, rendered: str) -> None:
    """Ensure the rendered document parses back to the same card.

    A body opening with ``---`` is rejected outright: this parser survives
    it (the blank line after the frontmatter disambiguates), but other
    frontmatter consumers of the same file format may not.
    """
    if proposal.body.lstrip().startswith("---"):
        raise ValueError("skill body must not start with a '---' line")
    try:
        front, body = split_frontmatter(rendered)
    except Exception as exc:
        raise ValueError(f"rendered skill does not parse: {exc}") from exc
    if front.get("name") != proposal.name or body.strip() != proposal.body.strip():
        raise ValueError("rendered skill round-trip mismatch")
