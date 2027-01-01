"""Sources say what they could not read, and name documents by their path."""

from __future__ import annotations

from pathlib import Path, PurePosixPath
from typing import Any

import httpx
import pytest

from baselith.plugins.document_sources import readers
from baselith.plugins.document_sources.sources import filesystem as fs_module
from baselith.plugins.document_sources.sources.filesystem import (
    FilesystemDocumentSource,
)
from baselith.plugins.document_sources.sources.labels import (
    build_kb_label,
    build_name_label,
)
from baselith.plugins.document_sources.sources.web import WebDocumentSource

SEED = "https://93.184.216.34/"
PROSE = "A paragraph with more than enough text to be worth indexing. " * 8


async def _uids(source: Any) -> set[str]:
    return {item.uid async for item in source.iter_items()}


def _tree(root: Path, *names: str) -> None:
    for name in names:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"Text of {name}.", encoding="utf-8")


def _files(root: Path) -> FilesystemDocumentSource:
    return FilesystemDocumentSource(root, extensions=(".md", ".markdown"))


class TestLabels:
    def test_folder_and_extension_count(self) -> None:
        names = ("a/report.pdf", "b/report.pdf", "report.pdf", "report.docx")
        labels = {build_kb_label(PurePosixPath(name)) for name in names}
        assert len(labels) == len(names)
        assert all(label.startswith("report-") for label in labels)

    def test_the_label_fits_and_is_stable(self) -> None:
        path = PurePosixPath("x" * 200 + ".md")
        assert build_kb_label(path) == build_kb_label(path)
        assert len(build_kb_label(path)) <= 50

    def test_the_old_label_is_still_known(self) -> None:
        assert build_name_label(PurePosixPath("hr/README.md")) == "readme-71025d10"


