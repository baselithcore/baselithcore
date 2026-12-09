"""``<NAME>_FILE`` indirection for the framework's own credentials.

Docker and Kubernetes mount a secret as a file, not as an environment variable.
The convention that bridges the two is a second variable naming the file:
``SECRET_KEY_FILE=/run/secrets/secret_key`` supplies ``SECRET_KEY``, and
``DB_PASSWORD_FILE=/run/secrets/db_password`` supplies ``DB_PASSWORD``. The same
holds for every other credential ``SecurityConfig`` and ``StorageConfig`` bind:
``ADMIN_PASS_FILE``, ``ADMIN_PASS_HASHED_FILE``, ``API_KEYS_USER_FILE``,
``API_KEYS_ADMIN_FILE``, ``API_KEYS_JOB_FILE``, ``API_KEYS_SCOPED_FILE``,
``JWT_SIGNING_KEY_FILE``, ``JWT_KEYS_FILE``, ``METRICS_PASSWORD_FILE`` and
``DATA_ENCRYPTION_KEYS_FILE``.

This is a settings *source*, not a secrets backend. ``SECRETS_BACKEND`` selects
where *connector* credentials come from (``get_secret``); it never reached the
framework's own settings, which bind straight from the environment. This module
is what lets a mounted file do that.

Rules, each of which fails closed:

- The variable ``X`` itself wins. ``X`` and ``X_FILE`` both set logs a warning
  and uses ``X``; an *empty* ``X`` counts as unset, since Compose and Helm
  template an absent value to ``X=``.
- The file is resolved through symlinks first (Kubernetes mounts secrets as a
  chain of them), and what it resolves to must be a regular file that is not
  world-writable and not larger than :data:`MAX_SECRET_FILE_BYTES`.
- One trailing newline is removed (``echo secret > file``); nothing else is.
- A named file that cannot be used is an error that names the setting and the
  path. It never falls back to ``X`` or to nothing, because starting with a
  different credential than the one the operator mounted is worse than not
  starting. The content is never part of any message.

Which settings qualify is derived, not listed: every field of an opted-in class
whose type holds a ``SecretStr``. A credential added tomorrow therefore gets the
indirection with the field, and one that is not a secret never does.
"""

from __future__ import annotations

import logging
import os
import stat
from typing import Any, get_args

from pydantic import SecretStr
from pydantic.fields import FieldInfo
from pydantic_settings import BaseSettings, PydanticBaseSettingsSource

logger = logging.getLogger(__name__)

#: Upper bound on a secret file. The largest legitimate one is a ``JWT_KEYS``
#: ring of a few PEM public keys; anything near this is a wrong mount.
MAX_SECRET_FILE_BYTES = 64 * 1024

_SUFFIX = "_FILE"


class SecretFileError(ValueError):
    """A ``<NAME>_FILE`` that names a file the framework will not read.

    The message names the setting and the path, and never the content.
    """


def _read_capped(fd: int) -> bytes:
    """Read ``fd`` to EOF, stopping one byte past :data:`MAX_SECRET_FILE_BYTES`.

    A single ``os.read`` may return fewer bytes than asked for, so the loop is
    what makes "the whole file" and "too big" distinguishable.
    """
    chunks: list[bytes] = []
    remaining = MAX_SECRET_FILE_BYTES + 1
    while remaining > 0:
        chunk = os.read(fd, remaining)
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _looks_like_a_path(value: str) -> bool:
    """Whether ``value`` can safely be echoed as a filesystem path."""
    return (
        os.path.isabs(value)
        and len(value) <= 256
        and not any(ch.isspace() or ch == "=" for ch in value)
    )


