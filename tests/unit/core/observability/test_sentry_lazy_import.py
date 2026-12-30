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


def _init_with(
    monkeypatch: pytest.MonkeyPatch, version: str, profiles: float = 0.0
) -> dict[str, Any]:
    """The options ``init_sentry`` hands to an SDK of ``version``."""
    calls: dict[str, Any] = {}
    fake = types.ModuleType("sentry_sdk")
    fake.VERSION = version  # type: ignore[attr-defined]
    fake.init = lambda **kwargs: calls.update(kwargs)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "sentry_sdk", fake)
    monkeypatch.setattr(
        sentry,
        "get_app_config",
        lambda: SimpleNamespace(
            sentry_dsn=SecretStr("https://k@example.invalid/1"),
            sentry_traces_sample_rate=0.25,
            sentry_profiles_sample_rate=profiles,
        ),
    )

    sentry.init_sentry()
    return calls


@pytest.mark.parametrize("version", ["2.0.0", "2.66.1", "3.1.0"])
def test_a_dsn_initialises_the_sdk_with_the_scrubber(
    monkeypatch: pytest.MonkeyPatch, version: str
) -> None:
    calls = _init_with(monkeypatch, version)

    assert calls["dsn"] == "https://k@example.invalid/1"
    assert calls["before_send"] is sentry._before_send
    assert calls["traces_sample_rate"] == 0.25


def test_sentry_2_gets_the_options_it_knows(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _init_with(monkeypatch, "2.66.1", profiles=0.5)

    assert calls["send_default_pii"] is False
    assert calls["profiles_sample_rate"] == 0.5
    assert "data_collection" not in calls


def test_sentry_3_gets_the_same_privacy_in_its_own_words(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _init_with(monkeypatch, "3.1.0", profiles=0.5)

    assert "send_default_pii" not in calls
    assert "profiles_sample_rate" not in calls
    assert calls["data_collection"]["user_info"] is False
    assert calls["data_collection"]["gen_ai"] == {"inputs": False, "outputs": False}
    assert calls["profile_session_sample_rate"] == 0.5
    assert calls["profile_lifecycle"] == "trace"


def test_the_installed_sdk_accepts_the_options() -> None:
    """The real ``init``: an option it does not know leaves error tracking off."""
    assert (
        _probe(
            "import os\n"
            "os.environ['SENTRY_DSN'] = 'https://k@example.invalid/1'\n"
            "os.environ['SENTRY_PROFILES_SAMPLE_RATE'] = '0.5'\n"
            "from baselith.core.observability.sentry import init_sentry\n"
            "init_sentry()\n"
            "import sentry_sdk\n"
            "print(sentry_sdk.get_client().is_active())"
        )
        == "True"
    )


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
