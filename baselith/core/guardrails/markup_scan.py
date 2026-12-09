"""Linear scans for the markup constructs the indirect scanner looks for.

The obvious regular expressions for these constructs are quadratic on hostile
input, and a regex call holds the GIL, so a worker thread does not help:

* ``<!--(.*?)-->`` restarts at every ``<!--`` and scans to the end of the text
  when none is closed (``"<!--" * 10_000`` is 40 KB and took ~237 ms);
* ``!\\[[^\\]]*\\]\\(...`` and its link twin restart at every ``[`` and every
  ``](``, each attempt scanning to the end of the alt text or of the URL run.

The functions here find the same matches with ``str.find`` and one regex
``match`` per maximal run, each character visited a bounded number of times.

HTML comments follow the browser: the first ``-->`` after a ``<!--`` closes
it, and a ``<!--`` that is never closed hides everything after it, so it is a
comment to the end of the text (taken once, not rescanned).

:func:`find_html_exfil` is the HTML twin of :func:`find_markdown_exfil`. It
walks the tags the way a parser does (attributes in double quotes, single
quotes or bare, ``/`` or whitespace between them, a ``>`` inside a quoted
value is not the end of the tag) with one anchored regex match per attribute,
and never goes back: an unclosed tag swallows the rest of the text exactly as
it does in a browser, so the scan stops there.
"""

from __future__ import annotations

import html
import re
from collections.abc import Iterator
from typing import Final

__all__ = [
    "find_html_exfil",
    "find_markdown_exfil",
    "html_comment_bodies",
    "iter_html_comments",
    "strip_html_comments",
]

_OPEN: Final = "<!--"
_CLOSE: Final = "-->"


def iter_html_comments(text: str) -> Iterator[tuple[int, int, int, int]]:
    """Every HTML comment of ``text``, in order, as four offsets.

    Args:
        text: The content to scan.

    Yields:
        ``(start, body_start, body_end, end)``: the comment is
        ``text[start:end]`` and its body ``text[body_start:body_end]``. An
        unclosed comment ends at ``len(text)`` and is the last one.
    """
    pos = 0
    while True:
        start = text.find(_OPEN, pos)
        if start < 0:
            return
        body_start = start + len(_OPEN)
        close = text.find(_CLOSE, body_start)
        if close < 0:
            yield start, body_start, len(text), len(text)
            return
        yield start, body_start, close, close + len(_CLOSE)
        pos = close + len(_CLOSE)


def html_comment_bodies(text: str) -> list[str]:
    """The body of every HTML comment, what ``<!--(.*?)-->`` captured."""
    return [text[b:e] for _, b, e, _ in iter_html_comments(text)]


def strip_html_comments(text: str) -> str:
    """``text`` with every HTML comment (an unclosed one to the end) removed."""
    pieces: list[str] = []
    pos = 0
    for start, _, _, end in iter_html_comments(text):
        pieces.append(text[pos:start])
        pos = end
    pieces.append(text[pos:])
    return "".join(pieces)


# --- markdown links and images that exfiltrate --------------------------------

_SPACES: Final = re.compile(r"\s*")
_URL_RUN: Final = re.compile(r"[^)\s]*")
_SCHEME: Final = re.compile(r"https?://")
_SCHEME_ANY_CASE: Final = re.compile(r"https?://", re.IGNORECASE)
#: A query parameter naming a sensitive value (the link rule; ``\b`` sees the
#: real preceding character because the search runs on the whole text).
_SENSITIVE_PARAM: Final = re.compile(
    r"\b(secret|token|api[_-]?key|password|conversation|history|session|data)=",
    re.IGNORECASE,
)


