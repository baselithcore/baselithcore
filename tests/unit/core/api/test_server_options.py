"""Worker recycling and the access-log switch, read once for every entry point."""

from __future__ import annotations

import pytest

from baselith.core.api import server_options as opts


def test_nothing_set_changes_nothing() -> None:
    assert opts.worker_recycling_options(4, {}) == {}
    assert opts.access_log_enabled({}) is True


def test_recycling_is_honoured_with_several_workers() -> None:
    env = {
        opts.LIMIT_MAX_REQUESTS_ENV: "5000",
        opts.LIMIT_MAX_REQUESTS_JITTER_ENV: "500",
    }

    assert opts.worker_recycling_options(4, env) == {
        "limit_max_requests": 5000,
        "limit_max_requests_jitter": 500,
    }


def test_jitter_alone_does_nothing() -> None:
    assert (
        opts.worker_recycling_options(4, {opts.LIMIT_MAX_REQUESTS_JITTER_ENV: "9"})
        == {}
    )


@pytest.mark.parametrize("workers", [1, 0])
def test_a_single_worker_ignores_the_limit_and_says_so(
    workers: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One worker has no supervisor: the limit would end the container."""
    warned: list[str] = []
    monkeypatch.setattr(
        opts.logger, "warning", lambda msg, *a, **_k: warned.append(msg % a)
    )

    assert (
        opts.worker_recycling_options(workers, {opts.LIMIT_MAX_REQUESTS_ENV: "100"})
        == {}
    )
    assert any("one worker" in line for line in warned)


@pytest.mark.parametrize("raw", ["abc", "-5", "1.5", "0", "  "])
def test_a_malformed_or_zero_limit_is_ignored(raw: str) -> None:
    assert opts.worker_recycling_options(4, {opts.LIMIT_MAX_REQUESTS_ENV: raw}) == {}


def test_a_malformed_jitter_keeps_the_limit() -> None:
    env = {opts.LIMIT_MAX_REQUESTS_ENV: "100", opts.LIMIT_MAX_REQUESTS_JITTER_ENV: "x"}

    assert opts.worker_recycling_options(2, env) == {"limit_max_requests": 100}


def test_jitter_is_dropped_when_uvicorn_cannot_take_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(opts, "_jitter_supported", lambda: False)
    env = {opts.LIMIT_MAX_REQUESTS_ENV: "100", opts.LIMIT_MAX_REQUESTS_JITTER_ENV: "10"}

    assert opts.worker_recycling_options(2, env) == {"limit_max_requests": 100}


def test_the_options_are_accepted_by_the_installed_uvicorn() -> None:
    """The returned names must be real ``uvicorn.run`` arguments."""
    import inspect

    import uvicorn

    env = {opts.LIMIT_MAX_REQUESTS_ENV: "100", opts.LIMIT_MAX_REQUESTS_JITTER_ENV: "10"}
    accepted = inspect.signature(uvicorn.Config).parameters

    assert set(opts.worker_recycling_options(2, env)) <= set(accepted)


@pytest.mark.parametrize("raw", ["false", "FALSE", "0", "no", "Off", " off "])
def test_access_log_can_be_switched_off(raw: str) -> None:
    assert opts.access_log_enabled({opts.ACCESS_LOG_ENV: raw}) is False


@pytest.mark.parametrize("raw", ["true", "1", "yes", "on", "", "anything"])
def test_access_log_stays_on_for_everything_else(raw: str) -> None:
    assert opts.access_log_enabled({opts.ACCESS_LOG_ENV: raw}) is True


@pytest.mark.parametrize(
    ("env", "reload", "expected"),
    [
        ({}, False, 1),
        ({"WEB_CONCURRENCY": "4"}, False, 4),
        ({"WEB_CONCURRENCY": "4"}, True, 1),
        ({"WEB_CONCURRENCY": "lots"}, False, 1),
        ({"WEB_CONCURRENCY": "0"}, False, 1),
    ],
)
def test_resolve_workers(env: dict[str, str], reload: bool, expected: int) -> None:
    assert opts.resolve_workers(env, reload=reload) == expected
