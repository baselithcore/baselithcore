"""Web document source for crawling dynamic websites.

This module provides WebDocumentSource for crawling web pages using
Playwright for JavaScript rendering with httpx fallback.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections import deque
from typing import Any, AsyncIterator, Sequence
from urllib.parse import urlparse

import httpx

from baselith.core.config import get_processing_config
from baselith.core.observability.logging import get_logger
from baselith.core.security.bounded_body import (
    BOUNDED_ACCEPT_ENCODING,
    BodyLimitError,
    read_bounded,
)
from baselith.core.security.http import create_hardened_async_client
from baselith.core.security.ssrf import SsrfError, assert_url_safe_async

from ..models import DocumentItem, DocumentSourceError, SourceListing
from ..utils import compute_remote_fingerprint, warn_missing_dependency
from .registry import register_source
from .web_constants import BINARY_EXTENSIONS, MIN_DOCUMENT_CHARS, PRIVATE_IP_PREFIXES
from .web_guard import ssrf_route_guard
from .web_parser import page_metadata, parse_page

logger = get_logger(__name__)

_proc_config = get_processing_config()
WEB_DOCUMENTS_ENABLED = _proc_config.web_documents_enabled
WEB_DOCUMENTS_MAX_DEPTH = _proc_config.web_documents_max_depth
WEB_DOCUMENTS_MAX_PAGES = _proc_config.web_documents_max_pages
WEB_DOCUMENTS_RENDER_TIMEOUT = _proc_config.web_documents_render_timeout
WEB_DOCUMENTS_URLS = _proc_config.web_documents_urls
WEB_DOCUMENTS_USER_AGENT = _proc_config.web_documents_user_agent
WEB_DOCUMENTS_WAIT_SELECTOR = _proc_config.web_documents_wait_selector
WEB_DOCUMENTS_ALLOWLIST = _proc_config.web_documents_allowlist

#: Largest HTML body read from one page. The body used to be buffered whole
#: (``response.text``), so one crawled URL could stream any amount into memory.
WEB_DOCUMENTS_MAX_BODY_BYTES = 10 * 1024 * 1024

_PLAYWRIGHT_FACTORY = None
_PLAYWRIGHT_TIMEOUT = None
_PLAYWRIGHT_LOADED = False


def _load_playwright():
    """Load Playwright library if available."""
    global _PLAYWRIGHT_FACTORY, _PLAYWRIGHT_TIMEOUT, _PLAYWRIGHT_LOADED
    if _PLAYWRIGHT_LOADED:
        return _PLAYWRIGHT_FACTORY, _PLAYWRIGHT_TIMEOUT
    try:  # pragma: no cover - optional dependency
        from playwright.async_api import (
            TimeoutError as PWTimeoutError,
        )
        from playwright.async_api import (
            async_playwright as async_runner,
        )

        _PLAYWRIGHT_FACTORY = async_runner
        _PLAYWRIGHT_TIMEOUT = PWTimeoutError
    except Exception:
        _PLAYWRIGHT_FACTORY = None
        _PLAYWRIGHT_TIMEOUT = None
    _PLAYWRIGHT_LOADED = True
    return _PLAYWRIGHT_FACTORY, _PLAYWRIGHT_TIMEOUT


class WebDocumentSource:
    """Document source that crawls dynamic websites.

    Supports JavaScript-rendered pages via Playwright with automatic
    fallback to httpx for simple HTML pages.

    Example:
        ```python
        source = WebDocumentSource(["https://example.com"])
        async for doc in source.iter_items():
            print(doc.content)
        await source.close()
        ```
    """

    def __init__(
        self,
        urls: Sequence[str],
        *,
        max_pages: int = WEB_DOCUMENTS_MAX_PAGES,
        max_depth: int = WEB_DOCUMENTS_MAX_DEPTH,
        render_timeout: float = WEB_DOCUMENTS_RENDER_TIMEOUT,
        wait_selector: str | None = WEB_DOCUMENTS_WAIT_SELECTOR,
        user_agent: str = WEB_DOCUMENTS_USER_AGENT,
    ) -> None:
        """Initialize web document source.

        Args:
            urls: Seed URLs to crawl
            max_pages: Maximum pages to crawl per seed
            max_depth: Maximum crawl depth from seed
            render_timeout: Timeout for page rendering
            wait_selector: CSS selector to wait for before extraction
            user_agent: User agent string for requests

        Raises:
            DocumentSourceError: If no valid URLs provided
        """
        normalized = [self._normalize_url(url) for url in urls]
        self._seeds = [url for url in normalized if url]
        if not self._seeds:
            raise DocumentSourceError(
                "WEB_DOCUMENTS_URLS does not contain valid URLs to index."
            )
        self._max_pages = max(1, max_pages)
        self._max_depth = max(1, max_depth)
        self._render_timeout = max(1.0, render_timeout)
        self._wait_selector = wait_selector
        self._user_agent = user_agent
        self._playwright_timeout = None
        self.listing = SourceListing()
        # Urls the site answered 404/410 for: gone, as opposed to unreadable.
        self._gone: set[str] = set()

        timeout_config = httpx.Timeout(self._render_timeout, connect=10.0)
        # Keep-alive stays off: the hardened transport pins each request to a
        # verified IP, and a pooled connection keyed by that IP could be
        # reused for a different hostname sharing it.
        limits = httpx.Limits(max_connections=4, max_keepalive_connections=0)
        # Redirects are followed manually in _fetch_with_httpx so every hop —
        # a server-chosen URL, hence attacker-influenced — passes the SSRF
        # screen before a connection is made. The hardened client then pins
        # the connection to the address that screen verified: validating a
        # name and letting httpx resolve it again left a DNS-rebinding window
        # (a zero-TTL record answering "public", then "internal").
        self._client = create_hardened_async_client(
            headers={
                "User-Agent": self._user_agent,
                "Accept": "text/html,application/xhtml+xml;q=0.9",
                "Accept-Language": "it,it-IT;q=0.9,en;q=0.8",
                "Accept-Encoding": BOUNDED_ACCEPT_ENCODING,
            },
            follow_redirects=False,
            timeout=timeout_config,
            limits=limits,
        )

    async def iter_items(self) -> AsyncIterator[DocumentItem]:
        """Iterate over crawled documents asynchronously.

        A page that could not be fetched leaves ``self.listing`` incomplete,
        because the pages it links to were not discovered either. A linked page
        the site says is gone does not; a seed that is gone does, since a site
        rarely removes its own front page on purpose.
        """
        self.listing = SourceListing()
        self._gone.clear()
        async with self._playwright_page() as page:
            for seed in self._seeds:
                async for item in self._crawl_seed(seed, page):
                    yield item

    async def close(self) -> None:
        """Close HTTP client resources."""
        await self._client.aclose()

    async def _crawl_seed(self, seed_url: str, page) -> AsyncIterator[DocumentItem]:
        """Crawl a single seed URL and yield documents."""
        queue: deque[tuple[str, int]] = deque([(seed_url, 0)])
        queued = {seed_url}
        visited: set[str] = set()
        domain = self._normalize_domain(urlparse(seed_url).netloc)

        while queue and len(visited) < self._max_pages:
            current_url, depth = queue.popleft()
            queued.discard(current_url)
            if self._should_skip_url(current_url):
                continue

            html_tuple = await self._fetch_page(current_url, page)
            if not html_tuple:
                if depth == 0 or current_url not in self._gone:
                    self.listing.mark_incomplete(f"could not read {current_url}")
                continue
            html, final_url = html_tuple

            if self._normalize_domain(urlparse(final_url).netloc) != domain:
                # Often a login or maintenance page standing in for a while.
                self._mark_unread(current_url, depth)
                continue

            doc_id = self._document_id(final_url)
            if doc_id in visited:
                continue

            # BeautifulSoup parsing of a multi-megabyte page is CPU-bound:
            # off the event loop, or it stalls every other request.
            parsed = await asyncio.to_thread(
                parse_page,
                html,
                final_url,
                domain,
                self._normalize_domain,
                self._should_skip_url,
                self._normalize_parsed,
            )
            if not parsed or len(parsed[0]) < MIN_DOCUMENT_CHARS:
                self._mark_unread(final_url, depth)
                continue
            text, title, lang, links = parsed

            visited.add(doc_id)
            metadata = page_metadata(seed_url, final_url, title, lang, depth)
            fingerprint = compute_remote_fingerprint(final_url, text)
            yield DocumentItem(
                uid=f"web://{doc_id}",
                content=text,
                fingerprint=fingerprint,
                metadata=metadata,
            )

            if depth >= self._max_depth:
                continue
            for link in links:
                if (
                    link not in visited
                    and link not in queued
                    and len(queue) + len(visited) < self._max_pages
                ):
                    queue.append((link, depth + 1))
                    queued.add(link)
            # Yield control to avoid starvation on long crawls
            await asyncio.sleep(0)

    def _mark_unread(self, url: str, depth: int) -> None:
        """Note a page that answered without giving a document."""
        self.listing.unread.add(f"web://{self._document_id(url)}")
        if depth == 0:
            self.listing.mark_incomplete(f"no text in {url}")

    def current_uid(self, document_id: str, metadata: dict[str, Any]) -> str | None:
        """``document_id`` when this source stored it, else ``None``."""
        ours = metadata.get("origin") == "web" and document_id.startswith("web://")
        return document_id if ours else None

    async def _fetch_page(
        self,
        url: str,
        page,
    ) -> tuple[str, str] | None:
        """Fetch a page using Playwright or httpx fallback."""
        if page:
            rendered = await self._render_with_playwright(page, url)
            if rendered:
                return rendered
        fetched = await self._fetch_with_httpx(url)
        if page and url not in self._gone:
            # Without its scripts the page may be missing text and links.
            self.listing.mark_incomplete(f"could not render {url}")
        return fetched

    async def _url_allowed(self, url: str) -> bool:
        """SSRF screen for one outbound URL (crawled link or redirect hop)."""
        try:
            await assert_url_safe_async(url)
        except SsrfError as exc:
            logger.warning(f"[web-source] SSRF-blocked URL {url}: {exc}")
            return False
        return True

    async def _render_with_playwright(
        self,
        page,
        url: str,
    ) -> tuple[str, str] | None:
        """Render a page using Playwright.

        The target is screened before navigation, and the *final* URL is
        screened again afterwards: a server-side redirect can land the browser
        on an internal host, whose rendered content must then be discarded.
        """
        if not page:
            return None
        if not await self._url_allowed(url):
            return None
        try:
            response = await page.goto(
                url,
                wait_until="networkidle",
                timeout=int(self._render_timeout * 1000),
            )
            status = getattr(response, "status", None)
            if isinstance(status, int) and status >= 400:
                # A browser renders an error page like any other; indexing it
                # would replace the document with the error.
                logger.warning(f"[web-source] HTTP {status} on {url}")
                return None
            if self._wait_selector:
                await page.wait_for_selector(
                    self._wait_selector,
                    timeout=int(self._render_timeout * 1000),
                )
            else:
                await page.wait_for_load_state(
                    state="networkidle",
                    timeout=int(self._render_timeout * 1000),
                )
            if not await self._url_allowed(page.url):
                return None
            return await page.content(), page.url
        except Exception as exc:  # pragma: no cover
            timeout_type = self._playwright_timeout
            if timeout_type and isinstance(exc, timeout_type):
                logger.warning(f"[web-source] Timeout Playwright on {url}")
            else:
                logger.warning(f"[web-source] Error Playwright on {url}: {exc}")
        return None

    _MAX_REDIRECT_HOPS = 5

    async def _fetch_with_httpx(self, url: str) -> tuple[str, str] | None:
        """Fetch a page using httpx (fallback for non-JS pages).

        Redirects are followed manually so each hop — a server-chosen URL —
        passes the SSRF screen before it is fetched.
        """
        current = url
        try:
            for _ in range(self._MAX_REDIRECT_HOPS):
                if not await self._url_allowed(current):
                    return None
                async with self._client.stream("GET", current) as response:
                    # `next_request` is typed Optional even when
                    # has_redirect_location is True, so bind it before use.
                    next_request = response.next_request
                    if (
                        response.is_redirect
                        and response.has_redirect_location
                        and next_request is not None
                    ):
                        current = str(next_request.url)
                        continue
                    response.raise_for_status()
                    body = await self._read_capped(response, url)
                    if body is None:
                        return None
                    encoding = response.encoding or "utf-8"
                    return body.decode(encoding, errors="replace"), current
            logger.warning(f"[web-source] Too many redirects on {url}")
        except (httpx.HTTPError, SsrfError, LookupError) as exc:
            if isinstance(exc, httpx.HTTPStatusError):
                if exc.response.status_code in (404, 410):
                    self._gone.add(url)
            logger.warning(f"[web-source] HTTP failed on {url}: {exc}")
        return None

    @staticmethod
    async def _read_capped(response: httpx.Response, url: str) -> bytes | None:
        """Read a streamed body, refusing it past the size cap.

        A compressed body is inflated under the cap, never expanded first.
        """
        try:
            return await read_bounded(response, WEB_DOCUMENTS_MAX_BODY_BYTES)
        except BodyLimitError as exc:
            logger.warning(f"[web-source] Body refused on {url}: {exc}")
            return None

    def _playwright_page(self):
        """Context manager for Playwright page."""

        @contextlib.asynccontextmanager
        async def manager():
            runner_factory, timeout_exc = _load_playwright()
            if runner_factory is None:
                warn_missing_dependency("playwright", "sorgente web dinamica")
                yield None
                return
            playwright = await runner_factory().start()
            self._playwright_timeout = timeout_exc
            browser = None
            context = None
            try:
                browser = await playwright.chromium.launch(headless=True)
                context = await browser.new_context(user_agent=self._user_agent)
                # Screen every request the page makes (redirect hops and
                # sub-resources), not only the navigations checked around goto.
                await context.route("**/*", ssrf_route_guard)
                page = await context.new_page()
                yield page
            except Exception as exc:  # pragma: no cover
                logger.warning(f"[web-source] Playwright not available: {exc}")
                self.listing.mark_incomplete("the browser did not start")
                yield None
            finally:
                if context:
                    await context.close()
                if browser:
                    await browser.close()
                await playwright.stop()

        return manager()

    def _normalize_url(self, raw_url: str | None) -> str | None:
        """Normalize a URL string."""
        if not raw_url:
            return None
        trimmed = raw_url.strip()
        if not trimmed:
            return None
        if "://" not in trimmed:
            trimmed = f"https://{trimmed}"
        parsed = urlparse(trimmed)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            return None
        return self._normalize_parsed(parsed)

    def _normalize_parsed(self, parsed) -> str:
        """Normalize a parsed URL."""
        path = parsed.path or "/"
        normalized_path = path if path.startswith("/") else f"/{path}"
        query = f"?{parsed.query}" if parsed.query else ""
        return f"{parsed.scheme}://{parsed.netloc}{normalized_path}{query}"

    def _should_skip_url(self, url: str) -> bool:
        """Check if a URL should be skipped."""
        parsed = urlparse(url)
        extension = ""
        if "." in parsed.path.rsplit("/", 1)[-1]:
            _, _, candidate = parsed.path.rpartition(".")
            extension = f".{candidate.lower()}"
        if extension in BINARY_EXTENSIONS:
            return True

        hostname = parsed.hostname or ""
        # Block private/loopback/link-local IPs
        if any(hostname.startswith(prefix) for prefix in PRIVATE_IP_PREFIXES):
            return True
        # Block non-standard ports (SSRF protection)
        if parsed.port and parsed.port not in {80, 443}:
            return True

        # Domain allowlist if configured
        if WEB_DOCUMENTS_ALLOWLIST:
            domain = self._normalize_domain(hostname)
            allowed = {self._normalize_domain(d) for d in WEB_DOCUMENTS_ALLOWLIST}
            return domain not in allowed

        return False

    def _document_id(self, url: str) -> str:
        """Generate document ID from URL."""
        parsed = urlparse(url)
        path = parsed.path or "/"
        normalized_path = path if path.startswith("/") else f"/{path}"
        query = f"?{parsed.query}" if parsed.query else ""
        return f"{parsed.netloc}{normalized_path}{query}"

    def _normalize_domain(self, domain: str) -> str:
        """Normalize a domain name."""
        return domain.lower().removeprefix("www.")


def _create_web_source():
    """Factory function for web document source."""
    if not WEB_DOCUMENTS_ENABLED:
        return None
    if not WEB_DOCUMENTS_URLS:
        return None
    try:
        return WebDocumentSource(WEB_DOCUMENTS_URLS)
    except DocumentSourceError as exc:
        logger.warning(f"[web-source] {exc}")
        return None


register_source("web", _create_web_source)
