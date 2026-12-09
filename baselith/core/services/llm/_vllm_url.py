"""Pure vLLM constants and URL handling, free of any provider import.

The endpoint registry and the startup preflight only need to *normalise a URL*
and name the keyless placeholder. They used to import both from
:mod:`baselith.core.services.llm.providers.vllm_provider`, whose own imports
reach the OpenAI SDK — so every boot paid ~170 ms and ~19 MB for an SDK whatever
provider was configured. Both now live here; ``vllm_provider`` re-exports them,
so the public import path is unchanged.
"""

from __future__ import annotations

from urllib.parse import urlsplit, urlunsplit

__all__ = ["VLLM_NO_KEY", "normalize_vllm_base_url"]

#: Placeholder key for a server started without ``--api-key``. The SDK refuses
#: an empty key; vLLM ignores the header entirely when it has none configured.
VLLM_NO_KEY = "EMPTY"


def normalize_vllm_base_url(url: str) -> str:
    """The OpenAI-compatible root of a vLLM server.

    Operators paste either the server (``http://gpu:8000``) or the API root
    (``http://gpu:8000/v1``); the SDK needs the latter, and a missing ``/v1``
    turns every call into a 404 that reads like a wrong model name.

    Args:
        url: The configured endpoint.

    Returns:
        str: The endpoint ending in ``/v1``, without a trailing slash.
    """
    parts = urlsplit(url.strip())
    path = parts.path.rstrip("/")
    if not path.endswith("/v1"):
        path = f"{path}/v1"
    return urlunsplit((parts.scheme, parts.netloc, path, parts.query, ""))
