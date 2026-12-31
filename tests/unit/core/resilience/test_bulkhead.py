"""``Bulkhead`` is a library primitive: its limit is checked, its default is documented.

Nothing in the framework wraps a call in one, so the only thing that can go wrong
is the primitive itself. A limit below one used to build a semaphore that never
admits anything — a hang that looks like a slow dependency — and the config
field that supplies the default did not say that nothing else reads it.
"""

from __future__ import annotations

import asyncio
import functools
import warnings

import pytest

from baselith.core.config.resilience import ResilienceConfig
from baselith.core.resilience.bulkhead import Bulkhead


@pytest.mark.parametrize("limit", [0, -1])
def test_a_limit_below_one_is_refused_instead_of_hanging(limit: int) -> None:
    with pytest.raises(ValueError, match="at least 1"):
        Bulkhead(max_concurrent=limit, name="refused")


def test_the_refused_configured_default_names_the_bulkhead(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("RESILIENCE_BULKHEAD_MAX_CONCURRENT", "0")
    config = ResilienceConfig()
    monkeypatch.setattr(
        "baselith.core.resilience.bulkhead.get_resilience_config", lambda: config
    )

    with pytest.raises(ValueError, match="'from-config'"):
        Bulkhead(name="from-config")


def test_an_omitted_limit_comes_from_the_resilience_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("RESILIENCE_BULKHEAD_MAX_CONCURRENT", "7")
    config = ResilienceConfig()
    monkeypatch.setattr(
        "baselith.core.resilience.bulkhead.get_resilience_config", lambda: config
    )

    assert Bulkhead().max_concurrent == 7
    assert Bulkhead(max_concurrent=3).max_concurrent == 3


def test_the_config_field_says_who_reads_it() -> None:
    description = ResilienceConfig.model_fields["bulkhead_max_concurrent"].description

    assert description is not None
    assert "Bulkhead()" in description
    assert "no request path" in description


async def test_concurrency_never_exceeds_the_limit() -> None:
    bulkhead = Bulkhead(max_concurrent=2, name="cap")
    running = peak = 0

    @bulkhead
    async def work() -> None:
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.01)
        running -= 1

    await asyncio.gather(*(work() for _ in range(8)))

    assert peak == 2
    assert bulkhead.available == 2


async def test_a_partial_of_a_coroutine_function_is_accepted_without_warning() -> None:
    # ``asyncio.iscoroutinefunction`` is deprecated from Python 3.14 and the
    # decorator now asks ``inspect`` instead; both accept a partial.
    async def echo(value: int, *, scale: int) -> int:
        return value * scale

    bulkhead = Bulkhead(max_concurrent=1)
    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        wrapped = bulkhead(functools.partial(echo, scale=3))  # type: ignore[arg-type]

    assert await wrapped(2) == 6
