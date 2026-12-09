"""Moving a staged candidate into the catalog, across filesystems if it has to.

Publishing is one rename: a new skill's directory, or a revision's ``SKILL.md``.
A rename cannot cross a filesystem (``EXDEV``), and the two sides can be on
different ones: the default staging root is a hidden sibling of the managed root,
which is the same filesystem unless the managed root is itself a mount point (a
volume mounted at ``data/skills/managed``), or the operator put ``staging_root``
elsewhere.

Without a fallback every publish on such a deployment fails and the accepted
candidate is thrown away. So on ``EXDEV`` the staged content is copied into a
temporary sibling of the destination (the same parent, so the same filesystem),
its digest is checked again against the one pinned at staging, and only then is it
renamed into place atomically, so a reader still sees all of it or none.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import os
import shutil
import tempfile
from pathlib import Path
from typing import Final

__all__ = ["move_staged_dir", "replace_staged_file"]

_SKILL: Final = "SKILL.md"
#: The skill file under a name no catalog scan lists, until the copy is verified.
_HELD: Final = "SKILL.md.part"


def move_staged_dir(src: Path, dst: Path, *, sha256: str) -> None:
    """Move the staged directory *src* to *dst* (which must not exist as a skill).

    Args:
        src: The staged candidate's directory.
        dst: The skill directory to publish it as.
        sha256: The digest ``SKILL.md`` was staged with.

    Raises:
        ValueError: The copy does not match *sha256*.
        OSError: The move failed (also a cross-filesystem copy that did).
    """
    try:
        os.rename(src, dst)
        return
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
    held = Path(tempfile.mkdtemp(prefix=f".{dst.name}.publish-", dir=dst.parent))
    try:
        for entry in src.iterdir():
            target = held / (_HELD if entry.name == _SKILL else entry.name)
            if entry.is_dir() and not entry.is_symlink():
                shutil.copytree(entry, target, symlinks=True)
            else:
                shutil.copy2(entry, target, follow_symlinks=False)
        _verify(held / _HELD, sha256)
        os.replace(held / _HELD, held / _SKILL)
        os.replace(held, dst)
    except BaseException:
        shutil.rmtree(held, ignore_errors=True)
        raise
    shutil.rmtree(src, ignore_errors=True)


def replace_staged_file(src: Path, dst: Path, *, sha256: str) -> None:
    """Replace the live file *dst* with the staged file *src*, atomically.

    Args:
        src: The staged ``SKILL.md``.
        dst: The live ``SKILL.md``.
        sha256: The digest *src* was staged with.

    Raises:
        ValueError: The copy does not match *sha256*.
        OSError: The replacement failed.
    """
    try:
        os.replace(src, dst)
        return
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
    fd, held = tempfile.mkstemp(dir=dst.parent, prefix=f".{dst.name}.")
    try:
        with os.fdopen(fd, "wb") as out, src.open("rb") as source:
            shutil.copyfileobj(source, out)
            out.flush()
            os.fsync(out.fileno())
        _verify(Path(held), sha256)
        os.replace(held, dst)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(held)
        raise


def _verify(path: Path, sha256: str) -> None:
    if hashlib.sha256(path.read_bytes()).hexdigest() != sha256:
        raise ValueError(
            "the copy of the staged candidate does not match the digest it was "
            "staged with; refusing to publish it"
        )
