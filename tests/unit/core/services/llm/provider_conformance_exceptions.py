"""What a provider cannot do, and why. Read by ``test_provider_conformance``.

Every other provider passes every check. An entry here means the check is
expected to fail for that provider, and an entry for something that works fails
the suite, so the table cannot outlive its reasons. Raise ``TABLE_VERSION``
with every change to the table.

A parameter listed here is one the provider has no field for. It must say so
(``llm_parameter_not_supported``); the suite checks that too.
"""

from __future__ import annotations

TABLE_VERSION = 2

#: (target, capability) -> reason.
EXCEPTIONS: dict[tuple[str, str], str] = {
    ("anthropic", "seed"): "the Messages API has no seed",
    ("anthropic_modern", "seed"): "the Messages API has no seed",
    ("anthropic_modern", "temperature"): "the family rejects sampling parameters",
    ("anthropic_modern", "top_p"): "the family rejects sampling parameters",
    ("ollama", "retry_after"): "the SDK's error carries no response headers",
    ("openai_reasoning", "temperature"): "the family accepts the default only",
    ("openai_responses", "seed"): "the Responses API has no seed",
    ("huggingface", "structured"): "no tool-calling API; the service prompts for it",
    ("huggingface_local", "structured"): "no tool-calling API; the service prompts",
    ("huggingface_local", "http_errors"): "runs in this process; no HTTP status",
    ("huggingface_local", "retry_after"): "runs in this process; no HTTP headers",
    ("huggingface_local", "response_model"): "the pipeline names no model",
    ("huggingface_local", "usage"): "the pipeline reports no counts; estimated",
    ("huggingface_local", "release"): "a local generation runs to its end",
    ("huggingface_local", "silence"): "the model hands over nothing but text",
}
