"""What importing an entry point costs, in modules.

Run from the repository root::

    python -m benchmarks.imports                 # the four entry points, JSON
    python -m benchmarks.imports "import baselith.core.agent"
    python -X importtime -c "import baselith.core.api.factory" 2> imports.log

Each statement runs in a fresh interpreter under the scrubbed environment of
:mod:`benchmarks._env`. A count is ``len(sys.modules)`` after the statement
**minus the bare interpreter's**, so it does not move with the interpreter's own
site initialisation (editable-install hooks, ``.pth`` files) and means the same
thing on a laptop and on a CI runner. Wall time is deliberately absent: it is the
module count that is deterministic, and it is what the cold start is made of.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

if not __package__:  # run by path: `python benchmarks/imports.py`
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from benchmarks._env import HEAVY_SDKS, base_environment, run_python, workdir

#: The entry points whose import cost the budget tracks.
ENTRY_POINTS: Mapping[str, str] = {
    "factory": "import baselith.core.api.factory",
    "cli": "import baselith.core.cli.__main__",
    "worker": "import baselith.core.task_queue.worker",
    "config": "import baselith.core.config",
}

_PROBE = (
    "import sys\n{statement}\n"
    "print(json.dumps({{'modules': len(sys.modules), "
    "'heavy': [m for m in {heavy!r} if m in sys.modules]}}))\n"
)


def _run(code: str, extra_env: Mapping[str, str] | None) -> dict[str, object]:
    with workdir() as cwd:
        env = base_environment(cwd, extra_env)
        proc = run_python(["-c", "import json\n" + code], cwd=cwd, env=env, timeout=120)
    lines = proc.stdout.strip().splitlines()
    if proc.returncode != 0 or not lines:
        raise RuntimeError(
            f"import probe failed:\n{(proc.stderr or proc.stdout)[-800:]}"
        )
    result: dict[str, object] = json.loads(lines[-1])
    return result


def measure_imports(
    statements: Mapping[str, str] | None = None,
    *,
    extra_env: Mapping[str, str] | None = None,
) -> dict[str, dict[str, object]]:
    """``{name: {"modules": n_above_bare, "heavy": [sdk, ...]}}`` for each statement."""
    statements = dict(statements or ENTRY_POINTS)
    bare = _run(
        "import sys\nprint(json.dumps({'modules': len(sys.modules), 'heavy': []}))",
        extra_env,
    )
    floor = int(str(bare["modules"]))

    def one(item: tuple[str, str]) -> tuple[str, dict[str, object]]:
        name, statement = item
        got = _run(_PROBE.format(statement=statement, heavy=HEAVY_SDKS), extra_env)
        return name, {
            "modules": int(str(got["modules"])) - floor,
            "heavy": got["heavy"],
        }

    with ThreadPoolExecutor(max_workers=min(4, len(statements))) as pool:
        return dict(pool.map(one, statements.items()))


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "statements",
        nargs="*",
        help="Python statements to measure (default: the four entry points)",
    )
    args = parser.parse_args(argv)
    statements = {s: s for s in args.statements} if args.statements else None
    print(json.dumps(measure_imports(statements), indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
