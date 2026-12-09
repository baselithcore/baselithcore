"""The image's ``CMD`` is a shell script; run it against a stand-in ``uvicorn``.

The ``CMD`` builds uvicorn's argument list from environment variables, so a
mistake in it shows up only in a container that was built and started with a
particular variable set. Here the script itself is executed (``sh -c``, exactly
as the image does) with a ``uvicorn`` on ``PATH`` that prints what it was given,
so each variable's effect on the real command line is asserted.

The Dockerfile is parsed the way its own parser does: backslash-newline joins
the physical lines into one instruction before the JSON array is read.
"""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
DOCKERFILE = REPO_ROOT / "Dockerfile"

#: The image's ``sh`` is dash; use it when the host has it, the host ``sh``
#: (a POSIX-mode shell too) otherwise.
SHELL = "/bin/dash" if Path("/bin/dash").exists() else "/bin/sh"

#: The argument list the image produced before the opt-in knobs existed.
BASELINE = [
    "backend:app",
    "--host",
    "0.0.0.0",
    "--port",
    "8000",
    "--workers",
    "1",
    "--proxy-headers",
    "--no-server-header",
    "--forwarded-allow-ips",
    "127.0.0.1",
    "--timeout-graceful-shutdown",
    "30",
    "--timeout-keep-alive",
    "75",
    "--ws-max-size",
    "1048576",
]


def _cmd_script() -> str:
    """The ``sh -c`` script of the image's final ``CMD``."""
    text = DOCKERFILE.read_text(encoding="utf-8")
    joined = re.sub(r"\\\r?\n[ \t]*", "", text)
    instruction = [ln for ln in joined.splitlines() if ln.startswith("CMD [")][-1]
    argv = json.loads(instruction.removeprefix("CMD "))
    assert argv[:2] == ["sh", "-c"], argv[:2]
    return str(argv[2])


@pytest.fixture
def run_cmd(tmp_path: Path):
    """Run the CMD with *env* added; return ``(uvicorn argv, stderr)``."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub = bin_dir / "uvicorn"
    stub.write_text('#!/bin/sh\nfor a in "$@"; do echo "$a"; done\n')
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC)

    def _run(**env: str) -> tuple[list[str], str]:
        clean = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("UVICORN_", "PROMETHEUS_"))
            and k
            not in {
                "WEB_CONCURRENCY",
                "HOST",
                "PORT",
                "FORWARDED_ALLOW_IPS",
                "GRACEFUL_SHUTDOWN_TIMEOUT",
            }
        }
        clean["PATH"] = f"{bin_dir}{os.pathsep}{clean.get('PATH', '/usr/bin:/bin')}"
        result = subprocess.run(
            [SHELL, "-c", _cmd_script()],
            capture_output=True,
            text=True,
            env={**clean, **env},
            timeout=30,
        )
        assert result.returncode == 0, result.stderr
        return result.stdout.split(), result.stderr

    return _run


def test_with_nothing_set_the_command_line_is_the_historical_one(run_cmd) -> None:
    argv, stderr = run_cmd()

    assert argv == BASELINE
    assert stderr == ""


def test_limit_concurrency_still_passes_through(run_cmd) -> None:
    argv, _ = run_cmd(UVICORN_LIMIT_CONCURRENCY="200")

    assert argv == [*BASELINE, "--limit-concurrency", "200"]


def test_recycling_with_several_workers(run_cmd) -> None:
    argv, stderr = run_cmd(
        WEB_CONCURRENCY="4",
        UVICORN_LIMIT_MAX_REQUESTS="5000",
        UVICORN_LIMIT_MAX_REQUESTS_JITTER="500",
    )

    expected = [*BASELINE]
    expected[expected.index("--workers") + 1] = "4"
    assert argv == [
        *expected,
        "--limit-max-requests",
        "5000",
        "--limit-max-requests-jitter",
        "500",
    ]
    assert stderr == ""


def test_recycling_without_jitter(run_cmd) -> None:
    argv, _ = run_cmd(WEB_CONCURRENCY="2", UVICORN_LIMIT_MAX_REQUESTS="100")

    assert argv[-2:] == ["--limit-max-requests", "100"]
    assert "--limit-max-requests-jitter" not in argv


@pytest.mark.parametrize(
    "workers", [{}, {"WEB_CONCURRENCY": "1"}, {"WEB_CONCURRENCY": "x"}]
)
def test_a_single_worker_never_gets_a_request_limit(run_cmd, workers) -> None:
    """One worker has no supervisor: the limit would end the container."""
    argv, stderr = run_cmd(UVICORN_LIMIT_MAX_REQUESTS="100", **workers)

    assert "--limit-max-requests" not in argv
    assert "ignored" in stderr and "WEB_CONCURRENCY" in stderr


@pytest.mark.parametrize("raw", ["abc", "-5", "1.5", "0"])
def test_a_malformed_limit_is_ignored_not_passed_to_uvicorn(run_cmd, raw) -> None:
    argv, stderr = run_cmd(WEB_CONCURRENCY="4", UVICORN_LIMIT_MAX_REQUESTS=raw)

    assert "--limit-max-requests" not in argv
    assert "not a positive integer" in stderr


def test_a_malformed_jitter_keeps_the_limit(run_cmd) -> None:
    argv, _ = run_cmd(
        WEB_CONCURRENCY="3",
        UVICORN_LIMIT_MAX_REQUESTS="100",
        UVICORN_LIMIT_MAX_REQUESTS_JITTER="lots",
    )

    assert argv[-2:] == ["--limit-max-requests", "100"]


@pytest.mark.parametrize("raw", ["false", "FALSE", "False", "0", "no", "Off", "off"])
def test_access_log_can_be_switched_off(run_cmd, raw) -> None:
    argv, _ = run_cmd(UVICORN_ACCESS_LOG=raw)

    assert argv == [*BASELINE, "--no-access-log"]


@pytest.mark.parametrize("raw", ["true", "1", "yes", ""])
def test_access_log_stays_on_otherwise(run_cmd, raw) -> None:
    argv, _ = run_cmd(UVICORN_ACCESS_LOG=raw)

    assert argv == BASELINE


def test_the_multiprocess_directory_is_created_and_emptied(
    run_cmd, tmp_path: Path
) -> None:
    target = tmp_path / "fresh" / "prometheus"

    run_cmd(PROMETHEUS_MULTIPROC_DIR=str(target))
    assert target.is_dir()

    (target / "counter_7.db").write_text("stale")
    (target / "keep.txt").write_text("not a metric file")
    run_cmd(PROMETHEUS_MULTIPROC_DIR=str(target))

    assert sorted(p.name for p in target.iterdir()) == ["keep.txt"]


def test_the_python_entry_points_read_the_same_variables() -> None:
    """``backend.py`` and ``baselith run`` must honour what the image does."""
    from baselith.core.api import server_options

    script = _cmd_script()
    for name in (
        server_options.LIMIT_MAX_REQUESTS_ENV,
        server_options.LIMIT_MAX_REQUESTS_JITTER_ENV,
        server_options.ACCESS_LOG_ENV,
    ):
        assert name in script, f"the image CMD does not read {name}"
