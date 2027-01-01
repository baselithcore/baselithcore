"""
Filesystem Document Source.

Implementation of DocumentSource for local directory and file scanning.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path, PurePosixPath
from typing import Any, AsyncIterator, Iterator

from baselith.core.config import get_processing_config
from baselith.core.nlp.spacy_utils import extract_spacy_metadata, is_spacy_available
from baselith.core.observability.logging import get_logger

from .. import readers
from ..models import DocumentItem, SourceListing
from ..utils import compute_fingerprint
from .labels import build_kb_label, build_name_label
from .registry import register_source

logger = get_logger(__name__)

_proc_config = get_processing_config()
DOCUMENTS_EXTENSIONS = _proc_config.documents_extensions
DOCUMENTS_ROOT = _proc_config.documents_root


class FilesystemDocumentSource:
    """Legge documenti dal filesystem locale (Markdown, PDF, Office, ...)."""

    MARKDOWN_EXTENSIONS = {".md", ".markdown"}
    WORD_EXTENSIONS = {".docx", ".doc"}
    EXCEL_EXTENSIONS = {".xlsx", ".xls"}
    POWERPOINT_EXTENSIONS = {".pptx", ".ppt"}
    PDF_EXTENSIONS = {".pdf"}
    IMAGE_EXTENSIONS = {
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".tif",
        ".tiff",
    }

    EXTENSION_DOC_TYPE = {
        ".md": "markdown",
        ".markdown": "markdown",
        ".pdf": "pdf",
        ".docx": "word",
        ".doc": "word",
        ".xlsx": "spreadsheet",
        ".xls": "spreadsheet",
        ".pptx": "presentation",
        ".ppt": "presentation",
        ".png": "image",
        ".jpg": "image",
        ".jpeg": "image",
        ".gif": "image",
        ".webp": "image",
        ".tif": "image",
        ".tiff": "image",
    }

    def __init__(
        self,
        root: Path | str | None = None,
        *,
        extensions: tuple[str, ...] | None = None,
    ) -> None:
        """
        Initialize the filesystem document source.

        Args:
            root: Root directory to scan. Defaults to DOCUMENTS_ROOT from config.
            extensions: Tuple of allowed file extensions. Defaults to config settings.
        """
        if root is None:
            base_path = (
                Path(DOCUMENTS_ROOT)
                if isinstance(DOCUMENTS_ROOT, str)
                else DOCUMENTS_ROOT
            )
        else:
            base_path = Path(root).expanduser()
        if not base_path.is_absolute():
            base_path = Path.cwd() / base_path
        self._root = base_path
        allowed = extensions or DOCUMENTS_EXTENSIONS
        self._extensions = tuple(ext.lower() for ext in allowed)
        self._spacy_ready = is_spacy_available()
        self.listing = SourceListing()

    def _iter_files_sync(self) -> Iterator[Path]:
        """
        Synchronously iterate over all valid files in the root directory.

        A folder that cannot be listed (missing root, unmounted volume, no
        permission) and a file that cannot be reached are recorded in
        ``self.listing``. ``os.walk`` rather than ``rglob``, which skips an
        unreadable folder without a word.

        Yields:
            Path objects for each file that matches the allowed extensions.
        """

        def unlisted(exc: OSError) -> None:
            reason = f"cannot list {exc.filename}: {exc.strerror}"
            logger.warning(f"[filesystem] {reason}")
            self.listing.mark_incomplete(reason)

        found: list[Path] = []
        for folder, _, names in os.walk(self._root, onerror=unlisted):
            found.extend(Path(folder, name) for name in names)

        for path in sorted(found):
            if path.suffix.lower() not in self._extensions:
                continue
            try:
                path.stat()
            except OSError as exc:
                # Deleted since the folder was listed, unless a link is left
                # pointing at something out of reach.
                if path.is_symlink() or not isinstance(exc, FileNotFoundError):
                    logger.warning(f"[filesystem] Cannot reach {path}: {exc}")
                    self._mark_unread(path)
                continue
            if path.is_file():
                yield path

    def _relative(self, path: Path) -> Path | None:
        """``path`` under the root, links resolved; ``None`` when outside it."""
        try:
            return path.resolve().relative_to(self._root.resolve())
        except (OSError, RuntimeError, ValueError):
            return None

    def _mark_unread(self, path: Path) -> None:
        relative = self._relative(path)
        if relative is not None:
            self.listing.unread.add(build_kb_label(relative))

    def current_uid(self, document_id: str, metadata: dict[str, Any]) -> str | None:
        """The uid this source gives today to a document it stored earlier.

        Args:
            document_id: The id the document is stored under.
            metadata: Its stored metadata.

        Returns:
            The current uid, which differs from ``document_id`` for a document
            stored by an earlier release; ``None`` when the id is not one this
            source would have given to that path.
        """
        if metadata.get("origin") != "filesystem":
            return None
        relative = PurePosixPath(str(metadata.get("relative_path") or ""))
        uid = build_kb_label(relative)
        return uid if document_id in (uid, build_name_label(relative)) else None

    def _read_file_sync(self, path: Path) -> str | None:
        """
        Synchronously read and parse a file based on its extension.

        Args:
            path: Path to the file to read.

        Returns:
            Parsed string content or None if unsupported or failed.
        """
        # This function must be run in an executor
        suffix = path.suffix.lower()
        if suffix in self.MARKDOWN_EXTENSIONS:
            return readers.read_markdown(path)
        if suffix in self.PDF_EXTENSIONS:
            return readers.read_pdf(path)
        if suffix in self.WORD_EXTENSIONS:
            return readers.read_word(path)
        if suffix in self.EXCEL_EXTENSIONS:
            return readers.read_excel(path)
        if suffix in self.POWERPOINT_EXTENSIONS:
            return readers.read_powerpoint(path)
        if suffix in self.IMAGE_EXTENSIONS:
            return readers.read_image(path)
        logger.warning(f"[filesystem] Unsupported extension {suffix} for {path}")
        return None

    def _read_file_with_metadata_sync(
        self, path: Path
    ) -> tuple[str, dict[str, Any]] | None:
        """Read a file and return optional reader-specific metadata.

        Most readers only return text. PDF ingestion can additionally provide
        structured chunks (pages/provenance/context) that the vectorstore indexer
        consumes directly.
        """
        suffix = path.suffix.lower()
        if suffix not in self.PDF_EXTENSIONS:
            content = self._read_file_sync(path)
            return (content, {}) if content else None

        pdf_reader = _proc_config.documents_pdf_reader
        if pdf_reader in {"auto", "docling"}:
            try:
                from ..readers.docling import read_pdf_with_docling

                structured = read_pdf_with_docling(
                    path,
                    target_tokens=_proc_config.docling_target_chunk_tokens,
                    context_tokens=_proc_config.docling_context_tokens,
                )
            except ImportError as exc:
                if pdf_reader == "docling":
                    logger.warning(
                        "[filesystem] Docling is required but not installed: %s", exc
                    )
                    return None
            except Exception as exc:
                if pdf_reader == "docling":
                    logger.warning(
                        "[filesystem] Error reading PDF with Docling %s: %s", path, exc
                    )
                    return None
                logger.debug(
                    "[filesystem] Docling unavailable for %s, falling back: %s",
                    path,
                    exc,
                )
            else:
                if structured and structured.content:
                    metadata = dict(structured.metadata)
                    if structured.chunks:
                        metadata["ingestion_chunks"] = structured.chunks
                    return structured.content, metadata

        content = readers.read_pdf(path)
        return (content, {"pdf_reader": "pypdf"}) if content else None

    def _derive_title(self, content: str, path: Path) -> str:
        """
        Attempt to derive a meaningful title from document content or filename.

        Args:
            content: The text content of the document.
            path: The file path.

        Returns:
            A string title.
        """
        for line in content.splitlines():
            stripped = line.strip()
            if stripped.startswith("#"):
                return stripped.lstrip("#").strip() or path.stem
            if len(stripped) > 8:
                return stripped[:120].strip()
        return path.stem.replace("_", " ").replace("-", " ").strip() or path.stem

    def _document_metadata(self, path: Path, content: str) -> dict[str, Any]:
        """
        Extract metadata for the given document.

        Args:
            path: Path to the document.
            content: The text content of the document.

        Returns:
            A dictionary of metadata fields.
        """
        doc_type = self.EXTENSION_DOC_TYPE.get(path.suffix.lower(), "document")
        # Links resolved on both sides: a root reached through one used to
        # lose the folders and keep the file name only.
        relative_path = self._relative(path) or Path(path.name)

        metadata: dict[str, Any] = {
            "origin": "filesystem",
            "source": str(path),
            "relative_path": relative_path.as_posix(),
            "filename": path.name,
            "title": self._derive_title(content, path),
            "doc_type": doc_type,
        }

        if len(relative_path.parts) > 1:
            metadata["category"] = relative_path.parent.as_posix()

        if self._spacy_ready:
            spacy_metadata = extract_spacy_metadata(content)
            if spacy_metadata:
                metadata.update(spacy_metadata)

        return metadata

    def iter_headers(self) -> Iterator[tuple[Path, float, int]]:
        """Yields (path, mtime, size_bytes) for all valid files."""
        for path in self._iter_files_sync():
            try:
                stat = path.stat()
                yield path, stat.st_mtime, stat.st_size
            except OSError:
                continue

    async def read_item(self, path: Path) -> DocumentItem | None:
        """Reads and parses a single file item given its path."""
        # Security check: ensure path is within root. A path-component check,
        # not a string prefix: ``str(path).startswith(str(root))`` accepted
        # ``/data/docs-private/x`` for root ``/data/docs``, and resolving first
        # means a symlink inside the root cannot point the reader outside it.
        relative = self._relative(path)
        if relative is None:
            return None
        path = path.resolve()

        loop = asyncio.get_running_loop()
        read_result = await loop.run_in_executor(
            None, self._read_file_with_metadata_sync, path
        )
        if not read_result:
            return None
        content, reader_metadata = read_result

        # Fingerprint computation can also be CPU intensive for large files
        fingerprint = await loop.run_in_executor(
            None, compute_fingerprint, path, content
        )
        # Metadata extraction runs the spaCy pipeline (tagger/parser/NER) over
        # the whole document — seconds of CPU for a large file. Offload it too,
        # or it blocks the event loop for the entire indexing run.
        metadata = await loop.run_in_executor(
            None, self._document_metadata, path, content
        )
        metadata.update(reader_metadata)
        if "ingestion_chunks" in reader_metadata:
            # This reader cuts the chunks itself: its settings decide them as
            # much as the text does.
            fingerprint += (
                f":{_proc_config.docling_target_chunk_tokens}"
                f":{_proc_config.docling_context_tokens}"
            )

        return DocumentItem(
            uid=build_kb_label(relative),
            content=content,
            fingerprint=fingerprint,
            metadata=metadata,
        )

    async def iter_items(self) -> AsyncIterator[DocumentItem]:
        """
        Scan the filesystem and yield document items.

        A file that is there but gives no text is noted in ``self.listing``, so
        the version already indexed is kept.

        Yields:
            DocumentItem objects for each relevant file found.
        """
        self.listing = SourceListing()
        # iter files sync is fast enough (filesystem metadata)
        # but reading them is slow and blocking.
        loop = asyncio.get_running_loop()
        files = await loop.run_in_executor(None, list, self._iter_files_sync())

        for path in files:
            try:
                item = await self.read_item(path)
            except Exception as exc:
                logger.warning(f"[filesystem] Error reading {path}: {exc}")
                item = None
            if item:
                yield item
            else:
                self._mark_unread(path)

    def close(self) -> None:
        """Release any resources held by the source."""
        return None


register_source("filesystem", FilesystemDocumentSource)
