"""What the semantic response cache may match on, for the text path.

Split out of ``_generation`` for the module size cap. Two decisions live here:

* :func:`semantic_namespace` — the bucket a completion is cached in, a hash
  of every input other than the prompt that changes the answer;
* :func:`carries_external_content` — whether the prompt embeds retrieved or
  external content, in which case the similarity tiers must not run at all.

The second exists because the similarity tiers compare *whole prompts*. A RAG
prompt is history plus retrieved chunks plus a short question, so two
different questions over the same chunks are near-identical text: the word
n-gram tier can score them above its 0.8 Jaccard threshold, the embedding
tier measured a cosine of 0.97 for such a pair, and one question is served
the other's answer. The exact
response cache keys on the whole prompt, context included, so it still serves
a verbatim repeat; only the approximate match is withheld.
"""

from __future__ import annotations

import hashlib

__all__ = ["carries_external_content", "semantic_namespace"]


def semantic_namespace(
    *,
    model: str,
    json_mode: bool,
    system_prompt: str | None,
    temperature: float | None,
    max_tokens: int | None,
    effort: str | None,
) -> str:
    """Hash of every non-prompt input that changes the completion.

    The semantic cache matches on prompt similarity alone, so without this
    namespace two callers with the same prompt but a different system prompt,
    model or sampling config were served each other's answers. Mirrors the
    inputs of ``_generation._build_cache_key``, minus the prompt itself.

    Args:
        model: The resolved model id.
        json_mode: Whether JSON output was requested.
        system_prompt: The system prompt, if any.
        temperature: The sampling temperature, if any.
        max_tokens: The output cap, if any.
        effort: The thinking effort tier, if any.

    Returns:
        str: A 16-hex-character namespace.
    """
    material = "\x1f".join(
        (
            model,
            repr(json_mode),
            system_prompt or "",
            repr(temperature),
            repr(max_tokens),
            effort or "",
        )
    )
    return hashlib.sha256(material.encode()).hexdigest()[:16]


def carries_external_content(prompt: str) -> bool:
    """Whether *prompt* embeds retrieved or external content.

    Every framework path that puts retrieved chunks, prior conversation turns
    or tool output into a prompt seals them in the untrusted-content envelope
    (:func:`baselith.core.orchestration.tool_output.wrap_untrusted`), so the
    envelope's opening marker is the signal. A user who types the marker into
    a plain question only loses the approximate cache for that call.

    Args:
        prompt: The prompt about to be sent.

    Returns:
        bool: True when the similarity tiers must be skipped for *prompt*.
    """
    # Lazy: orchestration imports this service package.
    from baselith.core.orchestration.tool_output import UNTRUSTED_OPEN_PREFIX

    return UNTRUSTED_OPEN_PREFIX in prompt
