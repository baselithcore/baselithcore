"""``sentry_sdk`` is imported only when a DSN asks for it.

``import sentry_sdk`` at module scope cost ~36 ms and ~9 MB in every process of
a deployment that does not use Sentry: ``init_sentry`` imported the SDK before
it looked for a DSN.
"""

from __future__ import annotations

import subprocess
import sys
import types
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import SecretStr

from baselith.core.observability import sentry

REPO_ROOT = Path(__file__).resolve().parents[4]


def _probe(code: str) -> str:
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
        timeout=110,
        check=True,
    )
    return result.stdout.strip().splitlines()[-1]


def test_importing_the_module_does_not_import_the_sdk() -> None:
    assert (
        _probe(
            "import sys\n"
            "import baselith.core.observability.sentry\n"
            "print('sentry_sdk' in sys.modules)"
        )
        == "False"
    )


def test_no_dsn_never_imports_the_sdk() -> None:
    assert (
        _probe(
            "import sys\n"
            "from baselith.core.observability.sentry import init_sentry\n"
            "init_sentry()\n"
            "print('sentry_sdk' in sys.modules)"
        )
        == "False"
    )


def test_a_dsn_initialises_the_sdk_with_the_scrubber(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: dict[str, Any] = {}
    fake = types.ModuleType("sentry_sdk")
    fake.init = lambda **kwargs: calls.update(kwargs)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "sentry_sdk", fake)
    monkeypatch.setattr(
        sentry,
        "get_app_config",
        lambda: SimpleNamespace(
            sentry_dsn=SecretStr("https://k@example.invalid/1"),
            sentry_traces_sample_rate=0.25,
            sentry_profiles_sample_rate=0.0,
        ),
    )

    sentry.init_sentry()

    assert calls["dsn"] == "https://k@example.invalid/1"
    assert calls["before_send"] is sentry._before_send
    assert calls["send_default_pii"] is False
    assert calls["traces_sample_rate"] == 0.25


def test_a_dsn_without_the_sdk_warns_instead_of_raising(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, "sentry_sdk", None)  # import raises ImportError
    monkeypatch.setattr(
        sentry,
        "get_app_config",
        lambda: SimpleNamespace(sentry_dsn=SecretStr("https://k@example.invalid/1")),
    )
    warned: list[str] = []
    monkeypatch.setattr(
        sentry.logger, "warning", lambda msg, *a, **k: warned.append(msg)
    )

    sentry.init_sentry()

    assert any("sentry-sdk" in line for line in warned)
