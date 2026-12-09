"""Shared plumbing for the measurement harness: the clean environment a probe
runs under, the subprocess helper that runs it, and RSS.

Every probe runs in a **fresh interpreter in a scratch working directory** with
a scrubbed environment. That is what makes a count reproducible: the developer's
own ``.env``, ``~/.baselith`` state, provider keys and ``BASELITH_*`` switches
would otherwise decide what is measured.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]

#: Point a probe at another checkout of the code under test (for a before/after
#: comparison against a pristine copy). The harness itself always comes from
#: ``REPO_ROOT``; only ``baselith`` is resolved from this tree.
TREE_ENV = "BENCH_TREE"

#: Third-party packages that are expensive to import and that a deployment
#: should only load when it uses them. ``after the lifespan`` is when we look:
#: this is the set an operator pays for in RSS and in cold start.
HEAVY_SDKS: tuple[str, ...] = (
    "openai",
    "anthropic",
    "torch",
    "transformers",
    "sentry_sdk",
    "playwright",
    "tiktoken",
    "qdrant_client",
    "grpc",
    "boto3",
    "google",
    "numpy",
    "opentelemetry",
)

#: The subset no deployment on a different default provider may ever load.
FORBIDDEN_PROVIDER_SDKS: tuple[str, ...] = (
    "openai",
    "anthropic",
    "torch",
    "transformers",
    "playwright",
)

# Throwaway values the harness configures itself; neither is a credential.
# (They avoid the ``key-`` + 32 hex shape, which secret scanners read as a
# Mailgun key.)
API_KEY = "bench-user-0123456789abcdef0123456789abcdef"
ADMIN_API_KEY = "bench-admin-0123456789abcdef0123456789abcdef"

#: Variables forwarded from the parent: enough for the interpreter and its
#: shared libraries to be found, nothing that configures BaselithCore.
_PASSTHROUGH = (
    "PATH",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TMPDIR",
    "SYSTEMROOT",
    "VIRTUAL_ENV",
    "CONDA_PREFIX",
    "DYLD_LIBRARY_PATH",
    "LD_LIBRARY_PATH",
)

_PLUGINS_YAML = """\
api_routers:
  enabled: true
browser_agent:
  enabled: false
marketplace:
  enabled: false
