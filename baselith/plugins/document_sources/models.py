"""
Document Source Models.

Defines the domain models for document sources and items.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class DocumentItem:
    """Represents a source document to be indexed."""

    uid: str
    content: str
    fingerprint: str
    metadata: dict[str, Any]


@dataclass
class SourceListing:
    """What the last ``iter_items`` of a source could not read.

    The indexer removes a document only when its source was read to the end
    without listing it, so a source has to say when that was not the case. It
    sets a fresh one as its ``listing`` attribute at the start of each pass.
    """

    #: Why documents may be missing from the listing; ``None`` when none are.
    incomplete: str | None = None
    #: Uids of documents that are there but gave no text this time.
    unread: set[str] = field(default_factory=set)

    def mark_incomplete(self, reason: str) -> None:
        """Record why the listing is partial; the first reason is kept."""
        self.incomplete = self.incomplete or reason


class DocumentSourceError(Exception):
    """Generic error for document sources."""

    pass
