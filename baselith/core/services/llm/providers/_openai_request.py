"""Request/response shaping for the OpenAI provider.

Two corrections live here:

* **Token cap.** Chat Completions moved to ``max_completion_tokens``; the
  reasoning models reject ``max_tokens`` outright, and the parameter is
  accepted universally now, so every call translates. Sending the old name was
  an HTTP 400 on exactly the models a caller is most likely to reach for.
* **Usage.** ``usage.total_tokens`` alone cannot be priced: cached prompt
  tokens are counted *inside* ``prompt_tokens`` at a fraction of the rate.
  :func:`extract_usage` splits them out, and keeps the reported total for the
  degraded case where a server sends nothing else.

Kept out of the provider module for the file-size cap; pure functions, so they
test without a client. The one exception is :func:`stream_chat_chunks`, which
opens the text stream for every provider speaking this protocol and hands its
chunks back as the plain ``dict`` each was decoded into.
"""

from __future__ import annotations

import re
from collections.abc import AsyncGenerator
from types import SimpleNamespace
from typing import Any

from baselith.core.resilience.dependency_timeout import restart_dependency_timeout
from baselith.core.services.llm.providers._unsupported import report_unsupported
from baselith.core.services.llm.usage import Usage, reported_model

__all__ = [
    "RESERVED_KWARGS",
    "apply_reasoning_defaults",
    "extract_usage",
    "first_delta",
    "prompt_messages",
    "refusal_of",
    "request_kwargs",
    "stream_chat_chunks",
    "token_cap",
]

#: Kwargs the provider interprets itself, or that belong to another provider's
#: surface. Chat Completions rejects unknown fields, so these must be stripped.
RESERVED_KWARGS = frozenset(
    {
        "system",
        "json_mode",
        "effort",
        "thinking_budget",
        "allow_refusal",
        "usage_sink",
        "betas",
        "max_tokens",
        "max_completion_tokens",
    }
)


def _coerce_int(value: Any) -> int:
    """Non-negative int, or 0 for ``None``/mocks/non-numeric values."""
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return max(value, 0)


def token_cap(kwargs: dict[str, Any]) -> int:
    """The caller's output cap, under either spelling (0 when unset).

    Args:
        kwargs: Caller kwargs.

    Returns:
        int: The positive cap, or 0 when the caller set none.
    """
    return _coerce_int(kwargs.get("max_completion_tokens", kwargs.get("max_tokens")))


#: Families that predate reasoning models; Chat Completions answers 400
#: ("Unrecognized request argument") when sent ``reasoning_effort``.
_NON_REASONING = re.compile(r"^(ft:)?(gpt-[34]|chatgpt)", re.IGNORECASE)

#: Reasoning families; they answer 400 to any ``temperature`` but the default 1.
#: Matched positively so an unknown model behind a compatible endpoint keeps
#: the temperature its caller chose.
_REASONING = re.compile(r"^(ft:)?(o\d|gpt-[5-9])", re.IGNORECASE)


def apply_reasoning_defaults(
    request: dict[str, Any], model: str, reasoning_effort: str | None
) -> dict[str, Any]:
    """Fit *request* to what *model* accepts, in place.

    Args:
        request: The Chat Completions request being built.
        model: Target model id.
        reasoning_effort: Effort to send; skipped for non-reasoning families.

    Returns:
        dict: *request*, with ``reasoning_effort`` set where the model takes it
        and a non-default ``temperature`` left out, with a warning, for
        reasoning models.
    """
    if reasoning_effort and not _NON_REASONING.match(model):
        request.setdefault("reasoning_effort", reasoning_effort)
    if _REASONING.match(model) and request.get("temperature", 1) != 1:
        del request["temperature"]
        report_unsupported("openai", model, ["temperature"])
    return request


def request_kwargs(
    kwargs: dict[str, Any],
    reasoning_effort: str | None = None,
    model: str = "",
) -> dict[str, Any]:
    """Forwardable kwargs, with the output cap under its current name.

    Args:
        kwargs: Caller kwargs.
        reasoning_effort: Provider-level default for the ``reasoning_effort``
            request field (``none``/``low``/...). A caller-supplied
            ``reasoning_effort`` wins; ``None`` sends nothing. Not applied to
            non-reasoning families (gpt-3/gpt-4/chatgpt).
        model: Target model id, used to skip the default where it is rejected.

    Returns:
        dict: Everything safe to pass to ``chat.completions.create``, with
        ``max_tokens`` (or an explicit ``max_completion_tokens``) rendered as
        ``max_completion_tokens``.
    """
    out = {k: v for k, v in kwargs.items() if k not in RESERVED_KWARGS}
    cap = token_cap(kwargs)
    if cap > 0:
        out["max_completion_tokens"] = cap
    if "reasoning_effort" in out:
        reasoning_effort = None  # the caller's own value goes through as given
    return apply_reasoning_defaults(out, model, reasoning_effort)


