"""Pool, breaker and bridge state is exported when Prometheus scrapes.

Each of those subsystems kept live numbers readable only from Python, so a
saturated pool or a tripped breaker reached nobody's alert. They are exported by
one custom collector that reads them at scrape time. What matters here: the
series and labels are the documented ones, a subsystem the process never
imported is never imported by a scrape, one failing source cannot fail the
scrape, and registering the collector costs the startup path nothing.
"""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from prometheus_client import REGISTRY, CollectorRegistry, generate_latest

from baselith.core.db import connection as conn_mod
from baselith.core.events import routed
from baselith.core.events.routed import RoutedEventBridge
from baselith.core.events.stream import InMemoryEventStream
from baselith.core.events.types import Event
from baselith.core.observability import _runtime_stats
from baselith.core.observability._runtime_stats import collect_runtime_stats
from baselith.core.resilience import circuit_breaker as cb_mod
from baselith.core.resilience.circuit_breaker import (
    CircuitBreakerConfig,
    get_circuit_breaker,
)

REPO_ROOT = Path(__file__).resolve().parents[4]


class _Pool:
    """A pool that reports canned psycopg_pool counters."""

    def __init__(self, **counters: int) -> None:
        self._counters = {
            "pool_min": 2,
            "pool_max": 20,
            "pool_size": 0,
            "pool_available": 0,
            "requests_waiting": 0,
            **counters,
        }

    def get_stats(self) -> dict[str, int]:
        return dict(self._counters)


def _gauges() -> dict[tuple[str, tuple[tuple[str, str], ...]], float]:
    """Every sample the collector yields, keyed by (series, sorted labels)."""
    return {
        (sample.name, tuple(sorted(sample.labels.items()))): sample.value
        for family in collect_runtime_stats()
        for sample in family.samples
    }


def _value(series: str, **labels: str) -> float | None:
    return _gauges().get((series, tuple(sorted(labels.items()))))


@pytest.fixture
def no_pools(monkeypatch: pytest.MonkeyPatch) -> None:
    for attribute in ("_POOL", "_ASYNC_POOL", "_REPLICA_POOL", "_ASYNC_REPLICA_POOL"):
        monkeypatch.setattr(conn_mod, attribute, None)


