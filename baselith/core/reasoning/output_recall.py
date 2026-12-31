"""Let an agent read the part of a tool's output that was cut.

A long tool output is cut to its head and tail before the model reads it
(:func:`~baselith.core.orchestration.tool_output.truncate_tool_output`). When
the answer was in the middle it was gone: calling the tool again returns the
same head and tail. An agent given :func:`tool_output_reader` keeps the whole
text for the length of its run, the cut output says under which reference, and
the model reads the part it needs::

    Agent(tools=[fetch_report, tool_output_reader()])

Passing the tool is what turns it on; without it nothing is kept.

* **One run.** The outputs live in memory with the run that produced them. A
  concurrent run of the same agent, a nested agent and another tenant's request
  cannot read them, and they are gone when the run ends. A run resumed in another
  process is told so and calls the original tool again.
* **Bounded.** The oldest output makes room for a new one.
* **Same trust.** What is read back is a tool result like any other: scanned,
  and sealed in the untrusted envelope.
"""

from __future__ import annotations

import hashlib
import re
import threading
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any, Final

from baselith.core.orchestration import tool_output
from baselith.core.reasoning.react_types import ToolDefinition

if TYPE_CHECKING:  # pragma: no cover - typing only
    from baselith.core.plugins.result import SkillResult

__all__ = [
    "READER_TOOL_NAME",
    "ToolOutputStore",
    "keep_cut_output",
    "output_store_for",
    "recall_scope",
    "tool_output_reader",
    "without_cut_notes",
]

#: Name of the tool :func:`tool_output_reader` builds.
READER_TOOL_NAME: Final[str] = "read_tool_output"

#: Longest single output kept, and all of a run's outputs together (characters).
MAX_OUTPUT_CHARS: Final[int] = 2_000_000
MAX_STORE_CHARS: Final[int] = 8_000_000

#: Room left for the line that says where an excerpt comes from.
_HEADER_CHARS: Final[int] = 300
_MAX_MATCHES: Final[int] = 5
_READER_ATTR: Final[str] = "__baselith_output_reader__"
#: A note, with the line break between it and the envelope. Anchored to the ends:
#: text of the same form inside a tool's output is the tool's.
_NOTE_RE: Final = re.compile(
    r'\A\[INCOMPLETE OUTPUT, ref "[0-9a-f]{12}": [^\]]*\]\n'
    r'|\n\[INCOMPLETE OUTPUT, ref "[0-9a-f]{12}": [^\]]*\]\Z'
)

_DESCRIPTION: Final[str] = (
    "Read a part of an earlier tool output that was too long to show in full. "
    "Use it when an output is marked INCOMPLETE, with its ref, and what you need is "
    "not in the part shown. Give `find` to get the passages containing a text, or `offset` "
    "to read on from a character position."
)
_PARAMETERS: Final[dict[str, Any]] = {
    "type": "object",
    "properties": {
        "ref": {"type": "string", "description": "The ref given in the note."},
        "find": {
            "type": "string",
            "description": "Text to look for, letter case ignored.",
        },
        "offset": {
            "type": "integer",
            "minimum": 0,
            "description": "Character position to read from (default 0).",
        },
    },
    "required": ["ref"],
    "additionalProperties": False,
}


class ToolOutputStore:
    """The full text of one run's cut tool outputs."""

    def __init__(self) -> None:
        # ref -> the text, and the tool it came from until it has been scanned.
        # One tuple, so a concurrent read never takes a raw text for a clean one.
        self._entries: dict[str, tuple[str, str | None]] = {}
        self._size = 0
        self._lock = threading.Lock()  # never held during a scan

    def keep(self, tool_name: str, text: str) -> str:
        """Keep ``text``; the reference to read it by.

        The reference is derived from the content, so a replayed run names the
        same output the same way.
        """
        text = text[:MAX_OUTPUT_CHARS]
        digest = hashlib.sha256(f"{tool_name}\0{text}".encode("utf-8", "replace"))
        ref = digest.hexdigest()[:12]
        with self._lock:
            self._size += len(text) - len(self._entries.pop(ref, ("", None))[0])
            self._entries[ref] = (text, tool_name)
            while self._size > MAX_STORE_CHARS:
                self._size -= len(self._entries.pop(next(iter(self._entries)))[0])
        return ref

    def get(self, ref: str) -> str | None:
        """The text kept under ``ref``, sanitised, or ``None``.

        The whole text is scanned, once, at its first read: an excerpt that
        starts inside a hidden comment does not show that it is one. Reads run
        on the tool pool, so the scan does not hold the event loop.
        """
        entry = self._entries.get(ref)
        if entry is None:
            return None
        text, source = entry
        if source is None:
            return text
        clean = tool_output.sanitize_tool_output(text, source=source)
        with self._lock:
            if self._entries.get(ref) is entry:  # not dropped or replaced meanwhile
                self._entries[ref] = (clean, None)
                self._size += len(clean) - len(text)
        return clean


