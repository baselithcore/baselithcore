"""How the Gemini provider configures the google-genai client.

Lives beside ``gemini_provider`` (which sits near the module size cap) and is
small enough to be tested against the real SDK without a network call.
"""

from __future__ import annotations

from typing import Any, Final

#: The API version every request goes to. google-genai 1.x and 2.x default to
#: ``v1beta``; 3.0 changed the default to ``v1``, which does not serve the
#: ``-preview`` model ids. Naming it here keeps the provider on the same API
#: whichever SDK release the deployment resolves.
GEMINI_API_VERSION: Final = "v1beta"


def gemini_http_options(request_timeout: float) -> dict[str, Any]:
    """The ``http_options`` of the google-genai client.

    Args:
        request_timeout: Per-request deadline in seconds.

    Returns:
        The options dict: the deadline in milliseconds (the SDK's unit) and
        the pinned :data:`GEMINI_API_VERSION`.
    """
    return {
        "timeout": int(request_timeout * 1000),
        "api_version": GEMINI_API_VERSION,
    }


__all__ = ["GEMINI_API_VERSION", "gemini_http_options"]