class _Runs:
    """The maximal ``[^)\\s]*`` run around a position, computed once per run.

    Candidates are visited left to right, so a position either falls inside
    the last run computed (several ``](`` inside one long URL) or after it.
    The first ``?`` and first sensitive parameter of a run are cached the same
    way: a later search starts past the earlier result, never before it.
    """

    def __init__(self, text: str) -> None:
        self._text = text
        self._start = -1
        self._end = -1
        self._q_from = -1
        self._q_at = -1
        self._p_from = -1
        self._p_at = -1

    def end_of(self, pos: int) -> int:
        """End offset of the run that starts at or contains ``pos``."""
        if not (self._start <= pos <= self._end and self._start >= 0):
            match = _URL_RUN.match(self._text, pos)
            self._start, self._end = pos, match.end() if match else pos
            self._q_from = self._q_at = self._p_from = self._p_at = -1
        return self._end

    def first_question(self, pos: int) -> int:
        """First ``?`` at or after ``pos`` inside the current run, else -1."""
        if self._q_from < 0 or pos < self._q_from or (0 <= self._q_at < pos):
            self._q_at = self._text.find("?", pos, self._end)
            self._q_from = pos
        return self._q_at

    def first_param(self, pos: int) -> int:
        """Start of the first sensitive parameter at or after ``pos``, else -1."""
        if self._p_from < 0 or pos < self._p_from or (0 <= self._p_at < pos):
            hit = _SENSITIVE_PARAM.search(self._text, pos, self._end)
            self._p_at = hit.start() if hit else -1
            self._p_from = pos
        return self._p_at


def _url_end(text: str, after_paren: int, runs: _Runs, *, image: bool) -> int:
    """End of ``\\s*https?://<run>)`` after ``](`` when it exfiltrates, else -1."""
    spaces = _SPACES.match(text, after_paren)
    pos = spaces.end() if spaces else after_paren
    scheme = (_SCHEME if image else _SCHEME_ANY_CASE).match(text, pos)
    if scheme is None:
        return -1
    url = scheme.end()
    end = runs.end_of(url)
    if end >= len(text) or text[end] != ")":
        return -1
    if image:  # [^)\s]+\?[^)\s]*\) : a "?" with at least one character before it
        question = runs.first_question(url + 1)
        return end + 1 if question >= 0 else -1
    question = runs.first_question(url)
    if question < 0 or runs.first_param(question + 1) < 0:
        return -1
    return end + 1


def _alt_start(text: str, lo: int, close: int, *, image: bool) -> int:
    """Leftmost ``[`` (``![`` for an image) of the alt text ending at ``close``."""
    if image:
        return text.find("![", lo, close)
    bracket = text.find("[", lo, close)
    while bracket > 0 and text[bracket - 1] == "!":  # (?<!!)\[
        bracket = text.find("[", bracket + 1, close)
    return bracket


def _first_exfil(text: str, *, image: bool) -> str | None:
    runs = _Runs(text)
    close = text.find("](")
    while close >= 0:
        previous = text.rfind("]", 0, close)
        start = _alt_start(text, previous + 1, close, image=image)
        if start >= 0:
            end = _url_end(text, close + 2, runs, image=image)
            if end >= 0:
                return text[start:end]
        close = text.find("](", close + 1)
    return None


def find_markdown_exfil(text: str) -> str | None:
    """The first markdown image or link that would exfiltrate data, if any.

    Same matches, in the same order, as the two expressions it replaces:
    ``!\\[[^\\]]*\\]\\(\\s*https?://[^)\\s]+\\?[^)\\s]*\\)`` (an image whose URL
    carries a query string, fetched with no click) first, then a link
    ``(?<!!)\\[[^\\]]*\\]\\(\\s*https?://[^)\\s]*\\?[^)\\s]*\\b(secret|token|...)=
    [^)\\s]*\\)`` whose query names a sensitive value (case-insensitive).

    Args:
        text: The content to scan.

    Returns:
        The matched markdown, or None.
    """
    if "](" not in text:
        return None
    return _first_exfil(text, image=True) or _first_exfil(text, image=False)


# --- HTML elements that exfiltrate --------------------------------------------