_STORE: ContextVar[ToolOutputStore | None] = ContextVar(
    "baselith_tool_output_store", default=None
)


def output_store_for(tools: Mapping[str, ToolDefinition]) -> ToolOutputStore | None:
    """A new store when ``tools`` include a reader for it, else ``None``."""
    readable = any(getattr(tool.fn, _READER_ATTR, False) for tool in tools.values())
    return ToolOutputStore() if readable else None


@contextmanager
def recall_scope(store: ToolOutputStore | None) -> Iterator[None]:
    """Make ``store`` the one this run's tool calls write to and read from.

    ``None`` matters too: it keeps an agent that cannot read outputs back, run
    by one that can, from being offered a tool it does not have.
    """
    token = _STORE.set(store)
    try:
        yield
    finally:
        _STORE.reset(token)


def keep_cut_output(tool_name: str, text: str) -> str:
    """Keep the full ``text`` of an output about to be cut; the note to show.

    The note is the runtime's own and belongs outside the untrusted envelope, on
    both sides of it: a small model followed it more often there than on either
    side alone, and the opening of a message is what survives when an older one
    is shortened, so the reference comes first.

    Args:
        tool_name: The tool that returned it.
        text: The whole output.

    Returns:
        The note, or ``""`` when the running agent has no reader.
    """
    store = _STORE.get()
    if store is None:
        return ""
    # Not scanned here, on the event loop: the store does it at the first read.
    ref = store.keep(tool_name, text)
    return (
        f'[INCOMPLETE OUTPUT, ref "{ref}": you were shown only its start and its end '
        f"({min(len(text), MAX_OUTPUT_CHARS)} characters in full). What you are looking "
        f"for may be in the part left out. Before you say it is missing, call "
        f'{READER_TOOL_NAME} with ref "{ref}" and find set to a word to search for.]'
    )


def without_cut_notes(observation: str) -> str:
    """``observation`` as it was before the notes, for a person to read."""
    return _NOTE_RE.sub("", observation)


def _excerpt_chars() -> int:
    """How much one read returns: what fits without being cut again."""
    return max(tool_output.DEFAULT_TOOL_OUTPUT_MAX_CHARS - _HEADER_CHARS, 200)


def _passages(text: str, find: str) -> str:
    """The first places ``find`` occurs in ``text``, each with what surrounds it."""
    around = max((_excerpt_chars() // _MAX_MATCHES - len(find)) // 2 - 20, 40)
    parts: list[str] = []
    end = -1
    found = 0
    for match in re.finditer(re.escape(find), text, re.IGNORECASE):
        found += 1
        if match.start() < end or len(parts) == _MAX_MATCHES:
            continue  # shown with the passage before it, or only counted
        start, end = max(match.start() - around, 0), match.end() + around
        parts.append(f"[at {start}] {text[start:end]}")
    if not found:
        return f"No match in {len(text)} characters."
    return f"{found} matches in {len(text)} characters.\n" + "\n".join(parts)


def _read(ref: str, find: str = "", offset: int = 0) -> str | SkillResult:
    from baselith.core.plugins.result import fail

    store = _STORE.get()
    text = store.get(ref) if store is not None else None
    if text is None:
        return fail(
            f"no output is kept under ref {ref!r}; call the original tool again",
            error_code="output_not_kept",
        )
    if find:
        return _passages(text, find)
    start = int(offset)  # the text-parsed loop passes its arguments as text
    end = min(start + _excerpt_chars(), len(text))
    if start >= end:
        return fail(
            f"offset {start} is past the end: the output has {len(text)} characters",
            error_code="offset_past_end",
        )
    more = f"; continue from offset {end}" if end < len(text) else "; this is the end"
    return f"[characters {start}-{end} of {len(text)}{more}]\n{text[start:end]}"


setattr(_read, _READER_ATTR, True)


def tool_output_reader() -> ToolDefinition:
    """The tool that reads back cut outputs; giving it to an agent keeps them.

    Returns:
        A ``read_only`` tool named ``read_tool_output``, for ``Agent`` or
        ``ReActAgent``. An agent with a contract must list it in
        ``allowed_tools`` like any other.
    """
    return ToolDefinition(
        name=READER_TOOL_NAME,
        fn=_read,
        description=_DESCRIPTION,
        parameters=_PARAMETERS,
        category="read_only",
    )
