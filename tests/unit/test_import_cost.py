"""Import budgets: what touching one name is allowed to cost.

A package whose ``__init__`` imports every submodule makes the cost of any of
its names the cost of all of them. That is how ``from baselith.core.plugins.result
import SkillResult`` — four Pydantic fields — came to load 955 modules, and
how ``from baselith.core.agent import Agent`` came to load 3 209, including the
anthropic and openai SDKs whether or not either provider was configured.
:pep:`562` lazy resolution in :mod:`baselith.core._lazy` fixed both.

Nothing stops the next eager import from putting it back, and nobody notices
an import that got slower. These budgets are that alarm.

Module counts, not seconds: a count is the same on a laptop and on a CI
runner, while wall time is not. The budgets carry headroom so ordinary growth
does not flap them, and they are a **ratchet** — tighten one when the number
drops, never raise one to make a red test green. A jump past a budget means a
module-scope import landed somewhere it should have been deferred.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]

#: Packages no ordinary import path may pull in. The LLM SDKs are the ones
#: that mattered: 0.38 s and ~1 800 modules to import four provider clients so
#: that exactly one could be constructed.
FORBIDDEN = ("anthropic", "openai", "torch", "transformers", "playwright")

#: ``statement -> (module budget, measured at the time of writing)``.
BUDGETS: dict[str, tuple[int, int]] = {
    "import baselith": (150, 79),
    "from baselith.core.plugins import SkillResult": (350, 226),
    "from baselith.core.orchestration import AutonomyPolicy": (200, 95),
    "from baselith.core.agent import Agent": (1500, 1107),
    # The vector store's only use of the optimization package. An eager
    # ``__init__`` made this 870 modules: the prompt compiler, the evaluation
    # package and the guardrail pattern tables rode along with a Redis cache.
    "from baselith.core.optimization.caching import RedisCache": (750, 646),
    # The four things a process is *started as*. Budgets carry ~15% headroom
    # over what was measured on 2026-12-09; the exact, zero-headroom counts live
    # in benchmarks/baseline.json (scripts/check_bench_budget.py).
    "import baselith.core.api.factory": (1700, 1480),  # every API worker
    "import baselith.core.cli.__main__": (650, 565),  # every `baselith ...`
    "import baselith.core.task_queue": (580, 502),  # what producers import
    "import baselith.core.task_queue.worker": (1140, 990),  # every RQ worker
    "import baselith.core.config": (400, 349),  # what everything imports first
}


def _measure(statement: str) -> tuple[int, list[str]]:
    """Run ``statement`` in a fresh interpreter; return modules and forbidden hits."""
    probe = (
        f"import sys\n{statement}\n"
        f"print(len(sys.modules))\n"
        f"print(' '.join(m for m in {FORBIDDEN!r} if m in sys.modules))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
        timeout=120,
        check=True,
    )
    count, forbidden = result.stdout.splitlines()[:2]
    return int(count), forbidden.split()


@pytest.mark.parametrize("statement", sorted(BUDGETS))
def test_import_stays_within_budget(statement: str) -> None:
    """One name must not cost the whole package."""
    budget, measured_at_writing = BUDGETS[statement]

    count, _ = _measure(statement)

    assert count <= budget, (
        f"`{statement}` now imports {count} modules, over its budget of "
        f"{budget} (it was {measured_at_writing} when the budget was set). "
        "Something gained a module-scope import that belongs inside the "
        "function or branch that needs it."
    )


@pytest.mark.parametrize("statement", sorted(BUDGETS))
def test_no_provider_sdk_is_imported(statement: str) -> None:
    """Configuring one provider must not cost importing all of them."""
    _, forbidden = _measure(statement)

    assert not forbidden, (
        f"`{statement}` imported {', '.join(forbidden)}. A provider SDK is "
        "imported inside the branch of baselith.core.services.llm.provider_factory "
        "that builds it, never at module scope."
    )


def test_importing_the_facade_touches_no_engine() -> None:
    """``import baselith`` resolves nothing; the first attribute read does."""
    probe = (
        "import sys, baselith\n"
        "print(sorted(m for m in sys.modules "
        "if m.startswith('core.') and m != 'baselith.core._version'))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
        timeout=120,
        check=True,
    )

    assert result.stdout.strip() == "[]"


def test_opt_in_logging_modules_load_on_first_use() -> None:
    """A log sink and OTLP log export are opt-in: their modules load when used.

    Both were once imported by the package itself, which put them (plus the
    correlation module, now folded into ``_processors``) on every entry point
    and every started app for features a default deployment never turns on.
    ``benchmarks/baseline.json`` counts them exactly, but only at push time.
    """
    pkg = "baselith.core.observability"
    probe = (
        "import sys\n"
        f"import {pkg}.logging as pipeline\n"
        f"import {pkg}.otel_logs\n"
        f"opt_in = ('{pkg}.logging._sinks', '{pkg}.otel_log_records')\n"
        "print([m for m in opt_in if m in sys.modules])\n"
        "pipeline.log_sinks()\n"
        "print(opt_in[0] in sys.modules)\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
        timeout=120,
        check=True,
    )

    assert result.stdout.splitlines() == ["[]", "True"]


# --------------------------------------------------------------------------
# A started app, not just an import: the lifespan loads things too.
# --------------------------------------------------------------------------

#: Provider SDKs no deployment whose default provider is Ollama may hold after
#: startup. ``numpy``, ``opentelemetry`` and friends are not here: they are heavy
#: but not provider-specific; ``benchmarks/baseline.json`` ratchets those.
FORBIDDEN_AFTER_LIFESPAN = (
    "openai",
    "anthropic",
    "torch",
    "transformers",
    "playwright",
)


def _started_app(**extra_env: str) -> dict[str, object]:
    """Boot the app in a fresh interpreter, infra off, default provider Ollama."""
    from benchmarks.startup import measure

    return measure("ollama", extra_env=extra_env)


def test_an_ollama_deployment_loads_no_other_provider_sdk_at_startup() -> None:
    """The lifespan (preflight, plugin init, runtime services) is an import path too.

    The module-scope budgets above passed while ``LLM preflight`` imported the
    vLLM provider, which imported ``openai``: 856 modules and ~100 MB on every
    boot of a deployment that has never heard of OpenAI. Boot the real app
    (``POSTGRES_ENABLED=false``, no Redis, ``APP_ENV=development``) and look at
    what is in memory when it reports ready.
    """
    result = _started_app()

    held = [m for m in FORBIDDEN_AFTER_LIFESPAN if m in result["heavy_loaded"]]  # type: ignore[operator]
    assert not held, (
        f"an Ollama deployment holds {held} after the lifespan "
        f"({result['modules_at_ready']} modules, {result['rss_mb']} MiB). A provider "
        "SDK is imported inside the branch that builds it; find who imported it with "
        "`python -X importtime` or benchmarks/startup.py."
    )


def test_configuring_sentry_does_not_pull_in_provider_sdks() -> None:
    """Error tracking must not decide which model providers are loaded."""
    result = _started_app(SENTRY_DSN="https://key@o0.ingest.sentry.io/1")

    held = [m for m in FORBIDDEN_AFTER_LIFESPAN if m in result["heavy_loaded"]]  # type: ignore[operator]
    assert not held, f"SENTRY_DSN set on an Ollama deployment loaded {held}"


def test_blind_selection_loads_on_first_use_not_with_the_evaluation_package() -> None:
    """The app imports the evaluation package at startup; it judges nothing then.

    Blind selection brings the prompt catalog and the typed-generation stack
    (49 modules when it was imported by the package itself), which a process
    that only samples flows never needs.
    """
    module = "baselith.core.evaluation.blind_selection"
    probe = (
        "import sys\n"
        "import baselith.core.evaluation as evaluation\n"
        f"print({module!r} in sys.modules)\n"
        "evaluation.select_blind, evaluation.BlindChoice, evaluation.DecidedBy\n"
        f"print({module!r} in sys.modules)\n"
        "print('select_blind' in dir(evaluation))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
        timeout=120,
        check=True,
    )

    assert result.stdout.split() == ["False", "True", "True"]
