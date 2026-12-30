"""Neutral history to Responses ``input`` items (pure, no client, no SDK).

The Responses API takes a flat list of *items* rather than role-tagged
messages: a ``message``, a ``function_call`` the model made, the
``function_call_output`` that answers it, and the ``reasoning`` items a
reasoning model emits. A stateless call (``store=false``) has to send back
every item the model produced, in the order it produced them, or the model
loses the reasoning that led to its tool call.

That is what the **carrier** is for. When the provider reads a response it
stores the turn's complete ``output`` list in one neutral
:class:`~baselith.core.services.llm._message_types.ThinkingBlock` whose payload
has the type :data:`CARRIER_TYPE`. On the next request :func:`to_responses_input`
sends those items verbatim and skips the message's own text and tool blocks
(they describe the same items). Without a carrier — stripped by compaction,
rebuilt from durable turns, or produced by another provider — the turn is
rebuilt from its neutral blocks: always valid, and it loses only the reasoning.

A carrier is replayed only to the model that produced it: reasoning items are
bound to a model family, so a fallback stage or a model switch rebuilds the turn
instead of sending items the next model may reject. A thinking block of any
other type (Anthropic's) is not ours to send and is ignored.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Sequence
from typing import Any

from baselith.core.services.llm._message_mapping import _openai_result_content
from baselith.core.services.llm._message_types import (
    ContentBlock,
    ImageBlock,
    Message,
    TextBlock,
    ThinkingBlock,
    ToolResultBlock,
    ToolUseBlock,
)

__all__ = ["CARRIER_TYPE", "carrier_payload", "to_responses_input"]

#: ``ThinkingBlock.payload["type"]`` of a block holding replayable Responses
#: output items. Anthropic's payload types are ``thinking``/``redacted_thinking``.
CARRIER_TYPE = "responses_output"


def carrier_payload(items: list[dict[str, Any]], model: str) -> dict[str, Any]:
    """The payload of the carrier block for one response.

    Args:
        items: The response's ``output`` items as JSON-ready dicts, exactly as
            the API returned them.
        model: The model the request *asked for* (not the snapshot name the
            response reports), which is what a later request is compared with.

    Returns:
        The payload for a :class:`ThinkingBlock`.
    """
    return {"type": CARRIER_TYPE, "model": model, "items": items}


def _carrier_items(message: Message, model: str) -> list[dict[str, Any]] | None:
    """The replayable items of *message*, when it holds a usable carrier.

    A carrier written for another model (or one whose items are not a list) is
    not used: the caller rebuilds from the neutral blocks instead.
    """
    for block in message.content:
        if not isinstance(block, ThinkingBlock):
            continue
        payload = block.payload
        if payload.get("type") != CARRIER_TYPE:
            continue
        items = payload.get("items")
        if not isinstance(items, list) or not items:
            continue
        if payload.get("model") not in (None, model):
            continue
        return [item for item in items if isinstance(item, dict)]
    return None


def _image_url(block: ImageBlock) -> str:
    """The ``image_url`` of an image: a data URL for inline bytes, else its URL."""
    if block.data:
        return f"data:{block.media_type};base64,{block.data}"
    return block.url or ""


def _user_content(blocks: Sequence[ContentBlock]) -> list[dict[str, Any]]:
    """User ``input_text``/``input_image`` parts for the text and image blocks."""
    parts: list[dict[str, Any]] = []
    for block in blocks:
        if isinstance(block, TextBlock):
            parts.append({"type": "input_text", "text": block.text})
        elif isinstance(block, ImageBlock):
            url = _image_url(block)
            if url:
                parts.append({"type": "input_image", "image_url": url})
    return parts


def _function_call(block: ToolUseBlock) -> dict[str, Any]:
    """One neutral tool call as a ``function_call`` input item.

    No item ``id``: it is optional on input, and an invented ``fc_`` id would be
    a value the server never issued.
    """
    return {
        "type": "function_call",
        "call_id": block.id,
        "name": block.name,
        # A JSON *string*; sorted keys keep a replayed turn byte-stable.
        "arguments": json.dumps(block.input, ensure_ascii=False, sort_keys=True),
    }


def _assistant_items(message: Message, model: str) -> list[dict[str, Any]]:
    """Items for one assistant turn: the carrier verbatim, else rebuilt."""
    replay = _carrier_items(message, model)
    if replay is not None:
        # Copied: the SDK and the caller must never be able to mutate the
        # stored carrier through the request they were handed.
        return copy.deepcopy(replay)
    items: list[dict[str, Any]] = []
    text = message.text
    if text:
        items.append({"role": "assistant", "content": text})
    items.extend(_function_call(use) for use in message.tool_uses)
    return items


def _user_items(message: Message) -> list[dict[str, Any]]:
    """Items for one user turn: tool results first, then any text or image."""
    items: list[dict[str, Any]] = [
        {
            "type": "function_call_output",
            "call_id": block.tool_use_id,
            # The same ``is_error`` convention every message-only provider
            # uses: the flag has no field of its own, so it is folded into
            # the text rather than dropped.
            "output": _openai_result_content(block),
        }
        for block in message.content
        if isinstance(block, ToolResultBlock)
    ]
    extras = [b for b in message.content if not isinstance(b, ToolResultBlock)]
    content = _user_content(extras)
    if content:
        items.append({"role": "user", "content": content})
    return items


def to_responses_input(messages: list[Message], model: str) -> list[dict[str, Any]]:
    """Render a neutral history as the Responses ``input`` item list.

    Args:
        messages: Conversation so far, oldest first.
        model: The model the request is for; decides whether a stored carrier
            may be replayed.

    Returns:
        list[dict]: The ``input`` items. A turn that renders to nothing (empty
        content) is omitted, as the API rejects an empty message.
    """
    items: list[dict[str, Any]] = []
    for message in messages:
        if message.role == "assistant":
            items.extend(_assistant_items(message, model))
        else:
            items.extend(_user_items(message))
    return items
