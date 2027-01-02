"""Request and usage mapping for the Ollama provider.

One definition for the three calls the provider makes (text, stream and
structured): a parameter mapped in one of them only is a parameter the other
two drop.
"""

from __future__ import annotations

from typing import Any

from baselith.core.services.llm.usage import Usage, reported_model

__all__ = ["chat_messages", "chat_options", "usage_from_ollama"]

#: Neutral parameter -> Ollama ``options`` key.
_OPTIONS = {
    "temperature": "temperature",
    "max_tokens": "num_predict",
    "top_p": "top_p",
    "seed": "seed",
}


def chat_messages(prompt: str, system: str | None) -> list[dict[str, Any]]:
    """The message list for one prompt, with its system message if any."""
    messages: list[dict[str, Any]] = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})
    return messages


def chat_options(kwargs: dict[str, Any]) -> dict[str, Any]:
    """The ``options`` argument as keyword arguments, empty when none is set."""
    options = {
        key: kwargs[name]
        for name, key in _OPTIONS.items()
        if kwargs.get(name) is not None
    }
    return {"options": options} if options else {}


def usage_from_ollama(response: Any) -> Usage:
    """The token counts a reply carries and its model; no counts when unmetered.

    Ollama omits ``prompt_eval_count`` for a prompt it served from its cache.
    Such a reply is not a full record, so it counts as unmetered.
    """
    counts = []
    for name in ("prompt_eval_count", "eval_count"):
        value = (
            response.get(name)
            if isinstance(response, dict)
            else getattr(response, name, None)
        )
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            return Usage(response_model=reported_model(response))
        counts.append(value)
    return Usage(
        input_tokens=counts[0],
        output_tokens=counts[1],
        response_model=reported_model(response),
    )
