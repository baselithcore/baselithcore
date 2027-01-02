---
title: Testing
description: Complete guide to testing BaselithCore and its plugins
---

Complete guide to testing BaselithCore.

---

## Test Structure

```text
tests/
├── conftest.py            # Shared fixtures: tenant context, global-state reset
├── unit/                  # Fast, isolated tests; LLM auto-mocked (unit/conftest.py)
│   ├── conftest.py
│   ├── baselith/core/              # One subdirectory per core module
│   │   ├── auth/
│   │   ├── memory/
│   │   ├── orchestration/
│   │   ├── task_queue/
│   │   ├── utils/
│   │   └── ...
│   ├── mcp/
│   └── plugins_tests/     # Router tests for the api_routers plugin
├── integration/           # Cross-module wiring: orchestrator, plugin loading, pgvector
├── contracts/             # OpenAPI conformance (schemathesis) + service protocols
├── chaos/                 # Fault-injection resilience tests (marker: chaos)
├── golden/                # Real Agent loop driven by recorded LLM cassettes
├── baselith/core/                  # Plugin-system and memory tests
├── plugins/               # Per-plugin suites (api_routers, ...)
└── load/                  # Locust profile — not part of the pytest suite
```

Unit tests mirror the `baselith/core/` tree: a test for `baselith/core/utils/tokens.py` lives in
`tests/unit/core/utils/test_tokens.py`. There is no `e2e/` directory — HTTP
tests drive the ASGI app in-process (see [HTTP tests](#http-tests)).

---

## Setup

### Dependencies

```bash
uv sync --no-default-groups --group test
# or, with pip >= 25.1:  pip install -e . --group test
```

`test` is a PEP 735 dependency group, not an extra: it is resolved from this
repository and never ships in the wheel's metadata. CI installs the **locked**
set instead (`uv export --frozen --no-default-groups --group test`), so
a green local run and a green CI run exercise the same dependency versions —
see [CI/CD Integration](#cicd-integration).

### Configuration

The suite is configured in `pytest.ini` at the repository root:

```ini title="pytest.ini"
[pytest]
minversion = 6.0
testpaths = tests
python_files = test_*.py *_test.py
python_classes = Test*
python_functions = test_*
addopts =
    -v
    --strict-markers
    --tb=short
    --cov=core
    --cov-report=term-missing
    --cov-report=html:htmlcov
    --cov-fail-under=85
timeout = 120
timeout_method = thread
markers =
    slow: marks tests as slow (deselect with '-m "not slow"')
    integration: marks tests as integration tests
    unit: marks tests as unit tests
    contract: marks tests as contract tests
    chaos: marks fault-injection resilience tests (deselect with '-m "not chaos"')
asyncio_mode = auto
```

What that means in practice:

- **`asyncio_mode = auto`** — any `async def test_*` (and any `async def`
  fixture) runs on the event loop without a marker.
- **`--strict-markers`** — a marker that is not declared above fails
  collection; add new markers to `pytest.ini` first.
- **Coverage is always on**, measured over `baselith/core/` only, with a **85 %
  branch** gate (`[tool.coverage.run] branch = true` in `pyproject.toml`).
- **`timeout = 120`** — a hung test fails itself instead of stalling the job.

---

## Unit Tests

### Core Services

Unit tests construct the component under test with explicit fakes — no
provider, no network. `AgentMemory` takes its persistence provider and
embedder as constructor arguments, so both are plain mocks (mirrors
`tests/unit/core/memory/test_manager.py`):

```python title="tests/unit/core/memory/test_manager.py (excerpt)"
from unittest.mock import AsyncMock, MagicMock

import pytest

from baselith.core.memory.manager import AgentMemory
from baselith.core.memory.types import MemoryType


@pytest.fixture
def mock_embedder():
    embedder = MagicMock()
    embedder.encode = AsyncMock(return_value=[0.1, 0.2, 0.3])
    return embedder


@pytest.fixture
def mock_provider():
    provider = AsyncMock()
    provider.add = AsyncMock()
    provider.search = AsyncMock(return_value=[])
    return provider


async def test_add_memory_persists_long_term(mock_embedder, mock_provider):
    manager = AgentMemory(provider=mock_provider, embedder=mock_embedder)

    item = await manager.add_memory("test content", MemoryType.LONG_TERM)

    assert item.content == "test content"
    mock_provider.add.assert_called_once()


async def test_recall_from_working_memory(mock_embedder):
    manager = AgentMemory(embedder=mock_embedder)
    # A, B, then the query vector (matches A)
    mock_embedder.encode.side_effect = [[1.0, 0.0], [0.0, 1.0], [1.0, 0.0]]

    await manager.add_memory("A", MemoryType.SHORT_TERM)
    await manager.add_memory("B", MemoryType.SHORT_TERM)

    results = await manager.recall("query", limit=1)

    assert [r.content for r in results] == ["A"]
```

### Plugin Tests

A plugin is a `Plugin` subclass with a `metadata` property and async
`initialize` / `shutdown` hooks. The registry refuses a plugin that has not
been initialized (mirrors `tests/core/test_plugin_system.py` and
`tests/integration/test_plugin_loading.py`):

```python title="tests/core/test_plugin_system.py (excerpt)"
from baselith.core.plugins import Plugin, PluginMetadata, PluginRegistry


class EchoPlugin(Plugin):
    @property
    def metadata(self) -> PluginMetadata:
        return PluginMetadata(name="echo", version="1.0.0", description="Echo")

    async def initialize(self, config=None):
        await super().initialize(config or {})

    async def shutdown(self):
        pass


def test_plugin_metadata():
    plugin = EchoPlugin()

    assert plugin.metadata.name == "echo"
    assert plugin.metadata.dependencies == []


async def test_registry_requires_initialized_plugin():
    registry = PluginRegistry()
    plugin = EchoPlugin()
    await plugin.initialize({})  # register() raises ValueError otherwise

    registry.register(plugin)

    assert registry.get("echo") is plugin
    assert len(registry) == 1
```

To test what the host does with a plugin — which state it ends in, what its routes
answer after a `disable` — use the `plugin_host` fixture (`tests/plugin_host.py`). It
writes sample plugins to a temporary directory and boots the real application through
its lifespan, with no external service:

```python
def test_a_disabled_plugin_stops_serving(plugin_host):
    plugin_host.add("demo", config={"colour": "red"})
    plugin_host.start()
    assert plugin_host.get("/api/demo/ping").json()["config"]["colour"] == "red"

    plugin_host.post("demo", "disable")
    assert plugin_host.state("demo") == "disabled"
    assert plugin_host.get("/api/demo/ping").status_code == 503
```

`add()` takes the plugin's source, manifest fields, configuration block and `.env`.
`start()` takes environment variables, for example
`start(BASELITH_PLUGIN_LOAD_GATES="enforce")`.

---

## Integration Tests

### Plugin Loading

`PluginLoader(plugins_dir, registry)` discovers plugin directories under
`plugins_dir`, imports each one, and registers what it finds. Build a
throwaway plugin under `tmp_path` rather than loading the real `plugins/`
tree (mirrors `tests/unit/core/plugins/test_loader_env_security.py`):

```python title="tests/unit/core/plugins/test_loader_env_security.py (excerpt)"
from pathlib import Path

import pytest

from baselith.core.plugins import PluginLoader, PluginRegistry


@pytest.fixture
def plugins_root(tmp_path: Path) -> Path:
    root = tmp_path / "plugins"
    root.mkdir()
    return root


def _make_plugin(root: Path, name: str) -> Path:
    plugin_dir = root / name
    plugin_dir.mkdir()
    (plugin_dir / "manifest.yaml").write_text(
        f"name: {name}\nversion: 1.0.0\n", encoding="utf-8"
    )
    (plugin_dir / "plugin.py").write_text("x = 1\n", encoding="utf-8")
    return plugin_dir


async def test_load_plugin_without_plugin_class_returns_none(plugins_root: Path):
    plugin_dir = _make_plugin(plugins_root, "nsplugin")
    registry = PluginRegistry()
    loader = PluginLoader(plugins_root, registry)

    # The module defines no Plugin subclass, so nothing is registered
    plugin = await loader.load_plugin(plugin_dir, initialize=False)

    assert plugin is None
    assert registry.get("nsplugin") is None
```

`loader.load_all_plugins()` runs discovery plus dependency ordering over the
whole directory and returns the number of plugins loaded. Once a plugin is
registered, `registry.get(name)` returns the instance and
`registry.get_flow_handler(intent_name)` the handler it contributed for an
intent.

### Flow Execution

The orchestrator takes every collaborator through its constructor, so an
integration test can substitute the intent classifier and the flow handler
while exercising the real pipeline — guardrails, budget, checkpointing
(mirrors `tests/integration/test_orchestrator_patterns.py`):

```python title="tests/integration/test_orchestrator_patterns.py (excerpt)"
from unittest.mock import AsyncMock, MagicMock

from baselith.core.orchestration import Orchestrator


async def test_orchestrator_routes_to_handler():
    # IntentClassifier.classify is async and returns the intent name
    classifier = MagicMock()
    classifier.classify = AsyncMock(return_value="chat")

    orchestrator = Orchestrator(intent_classifier=classifier)

    handler = AsyncMock()
    handler.handle.return_value = {"content": "Handled", "type": "final"}
    orchestrator._flow_handlers = {"chat": handler}

    await orchestrator.process(
        "Hello agent", context={"user_id": "user1", "session_id": "sess1"}
    )

    handler.handle.assert_called_once()
```

---

## HTTP Tests

Drive the ASGI app in-process with `httpx.ASGITransport` — no server, no
port. Mount only the router under test on a bare `FastAPI()` app (mirrors
`tests/unit/plugins_tests/test_runs_router.py`); the `/health` liveness probe
below is unauthenticated and has no dependency checks:

```python
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from baselith.plugins.api_routers.routes.status import router as status_router


@pytest.fixture
def app() -> FastAPI:
    app = FastAPI()
    app.include_router(status_router)
    return app


async def test_health_liveness(app: FastAPI):
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
```

For a route that sits behind `Depends(require_admin)`, override the dependency
on the app (`app.dependency_overrides[...]`) instead of minting credentials.
When the whole middleware stack matters — security headers, CSRF, request-size
limits — build the real application with `baselith.core.api.factory.create_app()`
(as `tests/unit/core/api/test_env_posture.py` does) and pass it to the same
transport.

---

## Common Fixtures

Two `conftest.py` files supply the shared fixtures; none of them creates
database tables — the relational schema is owned by Alembic (`alembic.ini`,
`baselith/core/db/migrations/`), unit tests mock their storage, and the integration tests that
need a live backend (`tests/integration/test_pgvector_integration.py`) use the
Postgres, Redis and Qdrant services the `integration_test` CI job provides — see
[Real-backend integration run](#real-backend-integration-run).

**`tests/conftest.py`** (every test):

| Fixture | Scope | What it does |
| ------- | ----- | ------------ |
| `setup_tenant_context` | autouse | Sets the tenant context to `default` so strict tenant isolation is satisfied |
| `_reset_assumed_production_posture` | autouse | Clears the process-global "assume production" flag `create_app()` may arm |
| `cleanup_global_state_between_tests` | autouse, async | After each test: closes and resets the global LLM service, event bus, `ServiceRegistry`, lazy registry, ToT thought cache and vision key resolvers |
| `dummy_service` | function | A minimal chat-service stand-in (`DummyService`) for handler tests |
| `make_state` | function | Factory: `make_state(query)` returns an `AgentState` wrapping a `ChatRequest` |

It also pins the environment before any settings are read: a model endpoint that does not
answer, and `INDEX_BOOTSTRAP_ENABLED=false`, so an app started by a test does not write to the
vector store named in your `.env`. A test of the start-up indexing builds its own
`IndexBootstrapper`.

**`tests/unit/conftest.py`** (unit tests only):

| Fixture | Scope | What it does |
| ------- | ----- | ------------ |
| `mock_llm_service` | autouse | Patches `baselith.core.services.llm.get_llm_service` with a `MagicMock` whose `generate_response` is an `AsyncMock` — see [Mocking LLM Services](#mocking-llm-services) |
| `reset_circuit_breakers` | autouse | Resets every global circuit breaker to `CLOSED` so a tripped breaker cannot leak into the next test |
| `plugin_host` | function | Boots the real application with sample plugins — see [Plugin Tests](#plugin-tests) |

When a component resolves collaborators through the DI container, register a
fake instance directly (`baselith/core/di/container.py`):

```python
from baselith.core.di import DependencyContainer
from baselith.core.interfaces import LLMServiceProtocol


class FakeLLM:
    async def generate_response(self, prompt: str, **kwargs) -> str:
        return f"Mock response to: {prompt}"


def test_container_resolves_registered_instance():
    container = DependencyContainer()
    container.register_instance(LLMServiceProtocol, FakeLLM())

    assert isinstance(container.resolve(LLMServiceProtocol), FakeLLM)
```

`container.register(interface, factory, lifetime=ServiceLifetime.SINGLETON)`
is the factory form; `TRANSIENT` and `SCOPED` lifetimes are covered in
`tests/unit/core/di/test_di_container.py`.

---

## Coverage

### Run with Coverage

`--cov=core` is already in `addopts`, so a plain `pytest` measures coverage and
enforces the gate:

```bash
# Full suite, gate enforced (85 % branch coverage over baselith/core/)
pytest

# Only unit tests
pytest tests/unit/

# Add plugin coverage to the report (not part of the gate)
pytest --cov=plugins --cov-report=html

# Raise the bar locally
pytest --cov-fail-under=80
```

!!! note "Suite hygiene defaults"
    The suite measures **branch** coverage (`[tool.coverage.run] branch=true`),
    runs tests in **random order** (`pytest-randomly` — reproduce a failing
    order with `--randomly-seed=<seed>` from the run header), and applies a
    **120s per-test timeout** (`pytest-timeout`), so a hung async test fails
    itself instead of stalling the job. Property-based tests (`hypothesis`)
    cover `baselith/core/resilience`; `tests/contracts/test_openapi_conformance.py`
    (schemathesis) validates live responses against the exported OpenAPI spec.
    `tests/contracts/loop_contract/` runs every execution loop against the
    [guarantees they share](../architecture/execution-loop-contract.md).

### Report

```bash
# HTML Report (written by every run)
open htmlcov/index.html

# Terminal Report with missing lines
pytest --cov-report=term-missing
```

---

## Coverage Requirements

There is a single enforced gate: **`--cov-fail-under=85`**, measured as
**branch** coverage over `baselith/core/` (`pytest.ini`). Plugins, scripts and
templates are reported when you ask for them but never gated.

The number is a **ratchet**: it was set to the measured value minus a small
margin and only ever moves up. When the suite grows past the gate by a
comfortable distance, raise the value in `pytest.ini` in the same change —
never lower it to make a red build pass; add the missing tests instead.

---

## Testing Best Practices

### Mocking LLM Services

Always mock LLM services in tests to avoid external dependencies and ensure test reliability.

#### Auto-Mocking via Conftest

Every test under `tests/unit/` gets a mocked LLM service automatically:

```python title="tests/unit/conftest.py"
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


@pytest.fixture(autouse=True)
def mock_llm_service():
    """
    Mock LLMService for all unit tests to prevent real API calls and configuration errors.
    This fixture automatically patches `baselith.core.services.llm.get_llm_service`.
    """
    with patch("baselith.core.services.llm.get_llm_service") as mock_get:
        mock_service = MagicMock()
        # generate_response is async on the real LLMService — mock it as such
        # so callers that `await` it get a value, not an un-awaitable Mock.
        mock_service.generate_response = AsyncMock(return_value="Mocked LLM Response")
        # Mock streaming response
        mock_service.generate_response_stream.return_value = iter(
            ["Mock", "ed", " stream"]
        )

        mock_get.return_value = mock_service
        yield mock_get
```

The fixture yields the patched **getter**; the service is
`mock_llm_service.return_value`. It only intercepts code that resolves the
service lazily through `baselith.core.services.llm.get_llm_service` — integration tests
(`tests/integration/`) are outside its scope and build their own mocks.

#### Custom LLM Mocking

Components that accept an `llm_service` take the mock through the constructor,
which is both explicit and independent of the patch above:

```python
from unittest.mock import AsyncMock, MagicMock

from baselith.core.reasoning import ChainOfThought


async def test_chain_of_thought_uses_injected_llm():
    llm = MagicMock()
    llm.generate_response = AsyncMock(
        return_value="1. Multiply six by seven.\n2. Check the result.\nAnswer: 42"
    )

    cot = ChainOfThought(llm_service=llm)
    answer, steps = await cot.reason("What is 6 * 7?")

    llm.generate_response.assert_awaited_once()
    assert answer == "42"
    assert len(steps) == 2
```

### Golden Trajectories (Recorded LLM Cassettes)

An `AsyncMock` proves the loop *calls* the service; it cannot prove the loop
sent the right thing. `tests/golden/` drives the real `baselith.core.agent.Agent` with a
**cassette** — an ordered list of provider turns in
`tests/golden/cassettes/<name>.json` — and every turn asserts what the loop
sent before answering.

The machinery itself lives in
[`baselith/core/evaluation/cassette.py`](../core-modules/evaluation.md#cassettes);
`tests/golden/cassette.py` re-exports it. It moved there when the eval
regression gate gained a second use for it — `core` cannot import from the test
tree, and two copies of a replay harness drift. Alongside `prompt_contains`,
`tools` and `response_format` below, an `expect` block can pin the *shape* of
the conversation: `roles`, `tool_results` (by `tool_use_id`, with `contains`
and `is_error`) and `envelope`.

```json
{
  "expect": {
    "prompt_contains": ["[lookup_capital] -> Rome", "answer without calling more tools"],
    "tools": ["lookup_capital"],
    "response_format": null
  },
  "result": {"text": "The capital of Italy is Rome.", "tool_calls": [], "stop_reason": "end_turn"}
}
```

`expect.tools` is the set of tools the loop must offer, `prompt_contains` the
fragments the assembled prompt must carry (the previous tool result, the
retry wording, the validation error), `response_format` the strict-schema
name. Any drift raises `CassetteMismatch` with the full prompt; a loop that
finishes without playing every recorded turn fails at teardown.

```python
@pytest.mark.asyncio
async def test_tool_loop_matches_cassette(golden_llm):
    svc = golden_llm("agent_tool_loop")
    agent = Agent(tools=[lookup_capital], llm_service=svc)
    result = await agent.run("What is the capital of Italy?")
    assert result.tool_calls_made == ["lookup_capital"]
```

To capture a new cassette from a live provider, run the test once with
`BASELITH_GOLDEN_RECORD=1` (credentials configured): `RecordingLLMService`
wraps the real `LLMService`, writes the turns with the offered tools and the
schema name filled in, and leaves `prompt_contains` for you to curate from the
recorded prompt. Cassettes are replayed in CI with no keys, cost or network.

### Async Testing

With `asyncio_mode = auto` a plain `async def` test is enough; the
`@pytest.mark.asyncio` marker is accepted but redundant:

```python
# ✅ Correct async testing
async def test_async_function():
    """Test async operation properly."""
    result = await my_async_function()
    assert result.success


# ❌ Incorrect - don't use asyncio.run
def test_async_wrong():
    result = asyncio.run(my_async_function())  # NO! Use async def
```

#### Async Fixtures

Async fixtures work the same way — `tests/conftest.py` itself declares
`cleanup_global_state_between_tests` as an autouse `async def` fixture:

```python
@pytest.fixture
async def async_setup():
    """Async fixture for test setup."""
    manager = await AsyncManager.create()
    yield manager
    await manager.cleanup()


async def test_with_async_fixture(async_setup):
    """Test using async fixture."""
    result = await async_setup.process()
    assert result is not None
```

### Redis and RQ Mocking

Follow the established pattern for mocking Redis and RQ job queues. Note the
autouse tracker stub: `TaskScheduler.enqueue`/`enqueue_at` record the job's
initial status through a **real** Redis connection unless
`get_task_tracker` is patched:

```python title="tests/unit/core/task_queue/test_scheduler.py (excerpt)"
from unittest.mock import MagicMock, patch

import pytest
from rq.job import Job, JobStatus

from baselith.core.task_queue.scheduler import TaskScheduler, schedule_task


@pytest.fixture
def mock_queue():
    queue = MagicMock()
    job = MagicMock(spec=Job)
    job.id = "test-job-id"
    job.get_status.return_value = JobStatus.QUEUED
    queue.enqueue.return_value = job
    queue.enqueue_at.return_value = job
    return queue


@pytest.fixture
def mock_get_queue(mock_queue):
    with patch("baselith.core.task_queue.scheduler.get_queue", return_value=mock_queue) as mock:
        yield mock


@pytest.fixture(autouse=True)
def mock_task_tracker():
    with patch("baselith.core.task_queue.scheduler.get_task_tracker") as mock:
        yield mock.return_value


def dummy_task(x, y):
    return x + y


def test_schedule_task_delays_via_enqueue_in(mock_get_queue, mock_task_tracker):
    with patch.object(TaskScheduler, "enqueue_in") as mock_enqueue_in:
        # schedule_task(func, delay_seconds, *args, queue="default", **kwargs)
        schedule_task(dummy_task, 60, 1, 2)

    mock_enqueue_in.assert_called_once()
```

#### Mocking Redis Client

`RedisTTLCache` takes the client as its first argument, so hand it a mock
whose coroutine methods are `AsyncMock`s (mirrors
`tests/unit/core/cache/test_redis_cache_ndarray.py`):

```python
from unittest.mock import AsyncMock, MagicMock

from baselith.core.cache import RedisTTLCache


async def test_set_writes_through_the_client():
    client = MagicMock()
    client.set = AsyncMock(return_value=True)
    client.setex = AsyncMock(return_value=True)

    cache = RedisTTLCache(client, prefix="test", default_ttl=60)
    await cache.set("key", {"value": 1})

    assert client.set.await_count + client.setex.await_count == 1
```

Code that builds its own client goes through
`baselith.core.cache.create_redis_client(url)`; `tests/unit/core/cache/test_redis_cache.py`
patches `ConnectionPool` and `Redis` on `baselith.core.cache.redis_cache` to keep that
path offline. The URL itself comes from `CACHE_REDIS_URL`
(`baselith.core.config.cache.get_redis_cache_config().url`).

### Configuration Mocking

Settings models accept their **environment aliases** as keyword arguments, so
a test can build an explicit config without touching `os.environ` (mirrors
`tests/unit/core/config/test_storage_conninfo_leak.py`):

```python
from baselith.core.config import override_config
from baselith.core.config.storage import StorageConfig


def test_storage_config_from_env_aliases():
    config = StorageConfig(CACHE_REDIS_URL="redis://cache:6379/15")

    assert config.cache_redis_url.endswith("/15")


def test_component_sees_the_override():
    config = StorageConfig(CACHE_REDIS_URL="redis://cache:6379/15")

    # Every get_*_config() accessor returns the injected instance in the block
    with override_config(config):
        ...
```

The `get_*_config()` getters are cached singletons. Prefer `override_config`
(`from baselith.core.config import override_config`) to patching them: it
works wherever the code under test imported the getter from, and it cannot
leak into another test. See
[Config › Scoped overrides](../core-modules/config.md#scoped-overrides-override_config).
Patching the getter at its import site still works for a test that needs a
mock rather than a settings object.

### Test Organization

Organize tests by functionality using classes (mirrors
`tests/unit/core/world_model/test_risk_assessor.py`):

```python
import pytest

from baselith.core.world_model.risk_assessor import RiskAssessor
from baselith.core.world_model.types import Action, ActionType, RiskLevel


class TestRiskAssessor:
    """Tests for risk assessment functionality."""

    @pytest.fixture
    def assessor(self):
        """Risk assessor instance."""
        return RiskAssessor()

    def test_assess_low_risk_action(self, assessor):
        """Test low-risk action assessment."""
        action = Action(name="query", action_type=ActionType.QUERY)
        result = assessor.assess_action(action)
        assert result["level"] in [RiskLevel.MINIMAL, RiskLevel.LOW]

    def test_assess_high_risk_action(self, assessor):
        """Test high-risk action assessment."""
        action = Action(name="delete", action_type=ActionType.DELETE)
        result = assessor.assess_action(action)
        assert result["level"] in [RiskLevel.MEDIUM, RiskLevel.HIGH, RiskLevel.CRITICAL]
```

### Parameterized Tests

Use `@pytest.mark.parametrize` for testing multiple scenarios.
`_classify_text` maps the code and CJK ratios of a sample to a
chars-per-token estimate; its first argument is a hash of the sample that only
keys the `lru_cache` (mirrors `tests/unit/core/utils/test_tokens.py`):

```python
import pytest

from baselith.core.utils.tokens import _classify_text


@pytest.mark.parametrize(
    ("code_ratio", "cjk_ratio", "expected_chars_per_token"),
    [
        (0.0, 0.0, 4.0),   # prose
        (0.10, 0.0, 3.0),  # code: symbol-dense
        (0.0, 0.5, 1.5),   # CJK: very token-dense
    ],
)
def test_classify_text_ratio(code_ratio, cjk_ratio, expected_chars_per_token):
    """Test text classification with various ratios."""
    result = _classify_text(hash("sample"), code_ratio, cjk_ratio)
    assert result == expected_chars_per_token
```

### Edge Case Testing

Always test edge cases and boundary conditions:

```python
from baselith.core.utils.tokens import estimate_tokens


class TestTokenEstimation:
    """Tests for token estimation."""

    def test_empty_string(self):
        """Empty string should return 0 tokens."""
        assert estimate_tokens("") == 0

    def test_very_long_text(self):
        """Very long text should be handled efficiently."""
        text = "word " * 10000  # 10k words
        tokens = estimate_tokens(text)
        assert tokens > 0
        assert tokens < len(text)  # Tokens < characters

    def test_unicode_handling(self):
        """Unicode characters should be counted correctly."""
        text = "Hello  世界"
        tokens = estimate_tokens(text)
        assert tokens > 0
```

---

## General Best Practices

### Isolation

```python
from baselith.core.memory.manager import AgentMemory


# ✅ Each test is isolated
@pytest.fixture
def isolated_memory():
    # A fresh AgentMemory() per test starts with empty working memory
    return AgentMemory()


# ❌ Shared state between tests
global_memory = AgentMemory()  # NO!
```

### Async Best Practices

```python
# ✅ Use pytest-asyncio (asyncio_mode = auto)
async def test_async_operation():
    result = await async_function()
    assert result is not None


# ❌ Blocking in async test
def test_blocking():
    result = asyncio.run(async_function())  # NO! Use async def
```

### Mock External Services

```python
# ✅ Mock external services
@pytest.fixture
def mock_http_client(monkeypatch):
    async def mock_get(*args, **kwargs):
        return MockResponse(status_code=200, json={"data": "test"})

    monkeypatch.setattr("httpx.AsyncClient.get", mock_get)


# ❌ Real calls to external services
async def test_real_api():
    response = await httpx.get("https://api.example.com")  # NO! Flaky
```

---

## CI/CD Integration

### Docs ↔ code consistency gate

`CLAUDE.md` says code and docs ship together. Two scripts make the
mechanical half of that rule enforceable:

- `scripts/check_docs_consistency.py` scans every page under
  `mkdocs-site/docs/` and verifies each provable claim against the
  repository: `from core… import` lines in Python fences really import,
  `baselith/core/…`/`plugins/…`/`tests/…` paths exist, relative `.md` links resolve,
  `NAME=` lines in env fences and `` `PREFIX_NAME` `` tokens name a real
  setting (aliases and `env_prefix` fields are derived from the config
  classes), `baselith <cmd> <sub>` chains exist in the CLI tree and, with
  `--routes`, every `METHOD /path` is served by the app (feature gates are
  opened while the app is built, so gated routers count too).
- `scripts/check_docs_sync.py` lists the `baselith/core/` modules a change touched and
  fails when their documentation page was not edited in the same change. A
  commit whose message carries `[docs-sync: skip]` (with the reason) opts a
  range out explicitly.

Where they run:

| Stage | Command | Scope |
| ----- | ------- | ----- |
| pre-commit hook `docs-consistency` | `python scripts/check_docs_consistency.py --fast` | paths, links, env, CLI |
| CI job `docs_consistency` | `python scripts/check_docs_consistency.py --routes` | everything, imports and routes included |
| CI job `docs_consistency` (pull requests) | `python scripts/check_docs_sync.py origin/<base>` | changed `baselith/core/` modules ↔ pages |
| unit suite | `tests/unit/test_docs_consistency.py` | the checker itself, plus the real docs tree (`slow`) |

Tutorial scaffolds (`plugins/my-plugin/…`, `plugins/weather_agent/…`) and
files the reader is told to create are allow-listed in the script; a page
that documents another service's endpoints opts out of one check with an
HTML comment, for example `<!-- docs-consistency: skip routes -->`. When the
gate fires, fix the page or the code — never silence it to make a build
green.

### GitHub Actions

Tests run in the `python_test` job of `.github/workflows/ci.yml` on a Python
3.12 / 3.13 matrix (a pull request into `develop` runs 3.12 only; 3.13 and
3.14 also run nightly, advisory, in `nightly.yml`). The job
starts **no** service containers: `BASELITH_TEST_REAL_DB` is unset, so
`tests/conftest.py` mocks psycopg, and the real-backend cases skip. The suite
was verified green with ports 5432 and 6379 refused. Dependencies come from the
lock file, not a fresh resolution.

The `needs:` list is load-bearing: a gate that nothing depends on is advisory, so
every blocking gate is wired into the test → release path structurally rather
than relying on branch protection. That now includes `zizmor` (workflow audit),
and `helm_lint` (chart lint + kubeconform render). `dependency_review` is deliberately **not** in the list: it only runs
on `pull_request`, and a skipped dependency blocks the dependent job, so listing
it would make every push to `main` skip `python_test`.

```yaml title=".github/workflows/ci.yml (python_test, abridged)"
python_test:
  name: Python Tests (${{ matrix.python-version }})
  runs-on: ubuntu-latest
  needs: [changes, quality_gates, docs_consistency, security_scan, package_smoke,
          evals, red_team, fairness, zizmor, helm_lint, ui_build, frontend_test]
  if: ${{ !cancelled() && !failure() && needs.changes.outputs.python == 'true' }}
  strategy:
    fail-fast: false
    matrix:
      python-version: ${{ fromJSON(needs.changes.outputs.python_versions) }}
  steps:
    - uses: actions/checkout@v4
    - uses: actions/setup-python@v5
      with:
        python-version: ${{ matrix.python-version }}
    - uses: astral-sh/setup-uv@v7  # uv 0.12.0
    - name: Run Tests
      run: |
        uv export --frozen --no-default-groups --group test --no-emit-project \
          --format requirements-txt -o /tmp/requirements-test.txt
        uv pip install --system --no-config --require-hashes \
          -r /tmp/requirements-test.txt
        uv pip install --system --no-deps -e .
        pytest -n auto --cov=core --cov-report=xml:coverage.xml --cov-report=term -q
```

`python_test` runs `pytest -n auto` (pytest-xdist) on top of the `pytest.ini`
defaults, so the 85 % branch gate applies in CI exactly as it does locally.

### Real-backend integration run

The `integration_test` job (`Integration Tests`) runs `tests/integration/` plus
the real-database modules that live elsewhere, among them
`tests/core/skill_evolution/test_store_postgres.py` and the process-kill chaos
test `tests/chaos/test_durable_process_kill.py`, on Python 3.12 against real
service containers — `pgvector/pgvector:0.8.1-pg16`, `redis:7-alpine` and
`qdrant/qdrant:v1.19.1`, each pinned by digest — after applying the packaged
migrations with `python -m baselith.core.db.migrate`. It runs beside `python_test`, and
`release` waits on both.

| Variable | Effect |
| --- | --- |
| `BASELITH_TEST_REAL_DB=1` | `tests/conftest.py` leaves psycopg unmocked; the Postgres cases run |
| `BASELITH_TEST_REAL_REDIS=1`, `BASELITH_TEST_REDIS_URL` | the Redis event-stream cases run against that URL |
| `BASELITH_TEST_REAL_QDRANT=1` | the Qdrant provider cases run against `VECTORSTORE_HOST`:`VECTORSTORE_PORT` |
| `BASELITH_TEST_INTEGRATION_STRICT=1` | a skip under `tests/integration/` is reported as a failure (`tests/integration/conftest.py`): with every backend up, a skip means broken wiring |

`tests/integration/test_migration_upgrade.py` replays the production upgrade
path. For every revision below head it upgrades a scratch database to that
revision, inserts one row into every core table that exists there, upgrades to
head, and asserts the rows survive and the schema (columns, indexes,
constraints, RLS policies) equals a database that went straight to head. It also
runs `head → base → head`, and statically requires every revision's
`downgrade()` to do something or carry a comment saying why it does not. A new
table must get a row in its `SEEDS` table, or the module fails.

Reproduce the job locally on ports that do not collide with a running stack:

```bash
docker run -d --name it-pg -e POSTGRES_DB=test_db -e POSTGRES_USER=baselith \
  -e POSTGRES_PASSWORD=password -p 55433:5432 pgvector/pgvector:0.8.1-pg16
docker run -d --name it-redis -p 56380:6379 redis:7-alpine
docker run -d --name it-qdrant -p 56334:6333 qdrant/qdrant:v1.19.1

export BASELITH_TEST_REAL_DB=1 BASELITH_TEST_REAL_REDIS=1 BASELITH_TEST_REAL_QDRANT=1 \
  BASELITH_TEST_INTEGRATION_STRICT=1 BASELITH_TEST_REDIS_URL=redis://localhost:56380/0 \
  DB_HOST=localhost DB_PORT=55433 DB_NAME=test_db DB_USER=baselith DB_PASSWORD=password \
  VECTORSTORE_HOST=localhost VECTORSTORE_PORT=56334
python -m baselith.core.db.migrate
pytest tests/integration tests/core/skill_evolution/test_store_postgres.py -m "not slow" --no-cov
```

### Installed-wheel smoke test

`package_smoke` first validates the wheel's contents against the lock-installed
runtime set. That cannot catch a dependency the code imports but
`pyproject.toml` does not declare, so the job then installs the wheel alone into
a fresh venv with plain `pip` — no lock, no hashes — and runs
`scripts/smoke_installed_wheel.py` from a temporary directory: `import baselith`
and `from baselith import *` (from site-packages, never the checkout),
`baselith --help`, `baselith db migrate` against a pgvector service, and an
uvicorn boot of `baselith.core.api.factory:create_app` that must answer `/health` and
`/health/ready` with 200 and the database and Redis up. Run it locally the same
way:

```bash
python -m build --wheel && python -m venv /tmp/v && /tmp/v/bin/pip install dist/*.whl
APP_ENV=development SECRET_KEY=$(openssl rand -hex 32) DB_HOST=localhost DB_PORT=55433 \
  DB_NAME=test_db DB_USER=baselith DB_PASSWORD=password \
  /tmp/v/bin/python scripts/smoke_installed_wheel.py
```

### Nightly jobs

`.github/workflows/nightly.yml` runs at 03:15 UTC (and on
`workflow_dispatch`). Nothing in it gates a merge: a red job is information to
act on in its own change.

| Job | What it answers |
| --- | --- |
| `latest_toolchain` | does the tree still lint and typecheck with the newest ruff and mypy |
| `forward_compat` | does the suite pass on Python 3.13 and 3.14 against `uv.lock` (matrix, `fail-fast: false`) |
| `fresh_resolve_tests` | does the suite pass on 3.12 against freshly resolved dependencies |
| `restore_drill` | does a backup taken the Helm CronJob's way restore into an identical database — see [Nightly restore drill](runbooks.md#nightly-restore-drill-ci) |
| `mutation_testing` | whether more mutants of the security code survive the unit tests than the frozen number |

`mutation_testing` runs `mutmut` (pinned in the job, `3.8.0`) over three
modules: `baselith/core/observability/redaction.py`, `baselith/core/security/secrets.py` and
`baselith/core/guardrails/input_guard.py`, against their own unit tests only. The
scope, the test selection and the pytest flags (`--no-cov`, because the
repository-wide coverage gate cannot pass on a three-module selection) live in
`[tool.mutmut]` in `pyproject.toml`. The job uploads
a `mutation-report` artifact: the counts (`mutmut-cicd-stats.json`), the
per-mutant status (`results.txt`) and every surviving mutant's diff
(`survivors.diff`). A survivor is a change to security code that no test
notices; the fix is the test that kills it.

`scripts/check_mutation_survivors.py` compares the survivors of each module with
`scripts/mutation_survivors_baseline.json` and fails when a module has more. The
numbers only go down: `--update-baseline` lowers them and refuses to raise one.
A run that stopped early fails as well. Of the 33 frozen today, 8 change nothing
observable (an unreachable branch, `"utf-8"` against `"UTF-8"`) and 25 only
reword the classifier prompt, a log line or an error text. No test pins that
wording on purpose: for the prompt it would copy the text without saying whether
the model still understands it. Run it locally the same way:

```bash
pip install mutmut==3.8.0
mutmut run                      # writes ./mutants (gitignored)
mutmut results                  # survivors and untested mutants
mutmut results --all true > results.txt
python scripts/check_mutation_survivors.py results.txt
mutmut show <mutant-name>       # the diff of one mutant
```

---

## Debugging Tests

```bash
# Run with verbose output
pytest tests/ -v

# Stop at first failure
pytest tests/ -x

# Run specific test
pytest tests/unit/core/memory/test_manager.py::test_add_memory_async

# Show print statements
pytest tests/ -s

# Reproduce a random-order failure
pytest --randomly-seed=<seed>
```

---

## Load Testing

A [Locust](https://locust.io) profile (`tests/load/locustfile.py`) drives the
public request paths — health, chat, feedback — at configurable concurrency
against a **running** instance. It is not part of the unit suite.

```bash
pip install -e ".[load]"

# Interactive web UI at http://localhost:8089
BASELITH_API_KEY=sk-... locust -f tests/load/locustfile.py --host http://localhost:8000

# Headless smoke: 50 users, ramp 10/s, 30s
BASELITH_API_KEY=sk-... locust -f tests/load/locustfile.py \
  --host http://localhost:8000 --headless -u 50 -r 10 -t 30s
```

Task weights (health 5 : chat 10 : streamed chat 5 : feedback 2) approximate a
chat-heavy workload; tune them in the locustfile. The streamed task also records
**time to first token** as its own request, `TTFT POST /chat/stream` (type
`TTFT`). Set `BASELITH_PERF_SKIP_CHAT=true` where no LLM provider is reachable,
so chat failures do not swamp the run. The scheduled smoke needs no provider: it
points the real OpenAI provider path at the deterministic stub in
`benchmarks/fake_llm.py` and serves with `python -m benchmarks.serve`
(in-memory retrieval; see [Measuring](performance.md#measuring)). That launcher
needs the `qdrant` extra as well. All simulated users share one API key, so raise
`RATE_LIMIT_USER_PER_MINUTE` (60 by default) on the instance under test, or the
run measures `429` responses. A chat answered with an error message counts as a
failure even when its status is 200. See `tests/load/README.md`.

### Performance budget

The scheduled smoke run (`.github/workflows/perf-smoke.yml`) takes its verdict
from `scripts/check_perf_budget.py`, not from Locust's exit code — that only
reports request failures, so a run that made **zero** requests, or one 50x
slower than the last, both exited 0.

```bash
python scripts/check_perf_budget.py --stats perf_stats.csv --report
```

| Check | Catches |
| --- | --- |
| `min_total_requests` | a backend that never came up, or a profile whose tasks all raised |
| per-endpoint `min_requests` | one path silently dropping out of the mix |
| per-endpoint `p95_ms` | a latency regression |
| per-endpoint `max_failure_ratio` | errors under modest concurrency |
| unbudgeted endpoint | a task added to the profile with no budget behind it |
| `requires_llm` | marks the chat rows; they may be absent from a run made with `--skip-llm` (or `BASELITH_PERF_SKIP_CHAT`), and are held to their budget whenever they are present |

Budgets in `scripts/perf_budget.json` are ceilings set by hand. There is no
`--update-baseline`: a perf budget rewritten from the run that broke it enforces
nothing. They carry wide headroom because a shared runner is noisy — observed
`GET /health` p95 is single-digit milliseconds against a 300 ms budget.

### The smoke is not load evidence

10 users for 60 seconds says the API is alive under modest concurrency. It says
nothing about the concurrency a deployment about to face the public internet
will actually see, and reading it as if it did is the mistake this section
exists to prevent.

Produce the real thing before exposing a deployment, and keep the artifact:

```bash
# Locally, against a running instance — pick numbers you are willing to defend
BASELITH_API_KEY=sk-... locust -f tests/load/locustfile.py \
  --host http://localhost:8000 --headless -u 250 -r 25 -t 15m \
  --only-summary --csv perf
python scripts/check_perf_budget.py --stats perf_stats.csv --report
```

The same run is a click in CI: **Actions → Perf Smoke → Run workflow** takes
`users`, `spawn_rate` and `duration`, defaulting to the weekly smoke's values,
and uploads `perf_*.csv`, `backend.log`, the stub's `fake_llm.log`, the cold-start
probe `perf_startup.json` and the backend's RSS (`perf_rss.txt`) as the artifact. The budget applies
unchanged — its per-endpoint `p95_ms` and `max_failure_ratio` are the checks
that matter at any scale, while `min_requests` is only a floor.

Two things to hold on to while reading any result: chat is answered by a
deterministic stub with in-memory retrieval, so its latency is the framework's
own and says nothing about a real provider's or a vector store's (a run made with
`BASELITH_PERF_SKIP_CHAT` set exercises everything *except* that path); and a
GitHub-hosted runner shares a machine, so it establishes a lower bound, never a
capacity number for your hardware.

## Chaos / Resilience Testing

Fault-injection tests (`tests/chaos/`, marked `chaos`) verify the framework
**degrades gracefully** by exercising the real resilience primitives. These
are part of the normal suite and need no external infrastructure (the
process-kill test [below](#process-death-during-a-durable-run) is the
exception):

| Scenario | Asserts |
| -------- | ------- |
| Circuit breaker | Trips `OPEN` after the failure threshold, fast-rejects without invoking the callee, recovers via `HALF_OPEN` after the reset timeout |
| Fallback chain | Falls through to the next healthy provider; skips providers whose breaker is open; raises when all fail |
| Retry | Rides out transient failures; raises after exhausting attempts |
| Bulkhead | Caps concurrency at the configured limit under a burst |

```bash
# Run only the chaos tests
pytest -m chaos

# Skip them
pytest -m "not chaos"
```

### Process death during a durable run

`tests/chaos/test_durable_process_kill.py` (marked `chaos` and `integration`)
is the one chaos module that needs a real PostgreSQL. It starts a durable
two-step run in a child process (`tests/chaos/_durable_worker.py`) through
`init_checkpoint` and `CheckpointManager.run_step` on `PostgresCheckpointStore`,
with a 3-second lease. Each step's side effect inserts a row tagged with the
process id. The test then `SIGKILL`s the child while it is inside step 2 and
holds the lease, and asserts against the database that:

- the dead owner's lease still refuses a claim (`CheckpointLeaseHeldError`);
- once it expires, a second process resumes the run, replays step 1 from the
  checkpoint without repeating its side effect (exactly one row), and runs
  step 2;
- an owner frozen with `SIGSTOP` that wakes up after another executor took the
  run over cannot run its next side effect or land a write
  (`CheckpointConflictError`), and a save or lease renewal under its stale
  identity is refused as well;
- `resume_interrupted_runs` skips the abandoned run while the lease is live
  and resumes it after the lease expires.

Each case works in its own throwaway schema and takes a few seconds. Without
`BASELITH_TEST_REAL_DB=1` the module skips. The `integration_test` job runs it
with `BASELITH_TEST_INTEGRATION_STRICT=1`, which turns a missing database into
a failure. To run it locally:

```bash
docker run -d --rm --name chaos-pg -e POSTGRES_PASSWORD=postgres \
  -e POSTGRES_DB=baselith -p 55433:5432 pgvector/pgvector:0.8.1-pg16
BASELITH_TEST_REAL_DB=1 BASELITH_TEST_INTEGRATION_STRICT=1 \
  DB_HOST=localhost DB_PORT=55433 DB_NAME=baselith DB_USER=postgres \
  DB_PASSWORD=postgres DB_SSL_MODE=disable \
  python -m pytest tests/chaos/test_durable_process_kill.py --no-cov
docker stop chaos-pg
```

The child processes are POSIX processes driven by signals, so the module needs
a POSIX host (Linux or macOS).
