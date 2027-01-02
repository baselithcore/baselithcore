"""Request shaping for the HuggingFace provider, hosted and local.

Both modes send the conversation as chat messages. The instructions the funnel
adds (the caller's system prompt, tool descriptions, a JSON schema) travel in
the system message, and the model's own chat template decides how they read.
"""

from __future__ import annotations

from collections.abc import Iterator
from threading import Thread
from typing import Any

from baselith.core.services.llm.cost_control import estimate_tokens

__all__ = [
    "chat_messages",
    "chat_parameters",
    "local_parameters",
    "local_prompt",
    "prompt_estimate",
    "stream_local",
    "text_of",
]

_DEFAULT_MAX_TOKENS = 512
_DEFAULT_TEMPERATURE = 0.7


def chat_messages(
    prompt: str, system: str | None = None, json_mode: bool = False
) -> list[dict[str, str]]:
    """The message list for one prompt.

    Args:
        prompt: The user turn.
        system: System prompt; no system message is sent when empty.
        json_mode: Ask for JSON in the user turn (neither mode can enforce it).
    """
    if json_mode:
        prompt = f"{prompt}\n\nRespond with valid JSON only."
    messages = [{"role": "system", "content": system}] if system else []
    return [*messages, {"role": "user", "content": prompt}]


def _value(kwargs: dict[str, Any], name: str, default: Any) -> Any:
    value = kwargs.get(name)
    return default if value is None else value


def chat_parameters(kwargs: dict[str, Any]) -> dict[str, Any]:
    """Sampling parameters for ``InferenceClient.chat_completion``."""
    parameters = {
        "max_tokens": _value(kwargs, "max_tokens", _DEFAULT_MAX_TOKENS),
        "temperature": _value(kwargs, "temperature", _DEFAULT_TEMPERATURE),
    }
    for name in ("top_p", "seed"):
        if kwargs.get(name) is not None:
            parameters[name] = kwargs[name]
    return parameters


def local_parameters(kwargs: dict[str, Any]) -> dict[str, Any]:
    """Generation parameters for a transformers model.

    ``generate`` takes no seed: when one is given it is set on torch, which all
    generations in the process share, so it repeats only while one runs at a
    time. Sampling parameters are left out of a greedy generation, where they
    mean nothing.
    """
    temperature = _value(kwargs, "temperature", _DEFAULT_TEMPERATURE)
    parameters: dict[str, Any] = {
        "max_new_tokens": _value(kwargs, "max_tokens", _DEFAULT_MAX_TOKENS),
        "do_sample": temperature > 0,
    }
    if temperature > 0:
        parameters["temperature"] = temperature
        if kwargs.get("top_p") is not None:
            parameters["top_p"] = kwargs["top_p"]
        if kwargs.get("seed") is not None:
            import torch

            torch.manual_seed(kwargs["seed"])
    return parameters


def local_prompt(
    tokenizer: Any, messages: list[dict[str, str]]
) -> list[dict[str, str]] | str:
    """What to hand a local model: the messages, or their text.

    A base model has no chat template to render messages with, so it gets the
    same content as plain text. Some templates refuse a system message or leave
    it out; there the instructions open the user turn.
    """
    text = "\n\n".join(message["content"] for message in messages)
    if not getattr(tokenizer, "chat_template", None):
        return text
    if messages[0]["role"] == "system" and not _renders_system(tokenizer, messages):
        return [{"role": "user", "content": text}]
    return messages


def _renders_system(tokenizer: Any, messages: list[dict[str, str]]) -> bool:
    """Whether the model's chat template puts the system message in the prompt."""
    try:
        rendered = tokenizer.apply_chat_template(messages, tokenize=False)
    except Exception:  # silent-ok: a template's refusal is the answer asked for
        return False
    return messages[0]["content"].strip() in rendered


def prompt_estimate(messages: list[dict[str, str]]) -> int:
    """Estimated tokens of everything that is sent."""
    return sum(estimate_tokens(message["content"]) for message in messages)


def text_of(generated: Any) -> str:
    """The reply in a pipeline's ``generated_text``, whichever shape it has."""
    if isinstance(generated, list):
        generated = generated[-1] if generated else ""
    if isinstance(generated, dict):
        generated = generated.get("content") or ""
    return str(generated)


def stream_local(
    pipe: Any, messages: list[dict[str, str]], parameters: dict[str, Any]
) -> Iterator[str]:
    """Yield a local model's reply piece by piece.

    ``model.generate`` blocks, so it runs in a thread and hands its text over
    through a streamer. Its failure is raised here: the streamer alone would
    wait for the next piece indefinitely.
    """
    from transformers import TextIteratorStreamer

    tokenizer, model = pipe.tokenizer, pipe.model
    streamer: Any = TextIteratorStreamer(
        tokenizer, skip_prompt=True, skip_special_tokens=True
    )
    prompt = local_prompt(tokenizer, messages)
    if isinstance(prompt, str):
        inputs = tokenizer(prompt, return_tensors="pt")
    else:
        inputs = tokenizer.apply_chat_template(
            prompt, add_generation_prompt=True, return_dict=True, return_tensors="pt"
        )
    arguments = {**parameters, "streamer": streamer, **inputs.to(model.device)}
    failures: list[BaseException] = []

    def generate() -> None:
        try:
            model.generate(**arguments)
        except BaseException as exc:
            failures.append(exc)
            streamer.end()

    thread = Thread(target=generate)
    thread.start()
    yield from (piece for piece in streamer if piece)
    thread.join()
    if failures:
        raise failures[0]
