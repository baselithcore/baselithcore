"""The bench-budget ratchet (scripts/check_bench_budget.py).

The gate exists to answer one question - did a change make the code cost more? -
in units that do not move with the machine. These tests pin the properties that
make it a ratchet and not a number that follows the code around: growth fails,
shrinkage is reported, and nothing can raise a budget except a hand edit.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from scripts import check_bench_budget as gate

REPO_ROOT = Path(__file__).resolve().parents[2]

BASELINE: dict[str, gate.Metric] = {
    "imports.factory.modules": 1400,
    "imports.factory.heavy": "numpy",
    "http.authed.status": 200,
    "http.authed.redis_round_trips": 2,
    "http.authed.log_records": 0,
    "startup.heavy_loaded": "numpy,openai,sentry_sdk",
}


def _measured(**overrides: gate.Metric) -> dict[str, gate.Metric]:
    metrics = dict(BASELINE)
    metrics.update({k.replace("__", "."): v for k, v in overrides.items()})
    return metrics


class TestCompare:
    def test_an_unchanged_tree_is_ok(self) -> None:
        verdict = gate.compare(BASELINE, dict(BASELINE))

        assert verdict.ok and not verdict.improvements

    def test_a_count_over_its_baseline_fails(self) -> None:
        verdict = gate.compare(
            BASELINE, {**BASELINE, "http.authed.redis_round_trips": 3}
        )

        assert not verdict.ok
        assert any(
            "redis_round_trips: 3, over its baseline of 2" in v
            for v in verdict.violations
        )

    def test_zero_is_a_ceiling_too(self) -> None:
        """A request that logged nothing must not start logging unnoticed."""
        verdict = gate.compare(BASELINE, {**BASELINE, "http.authed.log_records": 1})

        assert not verdict.ok

    def test_a_count_under_its_baseline_passes_and_says_so(self) -> None:
        verdict = gate.compare(BASELINE, {**BASELINE, "imports.factory.modules": 1100})

        assert verdict.ok
        assert any(
            "1100, under its baseline of 1400" in line for line in verdict.improvements
        )

    def test_a_status_that_changed_fails_even_downward(self) -> None:
        """A count taken on a request that no longer succeeds is meaningless."""
        verdict = gate.compare(BASELINE, {**BASELINE, "http.authed.status": 500})

        assert any(
            "http.authed.status: 500, expected 200" in v for v in verdict.violations
        )

    def test_a_baselined_metric_the_harness_stopped_producing_fails(self) -> None:
        measured = dict(BASELINE)
        del measured["http.authed.log_records"]

        verdict = gate.compare(BASELINE, measured)

        assert any("no longer measured" in v for v in verdict.violations)

    def test_a_metric_nobody_baselined_must_be_added_on_purpose(self) -> None:
        verdict = gate.compare(BASELINE, {**BASELINE, "http.new.log_records": 4})

        assert not verdict.ok
        assert verdict.unbaselined == ["http.new.log_records"]

    def test_a_heavy_sdk_that_appears_fails_and_one_that_leaves_is_an_improvement(
        self,
    ) -> None:
        worse = gate.compare(
            BASELINE, {**BASELINE, "imports.factory.heavy": "numpy,torch"}
        )
        better = gate.compare(BASELINE, {**BASELINE, "startup.heavy_loaded": "numpy"})

        assert any("torch" in v for v in worse.violations)
        assert better.ok and any("openai" in line for line in better.improvements)


class TestTighten:
    def test_values_only_go_down(self) -> None:
        measured = {
            **BASELINE,
            "imports.factory.modules": 1100,
            "http.authed.redis_round_trips": 1,
        }

        out = gate.tightened(BASELINE, measured)

        assert out["imports.factory.modules"] == 1100
        assert out["http.authed.redis_round_trips"] == 1

    def test_a_higher_measurement_never_raises_a_value(self) -> None:
        out = gate.tightened(BASELINE, {**BASELINE, "imports.factory.modules": 9999})

        assert out["imports.factory.modules"] == 1400

    def test_statuses_are_left_alone(self) -> None:
        assert (
            gate.tightened(BASELINE, {**BASELINE, "http.authed.status": 204})[
                "http.authed.status"
            ]
            == 200
        )

    def test_a_set_loses_names_and_never_gains_them(self) -> None:
        out = gate.tightened(
            BASELINE, {**BASELINE, "startup.heavy_loaded": "numpy,torch"}
        )

        assert out["startup.heavy_loaded"] == "numpy"

    def test_new_metrics_are_added_at_their_measured_value(self) -> None:
        out = gate.tightened(BASELINE, {**BASELINE, "http.new.log_records": 4})

        assert out["http.new.log_records"] == 4

    def test_nothing_is_ever_removed(self) -> None:
        partial = {k: v for k, v in BASELINE.items() if k != "http.authed.log_records"}

        assert set(gate.tightened(BASELINE, partial)) == set(BASELINE)


class TestCli:
    @staticmethod
    def _setup(tmp_path: Path, measured: dict[str, gate.Metric]) -> tuple[Path, Path]:
        baseline = tmp_path / "baseline.json"
        baseline.write_text(
            json.dumps({"_comment": "x", "metrics": BASELINE}), encoding="utf-8"
        )
        run = tmp_path / "measured.json"
        run.write_text(json.dumps(measured), encoding="utf-8")
        return baseline, run

    def test_growth_fails_the_gate(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        baseline, run = self._setup(
            tmp_path, {**BASELINE, "imports.factory.modules": 1500}
        )

        rc = gate.main(["--from-json", str(run), "--baseline", str(baseline)])

        assert rc == 1
        assert "over its baseline" in capsys.readouterr().err

    def test_tighten_refuses_to_write_while_anything_is_over(
        self, tmp_path: Path
    ) -> None:
        """The one way to 'update the baseline' must not be a way to absorb growth."""
        baseline, run = self._setup(
            tmp_path,
            {
                **BASELINE,
                "imports.factory.modules": 1500,
                "http.authed.redis_round_trips": 1,
            },
        )
        before = baseline.read_text(encoding="utf-8")

        rc = gate.main(
            ["--tighten", "--from-json", str(run), "--baseline", str(baseline)]
        )

        assert rc == 1
        assert baseline.read_text(encoding="utf-8") == before

    def test_tighten_lowers_what_shrank(self, tmp_path: Path) -> None:
        baseline, run = self._setup(
            tmp_path, {**BASELINE, "imports.factory.modules": 1100}
        )

        rc = gate.main(
            ["--tighten", "--from-json", str(run), "--baseline", str(baseline)]
        )

        assert rc == 0
        saved: dict[str, Any] = json.loads(baseline.read_text(encoding="utf-8"))
        assert saved["metrics"]["imports.factory.modules"] == 1100
        assert saved["_comment"] == "x", "the file's header must survive a --tighten"

    def test_there_is_no_flag_that_rewrites_the_baseline_from_a_run(self) -> None:
        for flag in ("--update-baseline", "--write", "--update", "--accept"):
            with pytest.raises(SystemExit) as exc:
                gate.main([flag])
            assert exc.value.code == 2, f"{flag} must not exist"


class TestFlatten:
    def test_imports_and_startup(self) -> None:
        metrics = gate.flatten_imports(
            {
                "cli": {"modules": 490, "heavy": []},
                "factory": {"modules": 1405, "heavy": ["numpy"]},
            }
        )
        startup = gate.flatten_startup(
            {
                "modules_after_factory": 1480,
                "modules_after_create_app": 1491,
                "modules_at_ready": 1726,
                "threads": 3,
                "heavy_after_factory": ["numpy"],
                "heavy_loaded": ["sentry_sdk", "numpy"],
            }
        )

        assert metrics["imports.cli.modules"] == 490
        assert metrics["imports.factory.heavy"] == "numpy"
        assert startup["startup.heavy_loaded"] == "numpy,sentry_sdk"

    def test_http_cases_and_warnings(self) -> None:
        result = {
            "cases": {
                "authed": {
                    "status": 200,
                    "stable": True,
                    "counts": {
                        "log_records": 0,
                        "redis_round_trips": 1,
                        "llm_calls": 0,
                        "redis_sync_round_trips": 0,
                    },
                },
                "chat": {"status": 500, "error": "boom", "stable": True},
                "flaky": {"status": 200, "stable": False, "counts": {"spans": 3}},
            },
            "unknown_redis_scripts": ["return redis.call('X')"],
        }

        metrics, warnings = gate.flatten_http(result)

        assert metrics["http.authed.redis_round_trips"] == 1
        assert metrics["http.chat.status"] == 500
        assert "http.chat.log_records" not in metrics
        assert "redis_sync_round_trips" not in " ".join(metrics), (
            "only gated counts are exported"
        )
        assert any("chat: answered 500" in w for w in warnings)
        assert any("flaky" in w and "varied" in w for w in warnings)
        assert any("does not model the Lua script" in w for w in warnings)


class TestTheShippedBaseline:
    @staticmethod
    def _doc() -> dict[str, Any]:
        return json.loads(
            (REPO_ROOT / "benchmarks" / "baseline.json").read_text(encoding="utf-8")
        )

    def test_it_says_what_it_is_and_who_is_shrinking_it(self) -> None:
        comment = self._doc()["_comment"]

        assert "Zero headroom" in comment and "--tighten" in comment
        assert "performance lanes" in comment

    def test_every_metric_is_a_count_a_status_or_a_set(self) -> None:
        for name, value in self._doc()["metrics"].items():
            assert name.split(".")[0] in {"imports", "startup", "http"}, name
            if gate.is_set_metric(name):
                assert isinstance(value, str), name
            else:
                assert isinstance(value, int) and value >= 0, name

    def test_the_budgeted_surface_covers_the_entry_points_and_the_request_cases(
        self,
    ) -> None:
        names = set(self._doc()["metrics"])

        for entry in ("factory", "cli", "worker", "config"):
            assert f"imports.{entry}.modules" in names
        for case in (
            "health",
            "authed",
            "unauth_401",
            "bad_key_401",
            "chat",
            "chat_stream",
        ):
            assert f"http.{case}.status" in names
            assert f"http.{case}.log_records" in names
            assert f"http.{case}.redis_round_trips" in names
            assert f"http.{case}.thread_hops" in names
        assert "startup.modules_at_ready" in names and "startup.heavy_loaded" in names


class TestHookWiring:
    def test_the_gate_runs_at_push_through_the_one_definition_of_hooks(self) -> None:
        config = yaml.safe_load(
            (REPO_ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8")
        )
        hooks = {h["id"]: h for repo in config["repos"] for h in repo["hooks"]}

        hook = hooks["bench-budget"]

        assert hook["entry"] == "python scripts/check_bench_budget.py"
        assert hook["stages"] == ["pre-push"], (
            "boots the app: too slow for every commit"
        )
        assert hook["pass_filenames"] is False