class TestFilesystem:
    async def test_a_complete_listing(self, tmp_path: Path) -> None:
        _tree(tmp_path, "hr/readme.md", "it/readme.md", "notes.bin")
        source = _files(tmp_path)
        assert len(await _uids(source)) == 2
        assert source.listing.incomplete is None and not source.listing.unread

    async def test_ids_do_not_depend_on_where_the_root_is(self, tmp_path: Path) -> None:
        for root in ("one", "two"):
            _tree(tmp_path / root, "hr/readme.md")
        (tmp_path / "link").symlink_to(tmp_path / "one")
        found = [await _uids(_files(tmp_path / r)) for r in ("one", "two", "link")]
        assert found[0] == found[1] == found[2]

    async def test_a_root_behind_a_link_keeps_the_folders(self, tmp_path: Path) -> None:
        _tree(tmp_path / "one", "hr/readme.md")
        (tmp_path / "link").symlink_to(tmp_path / "one")
        (item,) = [i async for i in _files(tmp_path / "link").iter_items()]
        assert item.metadata["relative_path"] == "hr/readme.md"
        assert item.metadata["category"] == "hr"

    async def test_a_missing_root_is_incomplete(self, tmp_path: Path) -> None:
        source = _files(tmp_path / "nowhere")
        assert await _uids(source) == set()
        assert "nowhere" in str(source.listing.incomplete)

    async def test_an_unreadable_folder_is_incomplete(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _tree(tmp_path, "open.md", "closed/secret.md")
        scandir = fs_module.os.scandir

        def guarded(path: Any) -> Any:
            if str(path).endswith("closed"):
                raise PermissionError(13, "Permission denied", str(path))
            return scandir(path)

        monkeypatch.setattr(fs_module.os, "scandir", guarded)
        source = _files(tmp_path)
        assert len(await _uids(source)) == 1
        assert "closed" in str(source.listing.incomplete)
        monkeypatch.undo()
        assert len(await _uids(source)) == 2
        assert source.listing.incomplete is None

    @pytest.mark.parametrize("failure", ["empty", "raises"])
    async def test_a_file_without_text_is_unread_not_gone(
        self, failure: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _tree(tmp_path, "a.md", "b.md")
        read = readers.read_markdown

        def reader(path: Path) -> str | None:
            if path.name != "a.md":
                return read(path)
            if failure == "raises":
                raise ValueError("corrupt")
            return None

        monkeypatch.setattr(readers, "read_markdown", reader)
        source = _files(tmp_path)
        assert await _uids(source) == {build_kb_label(PurePosixPath("b.md"))}
        assert source.listing.unread == {build_kb_label(PurePosixPath("a.md"))}
        assert source.listing.incomplete is None

    async def test_a_link_to_nowhere_is_unread(self, tmp_path: Path) -> None:
        (tmp_path / "a.md").symlink_to(tmp_path / "volume" / "a.md")
        source = _files(tmp_path)
        assert await _uids(source) == set()
        assert source.listing.unread == {build_kb_label(PurePosixPath("volume/a.md"))}

    def test_only_its_own_documents_are_recognised(self, tmp_path: Path) -> None:
        source = _files(tmp_path)
        path = PurePosixPath("hr/readme.md")
        stored = {"origin": "filesystem", "relative_path": "hr/readme.md"}
        now = build_kb_label(path)
        assert source.current_uid(now, stored) == now
        assert source.current_uid(build_name_label(path), stored) == now
        assert source.current_uid("sent-by-a-client", stored) is None
        assert source.current_uid(now, {**stored, "origin": "web"}) is None
        assert source.current_uid(now, {}) is None

    async def test_chunk_settings_of_a_reader_are_part_of_the_fingerprint(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _tree(tmp_path, "a.md")
        source = _files(tmp_path)
        monkeypatch.setattr(
            source,
            "_read_file_with_metadata_sync",
            lambda path: ("text", {"ingestion_chunks": [{"text": "text"}]}),
        )
        first = await source.read_item(tmp_path / "a.md")
        monkeypatch.setattr(
            fs_module._proc_config, "docling_target_chunk_tokens", 999, raising=False
        )
        second = await source.read_item(tmp_path / "a.md")
        assert first and second and first.fingerprint != second.fingerprint


def _html(*links: str, text: str = PROSE) -> str:
    anchors = "".join(f'<a href="{link}">more</a>' for link in links)
    return f"<html><body><main><p>{text}</p>{anchors}</main></body></html>"


class TestWeb:
    async def _crawl(
        self,
        monkeypatch: pytest.MonkeyPatch,
        pages: dict[str, httpx.Response],
        browser: bool = False,
    ) -> tuple[set[str], Any]:
        def answer(request: httpx.Request) -> httpx.Response:
            return pages.get(request.url.path, httpx.Response(404))

        source = WebDocumentSource([SEED], max_pages=10)
        await source._client.aclose()
        source._client = httpx.AsyncClient(
            transport=httpx.MockTransport(answer), follow_redirects=False
        )

        async def broken(*_: Any) -> None:
            return None

        async def allowed(url: str) -> bool:
            return True

        monkeypatch.setattr(source, "_url_allowed", allowed)
        monkeypatch.setattr(source, "_render_with_playwright", broken)
        source.listing = type(source.listing)()
        page = object() if browser else None
        uids = {item.uid async for item in source._crawl_seed(SEED, page)}
        await source.close()
        return uids, source.listing

    async def test_a_page_the_site_removed_is_gone(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        uids, listing = await self._crawl(
            monkeypatch, {"/": httpx.Response(200, html=_html("/old"))}
        )
        assert len(uids) == 1
        assert listing.incomplete is None and not listing.unread

    async def test_a_page_that_fails_is_not(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        uids, listing = await self._crawl(
            monkeypatch,
            {
                "/": httpx.Response(200, html=_html("/a")),
                "/a": httpx.Response(503),
            },
        )
        assert len(uids) == 1
        assert "/a" in str(listing.incomplete)

    @pytest.mark.parametrize(
        "answer",
        [
            httpx.Response(404),
            httpx.Response(500),
            httpx.Response(200, html=_html(text="Back soon.")),
        ],
        ids=["gone", "error", "no-text"],
    )
    async def test_a_seed_without_a_document_is_incomplete(
        self, answer: httpx.Response, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        uids, listing = await self._crawl(monkeypatch, {"/": answer})
        assert uids == set() and listing.incomplete

    async def test_a_linked_page_without_text_is_unread(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _, listing = await self._crawl(
            monkeypatch,
            {
                "/": httpx.Response(200, html=_html("/a")),
                "/a": httpx.Response(200, html=_html(text="Soon.")),
            },
        )
        assert listing.unread == {"web://93.184.216.34/a"}
        assert listing.incomplete is None

    async def test_a_page_the_browser_could_not_render_is_incomplete(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        uids, listing = await self._crawl(
            monkeypatch, {"/": httpx.Response(200, html=_html())}, browser=True
        )
        assert len(uids) == 1 and "render" in str(listing.incomplete)

    async def test_an_error_page_is_not_rendered_as_the_document(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from unittest.mock import AsyncMock, MagicMock

        source = WebDocumentSource([SEED])
        page = MagicMock(url=SEED)
        page.goto = AsyncMock(return_value=MagicMock(status=503))
        page.wait_for_load_state = AsyncMock()
        page.content = AsyncMock(return_value=_html())
        monkeypatch.setattr(source, "_url_allowed", AsyncMock(return_value=True))
        assert await source._render_with_playwright(page, SEED) is None
        page.goto.return_value.status = 200
        assert await source._render_with_playwright(page, SEED) is not None
        await source.close()
