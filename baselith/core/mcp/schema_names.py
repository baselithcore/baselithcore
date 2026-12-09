"""Which property names an MCP tool schema may show a model.

A property name is text the server chose for the model to read, so it is bounded
and plain. It is also a key of the ``input_schema`` that is sent, unchanged, to
the model provider, and the providers are stricter than JSON Schema: Anthropic's
Messages API rejects the **whole request** (HTTP 400) when any property key falls
outside letters, digits, ``_`` and ``-`` (and, depending on the API version, ``.``)
or is longer than 64 characters. A single ``$filter`` or ``@odata.type`` shown to
the model would therefore stop every call of the conversation, not just the tool.

A name is valid when it is 1 to :data:`NAME_CHARS` word characters (letters of any
script, digits, ``_``) or ``-`` or ``.``. Anything else is dropped, and when a dropped property
was ``required`` the cleaner logs one WARNING so the operator can see that the tool
cannot be offered faithfully (see :mod:`baselith.core.mcp.schema_clean`).

This is deliberately the narrow class. Offering such a tool faithfully needs a
reversible alias of the parameter name between what the model sees and what the
server receives; until that exists, an explicit warning beats a request the
provider refuses.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Final

__all__ = ["NAME_CHARS", "valid_name"]

NAME_CHARS: Final = 64

_NAME: Final = re.compile(rf"[\w.\-]{{1,{NAME_CHARS}}}")


def valid_name(name: object) -> bool:
    """Whether *name* is a property name every model provider accepts.

    Also refuses a name NFKC would rewrite (full-width and other compatibility
    look-alikes of an ASCII letter).
    """
    return (
        isinstance(name, str)
        and _NAME.fullmatch(name) is not None
        and unicodedata.normalize("NFKC", name) == name
    )
