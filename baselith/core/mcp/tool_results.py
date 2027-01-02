"""Shaping what a tool returned into a ``tools/call`` result.

Split from :mod:`baselith.core.mcp.tool_handlers` (module size cap).
"""

from __future__ import annotations

import json
from typing import Any

from baselith.core.observability.logging import get_logger

logger = get_logger(__name__)

__all__ = ["DEFAULT_MAX_TOOL_RESULT_BYTES", "ToolResultMixin"]

#: Applied when the config object does not declare the setting (partial test
#: doubles): the production default, never "no limit".
DEFAULT_MAX_TOOL_RESULT_BYTES = 1024 * 1024


class ToolResultMixin:
    """Builds, validates and bounds ``tools/call`` results."""

    config: Any

    def _format_tool_result(self, tool: Any, result: Any) -> dict[str, Any]:
        """Shape a handler's return value into a ``tools/call`` result.

        A tool declaring an ``outputSchema`` returns ``structuredContent``
        validated against it, mirrored as serialized JSON in a text block for
        clients that only read ``content`` (2025-06-18).
        """
        if getattr(tool, "output_schema", None):
            error = self._validate_tool_output(tool, result)
            if error is not None:
                return error
            return self._cap_result(
                {
                    "content": [{"type": "text", "text": json.dumps(result)}],
                    "structuredContent": result,
                    "isError": False,
                }
            )

        if isinstance(result, str):
            content = [{"type": "text", "text": result}]
        elif isinstance(result, dict | list):
            content = [{"type": "text", "text": json.dumps(result)}]
        else:
            content = [{"type": "text", "text": str(result)}]

        return self._cap_result({"content": content, "isError": False})

    def _cap_result(self, result: dict[str, Any]) -> dict[str, Any]:
        """Bound the serialized size of a ``tools/call`` result.

        A tool returning an unbounded blob used to be serialized verbatim,
        which exhausts the calling model's context long before it exhausts the
        transport. Over the cap the text blocks are collapsed into one
        truncated block plus a notice, ``structuredContent`` is dropped — a cut
        object would violate the schema the tool promised — and ``_meta``
        records that it happened. ``isError`` stays false: the call succeeded,
        the model simply is not seeing all of it.
        """
        limit = int(
            getattr(
                self.config, "mcp_max_tool_result_bytes", DEFAULT_MAX_TOOL_RESULT_BYTES
            )
            or 0
        )
        if limit <= 0:
            return result
        original = len(json.dumps(result).encode())
        if original <= limit:
            return result

        text = "".join(
            block.get("text", "")
            for block in result.get("content", [])
            if block.get("type") == "text"
        )
        notice = (
            f"\n\n[truncated: the result was {original} bytes, over the "
            f"{limit}-byte cap; the rest was dropped]"
        )
        capped: dict[str, Any] = {
            "content": [{"type": "text", "text": notice}],
            "isError": bool(result.get("isError", False)),
            "_meta": {
                "truncated": True,
                "originalBytes": original,
                "maxBytes": limit,
            },
        }
        # Bisect on the *serialized* size rather than on raw UTF-8 bytes.
        # `json.dumps` escapes a non-ASCII character to six bytes (\uXXXX) and
        # a quote or backslash to two, so a raw-byte budget overshot the cap by
        # up to ~6x. Measuring with the default (ensure_ascii) serializer is
        # also the conservative direction: the compact, non-escaping form
        # Starlette actually puts on the wire is never larger.
        low, high, best = 0, len(text), 0
        while low <= high:
            mid = (low + high) // 2
            capped["content"][0]["text"] = text[:mid] + notice
            if len(json.dumps(capped).encode()) <= limit:
                best = mid
                low = mid + 1
            else:
                high = mid - 1
        kept = text[:best]
        capped["content"][0]["text"] = kept + notice
        logger.warning(
            "mcp_tool_result_truncated", original_bytes=original, max_bytes=limit
        )
        return capped

    def _validate_tool_output(self, tool: Any, result: Any) -> dict[str, Any] | None:
        """Check *result* against the tool's declared output schema.

        Returns an error result when the contract is broken, else None. A
        declared schema is a promise to the client, so shipping a payload that
        violates it is worse than reporting the failure.
        """
        if not isinstance(result, dict):
            return self._tool_execution_error(
                f"Tool '{tool.name}' declares an output schema but returned "
                f"{type(result).__name__}, not an object"
            )
        validator = getattr(tool, "output_validator", None)
        if validator is None:
            return None
        from jsonschema import ValidationError

        try:
            validator.validate(result)
        except ValidationError as exc:
            # Which rule broke and where, not ``str(exc)``: that renders the
            # offending instance, i.e. the tool's own output values.
            logger.error(
                "mcp_tool_output_schema_violation",
                tool_name=tool.name,
                keyword=exc.validator,
                path="/".join(str(part) for part in exc.absolute_path),
            )
            return self._tool_execution_error(
                f"Tool '{tool.name}' returned output violating its schema: "
                f"{exc.message}"
            )
        return None

    @staticmethod
    def _tool_execution_error(message: str) -> dict[str, Any]:
        """A tools/call *result* carrying an execution error (SEP-1303)."""
        return {"content": [{"type": "text", "text": message}], "isError": True}
