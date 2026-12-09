"""The environment a child process is started with: an allowlist, never a copy.

The parent's environment carries every ``.env`` secret (the signing key, the
database password, LLM provider keys, cloud credentials); the settings loader
exports them to ``os.environ``. A child that runs third-party code, a stdio MCP
server, a skill script, a cloned plugin's build backend, must not inherit them.

:func:`scrubbed_env` builds the child's environment from the names that are
listed and nothing else. The base list is the small set any process needs to
start and to format text (``PATH``, ``HOME``, the locale, the temp directory,
the Windows system variables). A caller adds exactly what its child needs:

* :data:`PYTHON_IO_ENV` the interpreter's output-encoding switches;
* :data:`PACKAGE_INSTALL_ENV` what ``git`` and ``pip`` need to reach a registry
  through a proxy and a private CA, and to find a compiler.

Names are compared upper-cased, so ``https_proxy`` matches ``HTTPS_PROXY``; the
value keeps the key's own spelling. Nothing here pins ``PATH``: a caller that
must (the MCP stdio spawner) does so on the result.
"""

from __future__ import annotations

import os
from collections.abc import Iterable, Mapping

#: Names every child gets: enough to start, find its tools and format text.
BASE_ENV_EXACT = frozenset(
    {
        "PATH", "HOME", "USER", "LOGNAME", "LANG", "LANGUAGE", "TMPDIR", "TEMP",
        "TMP", "TZ", "TERM",
        # Windows: a process without these cannot start or find DLLs.
        "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "USERPROFILE", "APPDATA",
        "LOCALAPPDATA",
    }
)  # fmt: skip
BASE_ENV_PREFIXES = ("LC_",)

#: Interpreter switches that change output encoding or buffering, not what runs.
PYTHON_IO_ENV: tuple[str, ...] = (
    "PYTHONUNBUFFERED",
    "PYTHONUTF8",
    "PYTHONIOENCODING",
    "PYTHONDONTWRITEBYTECODE",
    "PYTHONHASHSEED",
)

#: What ``git clone`` and ``pip install`` need to work behind a corporate
#: network: proxy and CA settings, pip's own ``PIP_*`` configuration (index
#: URLs, certificates, trusted hosts), the toolchain a source build looks for.
#: A trailing ``*`` is a prefix. These are configuration the operator set for
#: these very tools; the secrets of the application are not among them.
PACKAGE_INSTALL_ENV: tuple[str, ...] = (
    *PYTHON_IO_ENV,
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "FTP_PROXY",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE",
    "GIT_SSL_CAINFO", "GIT_SSL_CAPATH", "GIT_SSL_CERT", "GIT_SSL_KEY",
    "GIT_ASKPASS", "GIT_TERMINAL_PROMPT", "GIT_CONFIG_*",
    "PIP_*",
    "CC", "CXX", "CFLAGS", "CXXFLAGS", "CPPFLAGS", "LDFLAGS", "ARCHFLAGS",
    "MACOSX_DEPLOYMENT_TARGET", "SDKROOT", "DEVELOPER_DIR", "SOURCE_DATE_EPOCH",
    "CARGO_HOME", "RUSTUP_HOME",
    # Windows toolchains and installers.
    "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMDATA", "SYSTEMDRIVE",
    "PROCESSOR_ARCHITECTURE", "NUMBER_OF_PROCESSORS", "HOMEDRIVE", "HOMEPATH",
    "INCLUDE", "LIB", "LIBPATH", "VCINSTALLDIR", "VSINSTALLDIR",
)  # fmt: skip


def _matches(name: str, patterns: tuple[str, ...]) -> bool:
    return any(
        name.startswith(p[:-1]) if p.endswith("*") else name == p for p in patterns
    )


def scrubbed_env(
    allow: Iterable[str] = (), *, source: Mapping[str, str] | None = None
) -> dict[str, str]:
    """The allowlisted part of an environment, as a new dict.

    Args:
        allow: Names to pass through in addition to the base list: an exact
            name, or a prefix with a trailing ``*`` (``"PIP_*"``). Compared
            case-insensitively.
        source: The environment to filter; the process environment by default.

    Returns:
        A fresh mapping holding only the base names, the names matching
        ``allow`` and their values.
    """
    patterns = tuple(item.upper() for item in allow)
    environ = os.environ if source is None else source
    env: dict[str, str] = {}
    for key, value in environ.items():
        name = key.upper()
        if (
            name in BASE_ENV_EXACT
            or name.startswith(BASE_ENV_PREFIXES)
            or _matches(name, patterns)
        ):
            env[key] = value
    return env


__all__ = [
    "BASE_ENV_EXACT",
    "BASE_ENV_PREFIXES",
    "PACKAGE_INSTALL_ENV",
    "PYTHON_IO_ENV",
    "scrubbed_env",
]
