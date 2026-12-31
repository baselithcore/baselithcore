"""SPAStaticFiles: history-API fallback + entry-point no-cache header.

Regression coverage for a real bug: Starlette's StaticFiles.get_path()
resolves a mount root to the literal path "." (os.path.normpath("") == "."),
not "" — a bare `not path` check misses it, silently skipping the no-cache
header on the actual root request while appearing to work in an isolated
test that (incorrectly) passes path="".
"""

from __future__ import annotations

from pathlib import Path

import pytest
from starlette.applications import Starlette
from starlette.routing import Mount
from starlette.testclient import TestClient

from baselith.core.api.spa import (
    HashedAssetStaticFiles,
    SPAStaticFiles,
    is_content_hashed,
)


@pytest.fixture
def client(tmp_path: Path) -> TestClient:
    (tmp_path / "index.html").write_text("<html>spa</html>", encoding="utf-8")
    assets = tmp_path / "assets"
    assets.mkdir()
    (assets / "app.js").write_text("console.log('hi')", encoding="utf-8")

    app = Starlette(
        routes=[Mount("/app", app=SPAStaticFiles(directory=str(tmp_path), html=True))]
    )
    return TestClient(app)


def test_root_serves_index_with_no_cache(client: TestClient) -> None:
    res = client.get("/app/")
    assert res.status_code == 200
    assert res.headers.get("cache-control") == "no-cache"


def test_deep_link_falls_back_to_index_with_no_cache(client: TestClient) -> None:
    # A client-side route (no file on disk, no extension) is rescued to
    # index.html so the SPA router can take over.
    res = client.get("/app/plugin/does-not-exist")
    assert res.status_code == 200
    assert res.headers.get("cache-control") == "no-cache"


def test_real_asset_is_served_without_no_cache(client: TestClient) -> None:
    res = client.get("/app/assets/app.js")
    assert res.status_code == 200
    assert res.headers.get("cache-control") != "no-cache"


def test_missing_asset_404s_honestly(client: TestClient) -> None:
    # A concrete path with a file extension that doesn't exist must stay a
    # real 404 — masking it as HTML would hide broken asset references.
    res = client.get("/app/assets/does-not-exist.js")
    assert res.status_code == 404


@pytest.mark.parametrize(
    "path",
    [
        "assets/index-Bx3kQ9_a.js",  # Vite, Rollup
        "assets/main.0c1f2a3b.css",  # webpack
        "assets/inter-0c1f2a3b4d5e6f70.woff2",
        "_next/static/chunks/main-app.js",  # versioned by Next.js itself
        "_next/static/BUILD/_buildManifest.js",
    ],
)
def test_a_name_that_carries_a_digest_is_recognised(path: str) -> None:
    assert is_content_hashed(path)


@pytest.mark.parametrize(
    "path",
    [
        "index.html",
        "index-Bx3kQ9_a.js",  # not a bundler's output directory
        "assets/app.js",
        "assets/app-settings.js",  # eight letters, a word
        "assets/app-Settings.js",
        "assets/report-20261223.css",  # eight digits, a date
        "assets/photo-IMG_1234.js",
        "assets/logo-Bx3kQ9_a.png",  # images are often named by hand
        "docs/assets/index-Bx3kQ9_a.js",
        "_next/data/x.json",
    ],
)
def test_a_name_chosen_by_a_person_is_not(path: str) -> None:
    """A wrong yes would pin a stale file in browsers for a year."""
    assert not is_content_hashed(path)


@pytest.mark.parametrize("mount", [HashedAssetStaticFiles, SPAStaticFiles])
def test_hashed_bundles_are_kept_and_the_rest_revalidated(
    tmp_path: Path, mount: type[HashedAssetStaticFiles]
) -> None:
    assets = tmp_path / "assets"
    assets.mkdir()
    (assets / "index-Bx3kQ9_a.js").write_text("1", encoding="utf-8")
    (assets / "app.js").write_text("1", encoding="utf-8")
    client = TestClient(
        Starlette(routes=[Mount("/p", app=mount(directory=str(tmp_path)))])
    )

    kept = client.get("/p/assets/index-Bx3kQ9_a.js")
    assert kept.headers["cache-control"] == "public, max-age=31536000, immutable"
    again = client.get(
        "/p/assets/index-Bx3kQ9_a.js", headers={"if-none-match": kept.headers["etag"]}
    )
    assert again.status_code == 304
    assert "immutable" in again.headers["cache-control"]

    assert "cache-control" not in client.get("/p/assets/app.js").headers
    missing = client.get("/p/assets/index-Zz3kQ9_a.js")
    assert missing.status_code == 404
    assert "cache-control" not in missing.headers
