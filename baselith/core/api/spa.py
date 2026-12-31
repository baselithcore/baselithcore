"""
SPA-aware static file serving.

Plugin frontends are client-side-routed single-page apps (React Router /
Next.js) mounted at ``/<plugin>``. A plain :class:`starlette.staticfiles.StaticFiles`
only resolves the directory root to ``index.html``; any deep link
(``/auth/account``, ``/auth/reset-password``, an emailed verify-email URL, or
simply a browser reload on a client route) asks the server for a file that does
not exist on disk and gets a hard 404.

:class:`SPAStaticFiles` adds the standard history-API fallback: an unmatched
*non-asset* path is served ``index.html`` so the client router can take over.
Real missing assets (paths whose final segment has a file extension, e.g.
``/assets/app.js``) still 404 honestly instead of silently returning HTML.

Both mounts of a plugin's frontend also tell the browser when a file can never
change (:class:`HashedAssetStaticFiles`): a bundler puts a digest of the content
in the file name, so the next build has another name and the old one is safe to
keep. Without that a page load asks again for every bundle, only to be told 304.
"""

from __future__ import annotations

import re
from typing import Any

from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import Response
from starlette.staticfiles import StaticFiles

__all__ = ["HashedAssetStaticFiles", "SPAStaticFiles", "is_content_hashed"]

_IMMUTABLE = "public, max-age=31536000, immutable"

# ``name-<digest>.js`` / ``name.<digest>.css``: Vite and Rollup write 8 base64url
# characters, webpack and esbuild a longer hexadecimal string.
_HASHED_NAME = re.compile(
    r"[.-](?P<digest>[A-Za-z0-9_-]{8}|[0-9a-f]{8,64})\.(?:m?js|css|woff2?)$"
)


def is_content_hashed(path: str) -> bool:
    """Whether a static file's name is derived from its content.

    Deliberately strict: a wrong yes pins a stale file in browsers for a year,
    a wrong no costs one revalidation. So only scripts, styles and fonts in a
    bundler's own output directory count, and the digest must *look* random
    (``app-settings.css`` and ``app-20261223.js`` do not). Everything under
    ``_next/static/`` is versioned by Next.js itself.

    Args:
        path: Path relative to the mounted directory.
    """
    parts = path.replace("\\", "/").split("/")
    if parts[:2] == ["_next", "static"]:
        return len(parts) > 2
    if parts[0] != "assets":
        return False
    match = _HASHED_NAME.search(parts[-1])
    if match is None:
        return False
    digest = match["digest"]
    if not any(c.isdigit() for c in digest):
        return False
    if re.fullmatch(r"[0-9a-f]+", digest):
        return any(c.isalpha() for c in digest)
    return any(c.isupper() for c in digest) and any(c.islower() for c in digest)


class HashedAssetStaticFiles(StaticFiles):
    """:class:`StaticFiles` that lets browsers keep content-hashed bundles."""

    async def get_response(self, path: str, scope: Any) -> Response:
        response = await super().get_response(path, scope)
        if response.status_code in (200, 206, 304) and is_content_hashed(path):
            response.headers["Cache-Control"] = _IMMUTABLE
        return response


class SPAStaticFiles(HashedAssetStaticFiles):
    """:class:`StaticFiles` that falls back to ``index.html`` on deep links."""

    async def get_response(self, path: str, scope: Any) -> Response:
        # Starlette's StaticFiles.get_path() resolves a mount root to the
        # literal path "." (os.path.normpath("") == "."), not "" — a bare
        # `not path` check misses it, since "." is truthy and itself
        # contains a dot. Treat "", "." and a literal "index.html" as the
        # entry point explicitly; everything else falls back to "no
        # extension in the last segment" (a client-route deep link).
        last_segment = path.rsplit("/", 1)[-1]
        is_entry_point = (
            path in ("", ".") or last_segment == "index.html" or "." not in last_segment
        )
        try:
            response = await super().get_response(path, scope)
        except StarletteHTTPException as exc:
            # Only rescue genuine client-route deep links. A request for a
            # concrete asset (last segment has an extension) that is missing is
            # a real 404 and must stay one — masking it with HTML hides bugs.
            if exc.status_code == 404 and is_entry_point:
                response = await super().get_response("index.html", scope)
            else:
                raise
        if is_entry_point:
            # index.html is the SPA's mutable entry point: it must always
            # revalidate, or a cached copy keeps pointing at hashed bundles a
            # redeploy already deleted, producing a white screen.
            response.headers["Cache-Control"] = "no-cache"
        return response