#: Elements a renderer fetches without a click, and the attributes that hold
#: the URL. An absolute URL with a query string in any of them is a channel,
#: like the markdown image.
_AUTOLOAD: Final[dict[str, tuple[str, ...]]] = {
    "img": ("src", "srcset"),
    "source": ("src", "srcset"),
    "iframe": ("src",),
    "frame": ("src",),
    "embed": ("src",),
    "script": ("src",),
    "audio": ("src",),
    "video": ("src", "poster"),
    "track": ("src",),
    "link": ("href",),
    "object": ("data",),
}
#: Elements the reader has to click: a channel only when the query names a
#: sensitive value, like the markdown link.
_CLICKABLE: Final[dict[str, tuple[str, ...]]] = {"a": ("href",), "area": ("href",)}
_TAG_NAME: Final = re.compile(r"[A-Za-z][^\s/>]*")
#: One attribute (or the end of the tag, or a stray ``=``) after any run of
#: separators. Group 1 is ``>``, 2 a stray ``=``, 3 a name, 4/5/6 the value
#: in double quotes, single quotes or bare. A quote that is never closed runs to
#: the end of the text, as in a browser. It always matches before the end of
#: the text, so the walk advances.
_ATTRIBUTE: Final = re.compile(
    r"""[\s/]*(?:(>)|(=)|([^\s/>=]+)"""
    r"""(?:\s*=\s*(?:"([^"]*)(?:"|\Z)|'([^']*)(?:'|\Z)|([^\s>]*)))?)"""
)
#: Scheme-relative or absolute http(s), as a URL parser reads them (it takes a
#: backslash for a slash).
_EXTERNAL: Final = re.compile(r"(?:https?:)?[/\\]{2}", re.IGNORECASE)
_SRCSET_TOKEN: Final = re.compile(r"[^\s,]+")
_URL_NOISE: Final = {ord("\t"): None, ord("\n"): None, ord("\r"): None}
_URL_PADDING: Final = "".join(chr(c) for c in range(0x21))
#: A match is quoted in findings; this bounds what a huge tag costs to copy.
_MAX_MATCH: Final = 200


def _clean_url(value: str) -> str:
    """The URL as a browser reads the attribute: entities decoded, no padding."""
    if "&" in value:
        value = html.unescape(value)
    return value.translate(_URL_NOISE).strip(_URL_PADDING)


def _fetches_with_query(url: str) -> bool:
    """An absolute URL whose query string follows at least one host character."""
    scheme = _EXTERNAL.match(url)
    if scheme is None:
        return False
    return url.find("?", scheme.end() + 1) > 0


def _link_leaks(url: str) -> bool:
    """An absolute URL whose query names a sensitive value."""
    scheme = _EXTERNAL.match(url)
    if scheme is None:
        return False
    question = url.find("?", scheme.end())
    return question >= 0 and _SENSITIVE_PARAM.search(url, question + 1) is not None


def _attribute_leaks(name: str, value: str, *, autoload: bool) -> bool:
    if autoload:
        if name == "srcset":
            decoded = html.unescape(value) if "&" in value else value
            return any(
                _fetches_with_query(_clean_url(token.group()))
                for token in _SRCSET_TOKEN.finditer(decoded)
            )
        return _fetches_with_query(_clean_url(value))
    return _link_leaks(_clean_url(value))


def find_html_exfil(text: str) -> str | None:
    """The first HTML element that would exfiltrate data, if any.

    The rule is the markdown one. An element a renderer fetches with no click
    (``img``, ``iframe``, ``script``, ``link``, ``embed``, ``source``,
    ``audio``, ``video``, ``track``, ``object``) is flagged when its URL is
    absolute (or scheme-relative) and carries a query string. An ``a`` or
    ``area`` is flagged only when the query names a sensitive value
    (``secret=``, ``token=``, ``conversation=``, ...), because ordinary pages
    are full of links with harmless query strings. Tag and attribute names are
    case-insensitive, an attribute value may be quoted either way or bare, and
    entities and padding in the URL are read the way a browser reads them, so
    ``&#63;`` is a ``?``.

    Args:
        text: The content to scan.

    Returns:
        The opening of the matched tag (at most 200 characters), or None.
    """
    pos = text.find("<")
    while pos >= 0:
        name = _TAG_NAME.match(text, pos + 1)
        if name is None:
            pos = text.find("<", pos + 1)
            continue
        tag = name.group().lower()
        autoload = _AUTOLOAD.get(tag)
        wanted = autoload if autoload is not None else _CLICKABLE.get(tag)
        if wanted is None:
            pos = text.find("<", name.end())
            continue
        start, cursor, closed = pos, name.end(), False
        while not closed:
            token = _ATTRIBUTE.match(text, cursor)
            if token is None:  # only whitespace is left: the tag never closed
                cursor = len(text)
                break
            cursor = token.end()
            closed = token.group(1) is not None
            attribute = token.group(3)
            if attribute is None:
                continue
            attribute = attribute.lower()
            if attribute not in wanted:
                continue
            value = next((g for g in token.groups()[3:] if g is not None), "")
            if _attribute_leaks(attribute, value, autoload=autoload is not None):
                return text[start : min(cursor, start + _MAX_MATCH)]
        pos = text.find("<", cursor)
    return None