"""


def base_environment(
    workdir: Path, extra: Mapping[str, str] | None = None
) -> dict[str, str]:
    """The scrubbed environment every probe starts from.

    Infra is off: no Postgres, an empty Redis URL, no telemetry, no Sentry, no
    quota store. ``extra`` is applied last and wins.
    """
    env = {k: os.environ[k] for k in _PASSTHROUGH if k in os.environ}
    env.update(
        {
            "HOME": str(workdir),
            "PYTHONPATH": os.pathsep.join(
                dict.fromkeys(
                    [os.environ.get(TREE_ENV) or str(REPO_ROOT), str(REPO_ROOT)]
                )
            ),
            "PYTHONHASHSEED": "0",
            "PYTHONIOENCODING": "utf-8",
            "PYTHONUNBUFFERED": "1",
            "APP_ENV": "development",
            "SECRET_KEY": "bench-secret-" + "x" * 64,
            "POSTGRES_ENABLED": "false",
            "CACHE_REDIS_URL": "",
            "QUEUE_REDIS_URL": "",
            "CACHE_BACKEND": "memory",
            "TELEMETRY_ENABLED": "false",
            "SENTRY_DSN": "",
            "QUOTAS_ENABLED": "false",
            "AUTH_REQUIRED": "true",
            "API_KEYS_USER": API_KEY,
            "API_KEYS_ADMIN": ADMIN_API_KEY,
            "ALLOW_ORIGINS": "https://app.example.test",
            "TRUSTED_HOSTS": "testserver,localhost,127.0.0.1",
            "BASELITH_SKIP_INTEGRITY_CHECK": "true",
            "LLM_PROVIDER": "ollama",
            "LLM_MODEL": "bench-model",
            "LLM_OLLAMA_API_BASE": "http://127.0.0.1:9",
            "LLM_FALLBACK_CHAIN": "",
            "LOG_DIR": str(workdir / "logs"),
            "BASELITH_LOG_DIR": str(workdir / "logs"),
            "PROMETHEUS_MULTIPROC_DIR": "",
        }
    )
    env.update(extra or {})
    return env


@contextmanager
def workdir() -> Iterator[Path]:
    """A scratch cwd holding the ``configs/plugins.yaml`` the app reads."""
    with tempfile.TemporaryDirectory(prefix="baselith-bench-") as raw:
        root = Path(raw)
        (root / "configs").mkdir()
        (root / "configs" / "plugins.yaml").write_text(_PLUGINS_YAML, encoding="utf-8")
        (root / "logs").mkdir()
        yield root


def run_python(
    args: Sequence[str],
    *,
    cwd: Path,
    env: Mapping[str, str],
    timeout: float = 180.0,
) -> subprocess.CompletedProcess[str]:
    """Run ``python <args>`` with exactly ``env`` (nothing inherited)."""
    return subprocess.run(
        [sys.executable, *args],
        cwd=cwd,
        env=dict(env),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def run_probe(
    module: str,
    args: Sequence[str] = (),
    *,
    extra_env: Mapping[str, str] | None = None,
    timeout: float = 180.0,
) -> dict[str, Any]:
    """Run ``python -m <module> --child <args>`` and return the JSON it wrote.

    The child writes its result to the file named by ``BENCH_RESULT`` rather than
    to stdout: stdout belongs to the application's log stream.

    Raises:
        RuntimeError: The child failed or wrote no result; the message carries
            the tail of its stderr.
    """
    with workdir() as cwd:
        result_path = cwd / "result.json"
        env = base_environment(cwd, extra_env)
        env["BENCH_RESULT"] = str(result_path)
        proc = run_python(
            ["-m", module, "--child", *args], cwd=cwd, env=env, timeout=timeout
        )
        if proc.returncode != 0 or not result_path.is_file():
            tail = (proc.stderr or proc.stdout)[-1500:]
            raise RuntimeError(f"probe {module} failed (rc={proc.returncode}):\n{tail}")
        data: dict[str, Any] = json.loads(result_path.read_text(encoding="utf-8"))
        return data


def fetch_json(host: str, port: int, path: str, *, timeout: float = 5.0) -> Any:
    """GET ``path`` from ``host:port`` over plain HTTP and parse the JSON body.

    ``http.client`` speaks to one host and port and nothing else (no ``file:``
    or redirect handling), which is all the stub's ``/_stats`` needs.
    """
    import http.client

    connection = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        connection.request("GET", path)
        return json.loads(connection.getresponse().read())
    finally:
        connection.close()


def write_result(payload: Mapping[str, Any]) -> None:
    """Child side of :func:`run_probe`: hand the result to the parent."""
    path = os.environ.get("BENCH_RESULT")
    text = json.dumps(payload, sort_keys=True)
    if path:
        Path(path).write_text(text, encoding="utf-8")
    else:
        print(text)


def rss_mb() -> float:
    """Resident set size of this process in MiB (0.0 when it cannot be read)."""
    try:
        import psutil  # optional; not a declared dependency

        return float(psutil.Process().memory_info().rss) / 2**20
    except ImportError:
        pass
    try:  # Linux
        with open("/proc/self/statm", encoding="ascii") as handle:
            pages = int(handle.read().split()[1])
        return pages * os.sysconf("SC_PAGE_SIZE") / 2**20
    except (OSError, ValueError, IndexError):
        pass
    try:  # macOS / BSD: `ps` reports KiB
        out = subprocess.run(
            ["ps", "-o", "rss=", "-p", str(os.getpid())],  # noqa: S607
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        ).stdout.strip()
        return int(out) / 1024 if out else 0.0
    except (OSError, ValueError, subprocess.SubprocessError):
        return 0.0


def loaded(names: Sequence[str]) -> list[str]:
    """Which of the top-level packages ``names`` are in ``sys.modules`` now."""
    return [name for name in names if name in sys.modules]
