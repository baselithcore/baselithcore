"""Say which request parameters a model is not sent.

A parameter with no counterpart in a provider's API cannot be honoured, and
sending it fails the whole request. Leaving it out is right; leaving it out
without a word is not, because the caller then reads an effect that is not
there (a ``seed`` that does not make answers repeat).
"""

from __future__ import annotations

from collections.abc import Iterable

from baselith.core.observability.logging import get_logger

__all__ = ["report_unsupported"]

logger = get_logger(__name__)

#: Reported already, so a parameter set on every call is logged once.
_reported: set[tuple[str, str, str]] = set()


def report_unsupported(provider: str, model: str, names: Iterable[str]) -> None:
    """Log, once per model and parameter, that the request goes out without it.

    Args:
        provider: The provider's name, as configured.
        model: The model the request is for.
        names: The parameters left out.
    """
    for name in names:
        if (provider, model, name) in _reported:
            continue
        _reported.add((provider, model, name))
        logger.warning(
            "llm_parameter_not_supported",
            extra={"provider": provider, "model": model, "parameter": name},
        )