def _usage_view(raw: dict[str, Any]) -> SimpleNamespace:
    """A decoded ``usage`` object, readable by attribute like the SDK's model.

    One accounting rule (:meth:`Usage.from_openai`) then serves both shapes,
    instead of a second copy of the cached-token arithmetic for dicts.
    """
    details = raw.get("prompt_tokens_details")
    nested = SimpleNamespace(**details) if isinstance(details, dict) else None
    return SimpleNamespace(**{**raw, "prompt_tokens_details": nested})


def extract_usage(response: Any) -> tuple[Usage, int]:
    """Split the response's usage, and keep the total it reported.

    Args:
        response: A chat completion carrying ``usage`` — the SDK's object, or
            a streamed chunk as the ``dict`` it was decoded into.

    Returns:
        tuple: the metered :class:`Usage` (empty when the server sent no
        per-bucket counts, with the model the response names) and ``usage.total_tokens`` (0 when absent).
    """
    if isinstance(response, dict):
        raw = response.get("usage")
        if isinstance(raw, dict):
            raw = _usage_view(raw)
    else:
        raw = getattr(response, "usage", None)
    model = reported_model(response)
    if raw is None:
        return Usage(response_model=model), 0
    return Usage.from_openai(raw, model=model), _coerce_int(
        getattr(raw, "total_tokens", 0)
    )


def prompt_messages(prompt: str, system: str = "") -> list[dict[str, str]]:
    """The message list for a single-prompt call.

    Args:
        prompt: The user turn.
        system: System prompt; no ``system`` message is sent when empty.

    Returns:
        list: The optional ``system`` message, then the ``user`` message.
    """
    messages: list[dict[str, str]] = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})
    return messages


async def stream_chat_chunks(
    client: Any, **create_kwargs: Any
) -> AsyncGenerator[dict[str, Any], None]:
    """Stream one chat completion as plain decoded chunks.

    By default the SDK builds a typed model out of every chunk — about half
    the CPU a text stream spends per token — to expose fields this path never
    reads. Asking for ``object`` instead keeps the same HTTP client, the same
    event decoding and the same in-stream error handling, and skips only that
    construction.

    The response is closed when this generator is: on exhaustion, on an error,
    and when the consumer stops early — close it (``contextlib.aclosing``)
    rather than drop it, so the connection is released at once.

    Args:
        client: An ``AsyncOpenAI`` client.
        **create_kwargs: ``chat.completions.create`` arguments (``model``,
            ``messages``, ...). ``stream`` and ``stream_options`` are set here.

    Yields:
        dict: One chunk as decoded from the wire. An event whose payload is not
        a JSON object is dropped.

    Raises:
        openai.OpenAIError: As ``chat.completions.create`` raises it — a
            failed request before the first chunk, an ``error`` event after.
    """
    # Imported on first use: this module shapes requests for callers that
    # never open a stream, and must not pull the SDK in for them.
    from openai import AsyncStream

    async with client.chat.completions.with_streaming_response.create(
        stream=True,
        # Ask for the terminal usage chunk so the final count is the
        # provider's exact billing figure, not a tokenizer estimate.
        stream_options={"include_usage": True},
        **create_kwargs,
    ) as response:
        stream = await response.parse(to=AsyncStream[object])
        async for chunk in stream:
            restart_dependency_timeout()
            if isinstance(chunk, dict):
                yield chunk


def first_delta(chunk: dict[str, Any]) -> dict[str, Any] | None:
    """The first choice's delta in a streamed chunk.

    Args:
        chunk: One chunk from :func:`stream_chat_chunks`.

    Returns:
        The delta — empty when the choice carries none — or ``None`` for a
        chunk without choices, as the usage chunk that ends a stream is.
    """
    choices = chunk.get("choices")
    if not choices or not isinstance(choices, list):
        return None
    first = choices[0]
    delta = first.get("delta") if isinstance(first, dict) else None
    return delta if isinstance(delta, dict) else {}


def refusal_of(message: Any) -> str | None:
    """The assistant's refusal text, when the model declined to answer.

    OpenAI reports a refusal as a dedicated field on the message rather than
    as a finish reason, so it has to be read separately to be mapped onto the
    same neutral stop reason as Anthropic's.
    """
    refusal = getattr(message, "refusal", None)
    return refusal if isinstance(refusal, str) and refusal.strip() else None