@pytest.fixture
def fresh_breakers(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    registry: dict[str, Any] = {}
    monkeypatch.setattr(cb_mod, "_circuit_breakers", registry)
    return registry


@pytest.fixture
def no_bridges(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    registry: dict[str, Any] = {}
    monkeypatch.setattr(routed, "_BRIDGES", registry)
    return registry


class TestDatabasePool:
    def test_each_built_pool_reports_size_in_use_waiting_and_ceiling(
        self, monkeypatch: pytest.MonkeyPatch, no_pools: None
    ) -> None:
        monkeypatch.setattr(
            conn_mod,
            "_ASYNC_POOL",
            _Pool(pool_size=12, pool_available=2, requests_waiting=5),
        )
        monkeypatch.setattr(
            conn_mod, "_REPLICA_POOL", _Pool(pool_size=4, pool_available=4)
        )

        assert _value("baselith_db_pool_size", pool="primary_async") == 12
        assert _value("baselith_db_pool_in_use", pool="primary_async") == 10
        assert _value("baselith_db_pool_waiting", pool="primary_async") == 5
        assert _value("baselith_db_pool_max_size", pool="primary_async") == 20
        assert _value("baselith_db_pool_in_use", pool="replica") == 0
        assert _value("baselith_db_pool_size", pool="primary") is None

    def test_no_pool_built_means_no_pool_series(self, no_pools: None) -> None:
        names = {name for name, _ in _gauges()}

        assert not {n for n in names if n.startswith("baselith_db_pool_")}

    def test_in_use_never_goes_negative(
        self, monkeypatch: pytest.MonkeyPatch, no_pools: None
    ) -> None:
        # size and available are read at slightly different instants
        monkeypatch.setattr(conn_mod, "_POOL", _Pool(pool_size=3, pool_available=4))

        assert _value("baselith_db_pool_in_use", pool="primary") == 0


class TestCircuitBreakers:
    def test_state_is_encoded_closed_half_open_open(
        self, fresh_breakers: dict[str, Any]
    ) -> None:
        get_circuit_breaker("rs-closed")
        tripped = get_circuit_breaker(
            "rs-open", CircuitBreakerConfig(fail_max=1, reset_timeout=3600)
        )
        probing = get_circuit_breaker(
            "rs-half-open", CircuitBreakerConfig(fail_max=1, reset_timeout=0)
        )
        for breaker in (tripped, probing):
            with pytest.raises(RuntimeError), breaker:
                raise RuntimeError("down")

        assert _value("baselith_circuit_breaker_state", breaker="rs-closed") == 0
        assert _value("baselith_circuit_breaker_state", breaker="rs-half-open") == 1
        assert _value("baselith_circuit_breaker_state", breaker="rs-open") == 2

    def test_labels_are_the_breaker_name_only(
        self, fresh_breakers: dict[str, Any]
    ) -> None:
        get_circuit_breaker("rs-labels")

        keys = [k for k in _gauges() if k[0] == "baselith_circuit_breaker_state"]

        assert keys == [("baselith_circuit_breaker_state", (("breaker", "rs-labels"),))]

    def test_no_breaker_means_no_series(self, fresh_breakers: dict[str, Any]) -> None:
        assert not [k for k in _gauges() if k[0] == "baselith_circuit_breaker_state"]


class TestRoutedBridges:
    @staticmethod
    def _bridge(name: str = "rs-bridge") -> RoutedEventBridge:
        return RoutedEventBridge(
            name=name,
            outbound=InMemoryEventStream(),
            inbound=InMemoryEventStream(),
            publish_topics={"a.out"},
            accept_topics={"b.out"},
            group="g",
            peer_group="p",
        )

    def test_queue_depth_age_and_health_of_a_registered_bridge(
        self, no_bridges: dict[str, Any]
    ) -> None:
        bridge = self._bridge()
        routed.register_routed_bridge(bridge)
        bridge._enqueue(Event(name="a.out", data={}, timestamp=time.time() - 30), "t")
        bridge._enqueue(Event(name="a.out", data={}), "t")

        assert _value("baselith_event_bridge_queued", bridge="rs-bridge") == 2
        age = _value(
            "baselith_event_bridge_oldest_queued_age_seconds", bridge="rs-bridge"
        )
        assert age is not None and 29 < age < 60
        # never started: not healthy
        assert _value("baselith_event_bridge_healthy", bridge="rs-bridge") == 0

    def test_an_empty_queue_has_zero_age(self, no_bridges: dict[str, Any]) -> None:
        bridge = self._bridge()
        routed.register_routed_bridge(bridge)

        assert bridge.oldest_queued_age() == 0.0
        assert (
            _value(
                "baselith_event_bridge_oldest_queued_age_seconds", bridge="rs-bridge"
            )
            == 0.0
        )

    def test_the_age_is_measured_against_the_given_clock_and_never_negative(
        self, no_bridges: dict[str, Any]
    ) -> None:
        bridge = self._bridge()
        bridge._enqueue(Event(name="a.out", data={}, timestamp=100.0), "t")

        assert bridge.oldest_queued_age(now=112.5) == 12.5
        assert bridge.oldest_queued_age(now=50.0) == 0.0

    def test_registered_bridges_is_a_snapshot(self, no_bridges: dict[str, Any]) -> None:
        bridge = self._bridge()
        routed.register_routed_bridge(bridge)

        snapshot = routed.registered_routed_bridges()
        routed.unregister_routed_bridge("rs-bridge")

        assert snapshot == [bridge]
        assert routed.registered_routed_bridges() == []

    def test_no_bridge_means_no_series(self, no_bridges: dict[str, Any]) -> None:
        assert not [k for k in _gauges() if k[0].startswith("baselith_event_bridge_")]


class TestScrapeSafety:
    def test_a_subsystem_nobody_imported_is_not_imported_by_the_scrape(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for module in (
            "baselith.core.db.connection",
            "baselith.core.resilience.circuit_breaker",
            "baselith.core.events.routed",
        ):
            monkeypatch.delitem(sys.modules, module)

        assert list(collect_runtime_stats()) == []
        assert "baselith.core.db.connection" not in sys.modules
        assert "baselith.core.resilience.circuit_breaker" not in sys.modules
        assert "baselith.core.events.routed" not in sys.modules

    def test_a_failing_source_costs_only_its_own_series(
        self,
        monkeypatch: pytest.MonkeyPatch,
        no_pools: None,
        fresh_breakers: dict[str, Any],
    ) -> None:
        def broken() -> dict[str, dict[str, int]]:
            raise RuntimeError("pool torn down")

        monkeypatch.setattr(conn_mod, "get_pool_stats", broken)
        get_circuit_breaker("rs-survivor")

        assert _value("baselith_circuit_breaker_state", breaker="rs-survivor") == 0

    def test_a_source_that_fails_midway_leaves_none_of_its_families(
        self, monkeypatch: pytest.MonkeyPatch, no_pools: None
    ) -> None:
        # A pool whose counters are malformed: the family under construction
        # must not be half-emitted.
        monkeypatch.setattr(conn_mod, "_POOL", _Pool(pool_size=3))
        monkeypatch.setattr(
            conn_mod, "get_pool_stats", lambda: {"primary": {"pool_size": "x"}}
        )

        assert not [k for k in _gauges() if k[0].startswith("baselith_db_pool_")]

    def test_the_default_registry_serves_the_series_and_parses(
        self, monkeypatch: pytest.MonkeyPatch, no_pools: None
    ) -> None:
        monkeypatch.setattr(
            conn_mod, "_ASYNC_POOL", _Pool(pool_size=5, pool_available=1)
        )

        assert (
            REGISTRY.get_sample_value(
                "baselith_db_pool_in_use", {"pool": "primary_async"}
            )
            == 4
        )
        text = generate_latest(REGISTRY).decode()
        assert "# TYPE baselith_db_pool_in_use gauge" in text
        assert 'baselith_db_pool_in_use{pool="primary_async"} 4.0' in text

    def test_the_collector_reads_nothing_until_it_is_scraped(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls: list[str] = []
        monkeypatch.setattr(
            _runtime_stats,
            "collect_runtime_stats",
            lambda: calls.append("read") or iter(()),
        )
        from baselith.core.observability.metrics import _RuntimeStatsCollector

        registry = CollectorRegistry()
        registry.register(_RuntimeStatsCollector())

        assert calls == []  # registering is not scraping
        generate_latest(registry)
        assert calls == ["read"]


def test_importing_metrics_and_the_app_factory_does_not_load_the_stats_module() -> None:
    probe = (
        "import sys\n"
        "import baselith.core.observability.metrics\n"
        "import baselith.core.api.factory\n"
        "print('baselith.core.observability._runtime_stats' in sys.modules)\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
        timeout=120,
        check=True,
    )

    assert result.stdout.strip() == "False"