def read_secret_file(setting: str, path: str) -> str:
    """Read the credential ``setting`` from the file at ``path``.

    Args:
        setting: The variable the file supplies (``SECRET_KEY``), used only to
            name it in an error.
        path: The value of ``<setting>_FILE``.

    Returns:
        The file's text without one trailing newline.

    Raises:
        SecretFileError: If the path cannot be opened, does not resolve to a
            regular file, is world-writable, is larger than
            :data:`MAX_SECRET_FILE_BYTES`, is not UTF-8, or is empty.
    """
    # The path is echoed to help the operator, but only when it looks like one:
    # an operator who put the secret itself in ``<NAME>_FILE`` would otherwise
    # see it, and ship it to the log aggregator, in the refusal.
    shown = path if _looks_like_a_path(path) else "<not shown: not an absolute path>"
    label = f"{setting}{_SUFFIX}={shown}"
    try:
        resolved = os.path.realpath(path)
        # The path is symlink-free now. O_NOFOLLOW turns a swap to a symlink
        # between the resolve and the open into a refusal. O_NONBLOCK keeps a
        # FIFO from hanging startup before the type check below can refuse it.
        flags = (
            os.O_RDONLY
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NONBLOCK", 0)
        )
        fd = os.open(resolved, flags)
    except (OSError, ValueError) as exc:
        reason = exc.strerror if isinstance(exc, OSError) else "invalid path"
        raise SecretFileError(f"{label}: cannot be opened ({reason}).") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise SecretFileError(f"{label}: not a regular file.")
        if os.name == "posix" and info.st_mode & stat.S_IWOTH:
            raise SecretFileError(
                f"{label}: world-writable, so anyone on the host could replace "
                "the credential (chmod o-w it)."
            )
        if info.st_size > MAX_SECRET_FILE_BYTES:
            raise SecretFileError(
                f"{label}: larger than {MAX_SECRET_FILE_BYTES} bytes."
            )
        data = _read_capped(fd)
    except OSError as exc:
        raise SecretFileError(f"{label}: cannot be read ({exc.strerror}).") from exc
    finally:
        os.close(fd)
    if len(data) > MAX_SECRET_FILE_BYTES:
        raise SecretFileError(f"{label}: larger than {MAX_SECRET_FILE_BYTES} bytes.")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SecretFileError(f"{label}: not valid UTF-8 text.") from exc
    if text.endswith("\n"):
        text = text[:-1]
        if text.endswith("\r"):
            text = text[:-1]
    if not text:
        raise SecretFileError(f"{label}: empty.")
    return text


def _holds_secret(annotation: Any) -> bool:
    """Whether a field type is, or contains, ``SecretStr``."""
    if annotation is SecretStr:
        return True
    return any(_holds_secret(arg) for arg in get_args(annotation))


def _names(info: FieldInfo, field_name: str) -> list[str]:
    """Environment names binding a field, primary first."""
    alias = info.validation_alias or info.alias or field_name
    if isinstance(alias, str):
        return [alias]
    choices = getattr(alias, "choices", ())
    return [c for c in choices if isinstance(c, str)] or [field_name]


def _environ(name: str) -> str | None:
    """``os.environ[name]``, case-insensitively like the settings classes."""
    value = os.environ.get(name)
    return value if value is not None else os.environ.get(name.lower())


def file_secret_variables(settings_cls: type[BaseSettings]) -> list[str]:
    """The ``<NAME>_FILE`` variables ``settings_cls`` honours, in field order.

    Args:
        settings_cls: A class using :class:`FileSecretsMixin`.

    Returns:
        One variable name per credential field.
    """
    return [
        f"{_names(info, name)[0]}{_SUFFIX}"
        for name, info in settings_cls.model_fields.items()
        if _holds_secret(info.annotation)
    ]


class SecretFileSource(PydanticBaseSettingsSource):
    """Settings source that fills credential fields from ``<NAME>_FILE`` files.

    Sits between the constructor arguments and the environment: an explicit
    argument still wins, and the source yields nothing for a field whose own
    variable is set, so the environment keeps precedence.
    """

    def get_field_value(
        self, field: FieldInfo, field_name: str
    ) -> tuple[Any, str, bool]:
        """Return ``(file text or None, field key, False)`` for one field."""
        names = _names(field, field_name)
        key = names[0]
        file_var = f"{key}{_SUFFIX}"
        path = _environ(file_var)
        if not path or not path.strip():
            return None, key, False
        direct = [n for n in names if (_environ(n) or "").strip()]
        if direct:
            logger.warning(
                "%s and %s are both set; using %s and ignoring the file.",
                direct[0],
                file_var,
                direct[0],
            )
            return None, key, False
        return read_secret_file(key, path.strip()), key, False

    def __call__(self) -> dict[str, Any]:
        """Collect the credential fields that name a file."""
        values: dict[str, Any] = {}
        for name, info in self.settings_cls.model_fields.items():
            if not _holds_secret(info.annotation):
                continue
            value, key, _ = self.get_field_value(info, name)
            if value is not None:
                values[key] = value
        return values


class FileSecretsMixin:
    """Give a ``BaseSettings`` class the ``<NAME>_FILE`` indirection.

    A plain mixin rather than an intermediate settings class: ``override_config``
    keys an override by every settings class in the MRO, and a shared base would
    make any two configs built on it collide.

    List it *before* the settings base::

        class SecurityConfig(FileSecretsMixin, AliasedSettings): ...
    """

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        """Insert :class:`SecretFileSource` right after the init arguments."""
        return (
            init_settings,
            SecretFileSource(settings_cls),
            env_settings,
            dotenv_settings,
            file_secret_settings,
        )


__all__ = [
    "MAX_SECRET_FILE_BYTES",
    "FileSecretsMixin",
    "SecretFileError",
    "SecretFileSource",
    "file_secret_variables",
    "read_secret_file",
]
