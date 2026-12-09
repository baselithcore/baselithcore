"""The task-queue Redis URL must never leak its password through serialization.

``StorageConfig`` and ``RedisCacheConfig`` redact ``user:password@`` from every
serialization surface, but ``TaskQueueConfig`` (the same ``QUEUE_REDIS_URL``,
loaded separately by the producers, the worker and the monitor) printed an
embedded Redis password verbatim in ``repr()`` and every dump, which is
exactly what lands in a Sentry frame or a debug breadcrumb.
"""

from __future__ import annotations

import pytest

from baselith.core.config.task_queue import TaskQueueConfig

_PASSWORD = "sup3r-s3cret-pw"
_URL = f"redis://:{_PASSWORD}@queue.internal:6379/2"
_PREFIXED_URL = f"redis://worker:{_PASSWORD}@queue.internal:6379/3"


@pytest.fixture(autouse=True)
def _isolated_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("QUEUE_REDIS_URL", raising=False)
    monkeypatch.delenv("TASK_QUEUE_REDIS_URL", raising=False)


def _config() -> TaskQueueConfig:
    return TaskQueueConfig(QUEUE_REDIS_URL=_URL)


def _prefixed_config() -> TaskQueueConfig:
    return TaskQueueConfig(redis_url=_PREFIXED_URL)


@pytest.mark.parametrize("build", [_config, _prefixed_config])
@pytest.mark.parametrize("surface", ["repr", "str", "model_dump", "model_dump_json"])
def test_credential_never_serialized(build, surface: str) -> None:
    cfg = build()
    rendered = {
        "repr": lambda: repr(cfg),
        "str": lambda: str(cfg),
        "model_dump": lambda: str(cfg.model_dump()),
        "model_dump_json": cfg.model_dump_json,
    }[surface]()
    assert _PASSWORD not in rendered


def test_redacted_dump_keeps_the_host_for_diagnosis() -> None:
    dumped = _config().model_dump()
    assert "queue.internal" in dumped["queue_redis_url"]
    assert _PASSWORD not in dumped["queue_redis_url"]


def test_consumers_still_get_the_real_url_through_the_accessor() -> None:
    assert _config().get_redis_url() == _URL
    assert _prefixed_config().get_redis_url() == _PREFIXED_URL


def test_attribute_access_keeps_the_usable_url() -> None:
    assert _config().queue_redis_url == _URL
    assert _prefixed_config().redis_url == _PREFIXED_URL


def test_a_url_without_credentials_is_untouched() -> None:
    cfg = TaskQueueConfig(QUEUE_REDIS_URL="redis://queue.internal:6379/2")
    assert cfg.model_dump()["queue_redis_url"] == "redis://queue.internal:6379/2"
    assert "redis://queue.internal:6379/2" in repr(cfg)


def test_unset_urls_stay_none_in_dumps() -> None:
    dumped = TaskQueueConfig().model_dump()
    assert dumped["redis_url"] is None
    assert dumped["queue_redis_url"] is None
