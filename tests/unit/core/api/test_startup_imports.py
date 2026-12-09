"""What a finished boot must not have imported.

A provider SDK is imported inside the branch that builds it. Startup used to
break that rule without anyone calling the SDK: the LLM preflight asks
``vllm_endpoints`` to normalise a URL, which imported ``vllm_provider``, which
imports ``openai_provider``, which imports the OpenAI SDK — on every boot,
whichever provider was configured. Measured: +150-180 ms, +850 modules,
+19 MB of resident memory in every worker process. Likewise ``sentry_sdk`` was
imported by ``init_sentry`` before it looked for a DSN.

The probes run in a fresh interpreter because ``sys.modules`` of the test
process is polluted by every earlier test.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[4]

#: Packages an ``ollama``-configured, DSN-less boot has no business loading.
FORBIDDEN = ("anthropic", "openai", "sentry_sdk")

_LIFESPAN_PROBE = """
import asyncio
import sys

from baselith.core.api.factory import create_app
from baselith.core.api.lifespan import lifespan

FORBIDDEN = {forbidden!r}
app = create_app()


async def main() -> None:
    async with lifespan(app):
        loaded = [m for m in FORBIDDEN if m in sys.modules]
        print("PROBE-RESULT " + ",".join(loaded))


asyncio.run(main())
"""


def _clean_env(tmp_path: Path) -> dict[str, str]:
    """An environment that selects Ollama and reaches no shared infrastructure."""
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(
            ("LLM_", "SENTRY_", "POSTGRES_", "CACHE_", "PROMETHEUS_", "AUTH_")
        )
    }
    env.update(
        {
            "PYTHONPATH": str(REPO_ROOT),
            "AUTH_REQUIRED": "false",
            "LLM_PROVIDER": "ollama",
            # The probe below must stay offline and quick: no database, no cache.
            "POSTGRES_ENABLED": "false",
            "CACHE_REDIS_URL": "",
            "TELEMETRY_ENABLED": "false",
            # Set (empty) rather than absent: the repo-root .env is loaded
            # without overriding what the environment already holds, so a
            # developer's own DSN cannot leak into the probe.
            "SENTRY_DSN": "",
            "PLUGIN_AUTO_LOAD": "false",
        }
    )
    return env


def _run(code: str, tmp_path: Path) -> str:
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env=_clean_env(tmp_path),
        timeout=110,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    return result.stdout


def test_boot_with_ollama_and_no_dsn_loads_no_provider_sdk(tmp_path: Path) -> None:
    """The whole startup path — preflight included — stays off the SDKs."""
    out = _run(_LIFESPAN_PROBE.format(forbidden=FORBIDDEN), tmp_path)

    (line,) = [ln for ln in out.splitlines() if ln.startswith("PROBE-RESULT ")]
    loaded = [name for name in line.removeprefix("PROBE-RESULT ").split(",") if name]
    assert not loaded, (
        f"startup imported {loaded}; a provider SDK belongs inside the branch "
        "that builds it, and sentry_sdk inside init_sentry's DSN branch"
    )


@pytest.mark.parametrize(
    "call",
    [
        "split_endpoints('http://gpu:8000, http://gpu:8001/v1/')",
        "vllm_endpoints(SimpleNamespace(vllm_endpoints='http://gpu:8000', "
        "vllm_api_base='http://other:8000', provider='ollama', api_base=None))",
        "vllm_targets(SimpleNamespace(provider='ollama', model='llama3.2', "
        "fallback_chain='', vllm_endpoints='http://gpu:8000', "
        "vllm_api_base=None, api_base=None))",
    ],
)
def test_resolving_vllm_endpoints_does_not_import_the_openai_sdk(
    call: str, tmp_path: Path
) -> None:
    """Resolving a vLLM URL is string work; it needs no provider."""
    out = _run(
        "import sys\n"
        "from types import SimpleNamespace\n"
        "from baselith.core.services.llm._vllm_preflight import vllm_targets\n"
        "from baselith.core.services.llm.vllm_endpoints import "
        "split_endpoints, vllm_endpoints\n"
        f"{call}\n"
        "print('openai' in sys.modules)\n",
        tmp_path,
    )

    assert out.strip().splitlines()[-1] == "False"


def test_url_helper_is_still_importable_from_the_provider() -> None:
    """The public path survives the move: the provider re-exports the helper."""
    from baselith.core.services.llm import _vllm_url
    from baselith.core.services.llm.providers import vllm_provider

    assert vllm_provider.normalize_vllm_base_url is _vllm_url.normalize_vllm_base_url
    assert vllm_provider.VLLM_NO_KEY == _vllm_url.VLLM_NO_KEY
