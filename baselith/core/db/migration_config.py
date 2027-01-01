"""Locate the packaged Alembic migrations and build their configuration.

The migration scripts ship inside the package (``baselith/core/db/migrations``), so a
wheel-installed deployment can run them from any working directory. Every code
path that runs or inspects migrations — the startup upgrade, the startup
revision check, ``baselith db migrate`` and ``baselith doctor`` — goes through
:func:`build_alembic_config` instead of reading ``alembic.ini`` from the cwd.

The repository-root ``alembic.ini`` remains for developers running the
``alembic`` CLI directly; it points at the same directory.
"""

from __future__ import annotations

import re
from importlib.resources import files
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from alembic.config import Config

MIGRATIONS_DIRNAME = "migrations"
"""Directory, relative to the ``baselith.core.db`` package, holding ``env.py``."""

#: Packaged revision ids are numbered in order: ``022_…``, ``002b_…``.
_REVISION_ORDER_RE = re.compile(r"(\d{3,})([a-z]?)_")


class MigrationsNotFoundError(RuntimeError):
    """The packaged migration scripts are missing from the installation."""


def _package_root() -> Path:
    """Return the filesystem directory of the ``baselith.core.db`` package."""
    return Path(str(files(__package__ or "baselith.core.db"))).resolve()


def migrations_dir() -> Path:
    """Return the directory holding the packaged Alembic environment.

    Returns:
        Absolute path of the directory containing ``env.py`` and ``versions/``.

    Raises:
        MigrationsNotFoundError: The installation does not carry the scripts —
            typically a wheel built without their package-data entry.
    """
    location = _package_root() / MIGRATIONS_DIRNAME
    if not (location / "env.py").is_file() or not (location / "versions").is_dir():
        raise MigrationsNotFoundError(
            f"Alembic migrations not found at {location}: the installed "
            "baselith-core package is missing baselith/core/db/migrations "
            "(env.py and versions/)."
        )
    return location


def build_alembic_config() -> Config:
    """Build an Alembic ``Config`` bound to the packaged migrations.

    No ``alembic.ini`` is read, so the result is independent of the working
    directory. The database URL comes from the storage settings inside
    ``env.py``, as it always has.

    Returns:
        A configuration whose ``script_location`` is :func:`migrations_dir`.

    Raises:
        MigrationsNotFoundError: The packaged scripts are missing.
    """
    from alembic.config import Config

    config = Config()
    # ConfigParser interpolates ``%``; an install path containing one must
    # reach Alembic verbatim.
    config.set_main_option("script_location", str(migrations_dir()).replace("%", "%%"))
    return config


def migration_heads() -> tuple[str, ...]:
    """Return the head revision(s) of the packaged migration graph.

    Loading every revision module is the cheapest proof that the scripts are
    not only present but importable.

    Returns:
        The head revision identifiers.

    Raises:
        MigrationsNotFoundError: The packaged scripts are missing.
    """
    from alembic.script import ScriptDirectory

    return tuple(ScriptDirectory.from_config(build_alembic_config()).get_heads())


def is_newer_revision(revision: str, head: str) -> bool:
    """Whether an unknown database revision was written by a later release.

    An older package cannot look up a revision it does not ship, so the number
    in front of the id is all there is to go by. A higher one means a newer
    release migrated this database, and the older code may run on it. Anything
    else — no number, or one this package should know — is a damaged or foreign
    ``alembic_version`` and must not be taken for a rollback.

    Args:
        revision: A revision id the packaged scripts do not contain.
        head: The packaged head revision.

    Returns:
        ``True`` only when both ids are numbered and ``revision`` comes later.
    """
    found, packaged = (_REVISION_ORDER_RE.match(r) for r in (revision, head))
    if found is None or packaged is None:
        return False
    return (int(found[1]), found[2]) > (int(packaged[1]), packaged[2])


__all__ = [
    "MIGRATIONS_DIRNAME",
    "MigrationsNotFoundError",
    "build_alembic_config",
    "is_newer_revision",
    "migration_heads",
    "migrations_dir",
]
