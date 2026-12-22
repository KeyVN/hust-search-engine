from __future__ import annotations

import asyncio
import gzip
import ssl
from urllib.parse import urlsplit

import httpx
import pytest

import crawler_nlp.sitemap_harvester as sitemap_harvester
from crawler_nlp.sitemap_harvester import (
    COMMON_SITEMAP_PATHS,
    HarvestedUrl,
    SitemapHarvestSummary,
    _parse_retry_after,
    harvest_sitemaps,
    harvest_sitemaps_async,
    mark_subdomains_has_sitemap,
    parse_robots_sitemaps,
    parse_sitemap_xml,
)


def _make_urlset(
    entries: list[tuple[str, str | None]],
    *,
    namespaced: bool = True,
) -> bytes:
    ns = ' xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"' if namespaced else ""
    parts = [f'<?xml version="1.0" encoding="UTF-8"?>\n<urlset{ns}>']
    for loc, lastmod in entries:
        parts.append("  <url>")
        parts.append(f"    <loc>{loc}</loc>")
        if lastmod is not None:
            parts.append(f"    <lastmod>{lastmod}</lastmod>")
        parts.append("  </url>")
    parts.append("</urlset>")
    return "\n".join(parts).encode("utf-8")


def _make_sitemapindex(locs: list[str], *, namespaced: bool = True) -> bytes:
    ns = ' xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"' if namespaced else ""
    parts = [f'<?xml version="1.0" encoding="UTF-8"?>\n<sitemapindex{ns}>']
    for loc in locs:
        parts.append(f"  <sitemap><loc>{loc}</loc></sitemap>")
    parts.append("</sitemapindex>")
    return "\n".join(parts).encode("utf-8")


def test_parse_robots_sitemaps_case_insensitive_relative_filter_and_dedup() -> None:
    robots_text = (
        "\ufeffUser-agent: *\r\n"
        "Disallow: /admin/\r\n"
        "# Sitemap: https://hust.edu.vn/commented-out.xml\r\n"
        "Sitemap: https://hust.edu.vn/sitemap.xml\r\n"
        "sitemap: /sitemap.xml # duplicate after resolving against base_url\r\n"
        "SITEMAP : https://HUST.EDU.VN:443/sitemap.xml#frag\r\n"
        "Sitemap: sub/extra-sitemap.xml\r\n"
        "siTeMap: //soict.hust.edu.vn/wp-sitemap.xml\r\n"
        "Sitemap: https://external.example.com/sitemap.xml\r\n"
        "Sitemap: ftp://hust.edu.vn/sitemap.xml\r\n"
        "Sitemap:    \r\n"
        "Sitemap: https://ts.hust.edu.vn/sitemap.php?b=2&a=1\r\n"
    )

    result = parse_robots_sitemaps(robots_text, "https://hust.edu.vn/robots.txt")

    assert result == [
        "https://hust.edu.vn/sitemap.xml",
        "https://hust.edu.vn/sub/extra-sitemap.xml",
        "https://soict.hust.edu.vn/wp-sitemap.xml",
        "https://ts.hust.edu.vn/sitemap.php?b=2&a=1",
    ]
    assert parse_robots_sitemaps("", "https://hust.edu.vn") == []


def test_parse_sitemap_xml_urlset_namespaced_and_plain() -> None:
    sitemap_url = "https://hust.edu.vn/sitemap.xml"
    entries = [
        ("https://HUST.EDU.VN:443/vi/news/tuyen-sinh/?utm_source=fb&fbclid=abc#sec", None),
        ("https://hust.edu.vn/vi/news/tuyen-sinh", "2026-12-01"),
        ("https://soict.hust.edu.vn/uploads/2026/quyet-dinh.pdf", "2026-11-15"),
        ("https://ctt.hust.edu.vn/docs/bieu-mau.DOCX", None),
        ("https://ts.hust.edu.vn/files/chi-tieu.xlsx", None),
        ("https://hust.edu.vn/slides/gioi-thieu.pptx", None),
        ("https://hust.edu.vn/notes/readme.txt", None),
        ("https://hust.edu.vn/legacy/thongbao.doc", None),
        ("https://hust.edu.vn/", None),
    ]

    for namespaced in (True, False):
        xml_bytes = _make_urlset(entries, namespaced=namespaced)
        child_sitemaps, harvested = parse_sitemap_xml(xml_bytes, sitemap_url)

        assert child_sitemaps == []
        by_url = {item.canonical_url: item for item in harvested}
        assert len(harvested) == 8
        assert set(by_url) == {
            "https://hust.edu.vn/vi/news/tuyen-sinh",
            "https://soict.hust.edu.vn/uploads/2026/quyet-dinh.pdf",
            "https://ctt.hust.edu.vn/docs/bieu-mau.DOCX",
            "https://ts.hust.edu.vn/files/chi-tieu.xlsx",
            "https://hust.edu.vn/slides/gioi-thieu.pptx",
            "https://hust.edu.vn/notes/readme.txt",
            "https://hust.edu.vn/legacy/thongbao.doc",
            "https://hust.edu.vn/",
        }

        news_item = by_url["https://hust.edu.vn/vi/news/tuyen-sinh"]
        assert news_item == HarvestedUrl(
            canonical_url="https://hust.edu.vn/vi/news/tuyen-sinh",
            subdomain="hust.edu.vn",
            doc_type="html",
            priority=5,
            discovery_source="sitemap",
            lastmod="2026-12-01",
            sitemap_url=sitemap_url,
        )

        assert by_url["https://hust.edu.vn/"].priority == 5
        assert by_url["https://hust.edu.vn/"].doc_type == "html"

        for doc_url in (
            "https://soict.hust.edu.vn/uploads/2026/quyet-dinh.pdf",
            "https://ctt.hust.edu.vn/docs/bieu-mau.DOCX",
            "https://ts.hust.edu.vn/files/chi-tieu.xlsx",
            "https://hust.edu.vn/slides/gioi-thieu.pptx",
            "https://hust.edu.vn/notes/readme.txt",
            "https://hust.edu.vn/legacy/thongbao.doc",
        ):
            assert by_url[doc_url].priority == 10
            assert by_url[doc_url].subdomain == urlsplit(doc_url).hostname


def test_parse_sitemap_xml_filters_out_of_scope_media_and_traps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        sitemap_harvester,
        "is_crawler_trap",
        lambda url: "/calendar/" in url or "action=print" in url,
    )

    xml_bytes = b"""<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"
        xmlns:image="http://www.google.com/schemas/sitemap-image/1.1">
  <url>
    <loc>https://hust.edu.vn/tin-tuc/su-kien.html</loc>
    <image:image>
      <image:loc>https://hust.edu.vn/uploads/su-kien-cover.html</image:loc>
    </image:image>
  </url>
  <url><loc>https://other-university.edu.vn/tin-tuc.html</loc></url>
  <url><loc>ftp://hust.edu.vn/file.pdf</loc></url>
  <url><loc>/relative/not-absolute.html</loc></url>
  <url><loc>https://hust.edu.vn/assets/banner.jpg</loc></url>
  <url><loc>https://hust.edu.vn/assets/app.min.js</loc></url>
  <url><loc>https://hust.edu.vn/assets/style.css</loc></url>
  <url><loc>https://hust.edu.vn/files/pack.zip</loc></url>
  <url><loc>https://hust.edu.vn/calendar/2026/12</loc></url>
  <url><loc>https://hust.edu.vn/bai-viet?action=print</loc></url>
</urlset>"""

    child_sitemaps, harvested = parse_sitemap_xml(xml_bytes, "https://hust.edu.vn/sitemap.xml")

    assert child_sitemaps == []
    assert [item.canonical_url for item in harvested] == ["https://hust.edu.vn/tin-tuc/su-kien.html"]


def test_parse_sitemap_xml_sitemapindex_namespaced_and_plain() -> None:
    locs = [
        "https://hust.edu.vn/post-sitemap.xml",
        "https://HUST.EDU.VN/post-sitemap.xml#dup",
        "https://soict.hust.edu.vn/page-sitemap.xml",
        "https://external.org/sitemap.xml",
    ]
    for namespaced in (True, False):
        xml_bytes = _make_sitemapindex(locs, namespaced=namespaced)
        children, harvested = parse_sitemap_xml(xml_bytes, "https://hust.edu.vn/sitemap_index.xml")
        assert children == [
            "https://hust.edu.vn/post-sitemap.xml",
            "https://soict.hust.edu.vn/page-sitemap.xml",
        ]
        assert harvested == []


def test_parse_sitemap_xml_gzip_auto_and_explicit() -> None:
    xml_bytes = _make_urlset([("https://hust.edu.vn/bao-cao.pdf", "2026-10-01")])
    gz_bytes = gzip.compress(xml_bytes)

    # Detected via .gz URL suffix and magic bytes
    _, harvested_by_ext = parse_sitemap_xml(gz_bytes, "https://hust.edu.vn/sitemap.xml.gz")
    assert [item.canonical_url for item in harvested_by_ext] == ["https://hust.edu.vn/bao-cao.pdf"]

    # Detected via gzip magic bytes even without .gz suffix
    _, harvested_by_magic = parse_sitemap_xml(gz_bytes, "https://hust.edu.vn/sitemap.xml")
    assert [item.canonical_url for item in harvested_by_magic] == ["https://hust.edu.vn/bao-cao.pdf"]

    # Forced is_gzip=True
    _, harvested_forced = parse_sitemap_xml(
        gz_bytes,
        "https://hust.edu.vn/custom-feed",
        is_gzip=True,
    )
    assert len(harvested_forced) == 1

    # Auto-decoded plain XML served from a .xml.gz URL
    _, harvested_decoded = parse_sitemap_xml(xml_bytes, "https://hust.edu.vn/sitemap.xml.gz")
    assert len(harvested_decoded) == 1

    # Explicitly disabled gzip treats gzip binary as invalid XML safely
    assert parse_sitemap_xml(gz_bytes, "https://hust.edu.vn/sitemap.xml.gz", is_gzip=False) == ([], [])

    # Corrupt gzip stream fails safely
    assert parse_sitemap_xml(b"\x1f\x8b\x08\x00corrupt-gzip", "https://hust.edu.vn/s.xml.gz") == (
        [],
        [],
    )


def test_parse_sitemap_xml_malformed_and_whitespace_tolerant() -> None:
    # Leading BOM + whitespace + unescaped '&' in query + unclosed tags
    mildly_broken = (
        b"\xef\xbb\xbf  \n\t <?xml version=\"1.0\" encoding=\"UTF-8\"?>\n"
        b"<urlset>\n"
        b"  <url>\n"
        b"    <loc>  https://hust.edu.vn/view?a=1&b=2  </loc>\n"
        b"    <lastmod>2026-12-05</lastmod>\n"
        b"  <url>\n"
        b"    <loc>https://hust.edu.vn/tai-lieu.pdf</loc>\n"
        b"</urlset"
    )
    children, harvested = parse_sitemap_xml(mildly_broken, "https://hust.edu.vn/sitemap.xml")
    assert children == []
    assert [item.canonical_url for item in harvested] == [
        "https://hust.edu.vn/view?a=1&b=2",
        "https://hust.edu.vn/tai-lieu.pdf",
    ]

    # Leading PHP warning before XML declaration
    with_php_noise = b"Notice: undefined index\n" + _make_urlset(
        [("https://hust.edu.vn/ok.html", None)]
    )
    _, from_noisy = parse_sitemap_xml(with_php_noise, "https://hust.edu.vn/sitemap.xml")
    assert [item.canonical_url for item in from_noisy] == ["https://hust.edu.vn/ok.html"]

    # Non-sitemap HTML, garbage, and empty payloads fail safely
    assert parse_sitemap_xml(b"<!DOCTYPE html><html><body>404</body></html>", "https://hust.edu.vn/sitemap.xml") == (
        [],
        [],
    )
    assert parse_sitemap_xml(b"<<< totally broken not xml >>>", "https://hust.edu.vn/sitemap.xml") == (
        [],
        [],
    )
    assert parse_sitemap_xml(b"", "https://hust.edu.vn/sitemap.xml") == ([], [])


def test_harvest_sitemaps_async_robots_multiple_sitemaps_and_multi_subdomain() -> None:
    routes: dict[str, bytes] = {
        "https://hust.edu.vn/robots.txt": (
            b"User-agent: *\n"
            b"Sitemap: https://hust.edu.vn/sitemap-news.xml\n"
            b"Sitemap: /sitemap-docs.xml\n"
        ),
        "https://hust.edu.vn/sitemap-news.xml": _make_urlset(
            [
                ("https://hust.edu.vn/tin-tuc/bai-1", "2026-12-01"),
                ("https://hust.edu.vn/tin-tuc/bai-2?utm_medium=social", None),
            ]
        ),
        "https://hust.edu.vn/sitemap-docs.xml": _make_urlset(
            [
                ("https://hust.edu.vn/tin-tuc/bai-2", "2026-12-02"),  # cross-sitemap duplicate
                ("https://hust.edu.vn/docs/quy-che.pdf", None),
            ]
        ),
        "https://soict.hust.edu.vn/robots.txt": (
            b"SITEMAP: https://soict.hust.edu.vn/soict.xml.gz\n"
        ),
        "https://soict.hust.edu.vn/soict.xml.gz": gzip.compress(
            _make_urlset(
                [
                    ("https://soict.hust.edu.vn/dao-tao/", None),
                    ("https://soict.hust.edu.vn/img/logo.png", None),
                ]
            )
        ),
    }

    def handler(request: httpx.Request) -> httpx.Response:
        body = routes.get(str(request.url))
        if body is None:
            return httpx.Response(404)
        return httpx.Response(200, content=body)

    async def _run() -> tuple[list[HarvestedUrl], SitemapHarvestSummary]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await harvest_sitemaps_async(
                [
                    "https://hust.edu.vn/",
                    "https://HUST.EDU.VN/en",  # duplicate host should scan once
                    "https://soict.hust.edu.vn",
                    "https://not-hust.example.com",  # ignored
                ],
                client=client,
            )

    urls, summary = asyncio.run(_run())

    by_url = {item.canonical_url: item for item in urls}
    assert set(by_url) == {
        "https://hust.edu.vn/tin-tuc/bai-1",
        "https://hust.edu.vn/tin-tuc/bai-2",
        "https://hust.edu.vn/docs/quy-che.pdf",
        "https://soict.hust.edu.vn/dao-tao",
    }
    assert by_url["https://hust.edu.vn/tin-tuc/bai-2"].lastmod == "2026-12-02"
    assert by_url["https://hust.edu.vn/docs/quy-che.pdf"].priority == 10
    assert summary == SitemapHarvestSummary(
        subdomains_scanned=2,
        sitemaps_fetched=3,
        urls_found=4,
        urls_by_subdomain={"hust.edu.vn": 3, "soict.hust.edu.vn": 1},
        errors=[],
        hosts_with_sitemap=("hust.edu.vn", "soict.hust.edu.vn"),
    )


def test_harvest_sitemaps_async_fallback_paths_when_robots_missing_or_empty() -> None:
    requested_paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        requested_paths.append(url)
        if url == "https://sv-ctt.hust.edu.vn/robots.txt":
            return httpx.Response(404)
        if url == "https://sv-ctt.hust.edu.vn/sitemap.xml":
            return httpx.Response(404)
        if url == "https://sv-ctt.hust.edu.vn/sitemap_index.xml":
            # Soft-404 HTML should be skipped so probing continues to /wp-sitemap.xml
            return httpx.Response(200, content=b"<!doctype html><html><body>Not found</body></html>")
        if url == "https://sv-ctt.hust.edu.vn/wp-sitemap.xml":
            return httpx.Response(
                200,
                content=_make_urlset([("https://sv-ctt.hust.edu.vn/huong-dan.html", None)]),
            )
        if url == "https://sme.hust.edu.vn/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /private/\n")
        if url == "https://sme.hust.edu.vn/vi/sitemap.xml":
            return httpx.Response(
                200,
                content=_make_urlset([("https://sme.hust.edu.vn/vi/gioi-thieu", None)]),
            )
        if url == "https://fami.hust.edu.vn/robots.txt":
            return httpx.Response(404)
        if url == "https://fami.hust.edu.vn/sitemap.xml.gz":
            return httpx.Response(
                200,
                content=gzip.compress(
                    _make_urlset([("https://fami.hust.edu.vn/giao-trinh.pdf", None)])
                ),
            )
        return httpx.Response(404)

    async def _run() -> tuple[list[HarvestedUrl], SitemapHarvestSummary]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await harvest_sitemaps_async(
                [
                    "https://sv-ctt.hust.edu.vn",
                    "https://sme.hust.edu.vn",
                    "https://fami.hust.edu.vn",
                ],
                client=client,
            )

    urls, summary = asyncio.run(_run())

    assert {item.canonical_url for item in urls} == {
        "https://sv-ctt.hust.edu.vn/huong-dan.html",
        "https://sme.hust.edu.vn/vi/gioi-thieu",
        "https://fami.hust.edu.vn/giao-trinh.pdf",
    }
    assert summary.errors == []
    assert summary.sitemaps_fetched == 3
    assert summary.subdomains_scanned == 3
    # Stopped probing sv-ctt after /wp-sitemap.xml succeeded
    assert "https://sv-ctt.hust.edu.vn/sitemap.xml.gz" not in requested_paths
    assert "https://sv-ctt.hust.edu.vn/vi/sitemap.xml" not in requested_paths
    # Verified all common fallback paths are tried in order for sme before hitting /vi/sitemap.xml
    for path in COMMON_SITEMAP_PATHS:
        assert f"https://sme.hust.edu.vn{path}" in requested_paths


def test_harvest_sitemaps_async_recursive_index_and_max_depth() -> None:
    routes: dict[str, bytes] = {
        "https://hust.edu.vn/robots.txt": b"Sitemap: https://hust.edu.vn/idx-0.xml\n",
        "https://hust.edu.vn/idx-0.xml": _make_sitemapindex(
            ["https://hust.edu.vn/idx-1.xml"]
        ),
        "https://hust.edu.vn/idx-1.xml": _make_sitemapindex(
            ["https://hust.edu.vn/idx-2.xml"]
        ),
        "https://hust.edu.vn/idx-2.xml": _make_sitemapindex(
            ["https://hust.edu.vn/leaf-3.xml"]
        ),
        "https://hust.edu.vn/leaf-3.xml": _make_urlset(
            [("https://hust.edu.vn/deep-page", None)]
        ),
    }

    def handler(request: httpx.Request) -> httpx.Response:
        body = routes.get(str(request.url))
        return httpx.Response(200, content=body) if body is not None else httpx.Response(404)

    async def _run(depth_limit: int) -> tuple[list[HarvestedUrl], SitemapHarvestSummary]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await harvest_sitemaps_async(
                ["https://hust.edu.vn"],
                max_depth=depth_limit,
                client=client,
            )

    urls_deep, summary_deep = asyncio.run(_run(3))
    assert [item.canonical_url for item in urls_deep] == ["https://hust.edu.vn/deep-page"]
    assert summary_deep.sitemaps_fetched == 4

    urls_shallow, summary_shallow = asyncio.run(_run(1))
    assert urls_shallow == []
    assert summary_shallow.sitemaps_fetched == 2  # idx-0 (depth 0) + idx-1 (depth 1)


def test_harvest_sitemaps_async_prevents_infinite_loops_and_respects_max_sitemaps_per_host() -> None:
    fetch_counts: dict[str, int] = {}

    loop_routes: dict[str, bytes] = {
        "https://hust.edu.vn/robots.txt": b"Sitemap: https://hust.edu.vn/a.xml\n",
        "https://hust.edu.vn/a.xml": _make_sitemapindex(
            [
                "https://hust.edu.vn/a.xml",  # self-loop
                "https://hust.edu.vn/b.xml",
            ]
        ),
        "https://hust.edu.vn/b.xml": _make_sitemapindex(
            [
                "https://hust.edu.vn/a.xml",  # cycle back to a.xml
                "https://hust.edu.vn/c.xml",
            ]
        ),
        "https://hust.edu.vn/c.xml": _make_urlset(
            [("https://hust.edu.vn/final-page", None)]
        ),
    }

    def loop_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        fetch_counts[url] = fetch_counts.get(url, 0) + 1
        body = loop_routes.get(url)
        return httpx.Response(200, content=body) if body is not None else httpx.Response(404)

    async def _run_loop() -> tuple[list[HarvestedUrl], SitemapHarvestSummary]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(loop_handler)) as client:
            return await harvest_sitemaps_async(["https://hust.edu.vn"], client=client)

    urls, summary = asyncio.run(_run_loop())
    assert [item.canonical_url for item in urls] == ["https://hust.edu.vn/final-page"]
    assert summary.sitemaps_fetched == 3
    assert fetch_counts["https://hust.edu.vn/a.xml"] == 1
    assert fetch_counts["https://hust.edu.vn/b.xml"] == 1
    assert fetch_counts["https://hust.edu.vn/c.xml"] == 1

    # Cap max_sitemaps_per_host=2: root index (1) + first child (2), remaining children skipped
    cap_routes: dict[str, bytes] = {
        "https://seee.hust.edu.vn/robots.txt": b"Sitemap: https://seee.hust.edu.vn/index.xml\n",
        "https://seee.hust.edu.vn/index.xml": _make_sitemapindex(
            [
                "https://seee.hust.edu.vn/child-1.xml",
                "https://seee.hust.edu.vn/child-2.xml",
                "https://seee.hust.edu.vn/child-3.xml",
            ]
        ),
        "https://seee.hust.edu.vn/child-1.xml": _make_urlset(
            [("https://seee.hust.edu.vn/p1", None)]
        ),
        "https://seee.hust.edu.vn/child-2.xml": _make_urlset(
            [("https://seee.hust.edu.vn/p2", None)]
        ),
        "https://seee.hust.edu.vn/child-3.xml": _make_urlset(
            [("https://seee.hust.edu.vn/p3", None)]
        ),
    }

    async def _run_cap() -> tuple[list[HarvestedUrl], SitemapHarvestSummary]:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda req: httpx.Response(200, content=cap_routes[str(req.url)]))
        ) as client:
            return await harvest_sitemaps_async(
                ["https://seee.hust.edu.vn"],
                max_sitemaps_per_host=2,
                client=client,
            )

    capped_urls, capped_summary = asyncio.run(_run_cap())
    assert capped_summary.sitemaps_fetched == 2
    assert len(capped_urls) == 1


def test_harvest_sitemaps_async_ssl_fallback_and_opt_out() -> None:
    secure_calls: list[str] = []
    insecure_calls: list[str] = []

    def secure_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        secure_calls.append(url)
        if request.url.host == "ts.hust.edu.vn":
            raise ssl.SSLCertVerificationError("certificate verify failed: unable to get local issuer certificate")
        if request.url.host == "ctt.hust.edu.vn":
            raise httpx.ConnectError("SSL: CERTIFICATE_VERIFY_FAILED")
        if request.url.host == "down.hust.edu.vn":
            raise httpx.ConnectError("Connection refused")
        return httpx.Response(404)

    def insecure_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        insecure_calls.append(url)
        if url == "https://ts.hust.edu.vn/robots.txt":
            return httpx.Response(200, text="Sitemap: https://ts.hust.edu.vn/sitemap.xml\n")
        if url == "https://ts.hust.edu.vn/sitemap.xml":
            return httpx.Response(
                200,
                content=_make_urlset([("https://ts.hust.edu.vn/de-an-tuyen-sinh.pdf", None)]),
            )
        if url == "https://ctt.hust.edu.vn/robots.txt":
            return httpx.Response(404)
        if url == "https://ctt.hust.edu.vn/sitemap.xml":
            return httpx.Response(
                200,
                content=_make_urlset([("https://ctt.hust.edu.vn/lich-thi", None)]),
            )
        return httpx.Response(404)

    async def _run(allow_insecure: bool) -> tuple[list[HarvestedUrl], SitemapHarvestSummary]:
        async with (
            httpx.AsyncClient(transport=httpx.MockTransport(secure_handler)) as sec,
            httpx.AsyncClient(transport=httpx.MockTransport(insecure_handler)) as insec,
        ):
            return await harvest_sitemaps_async(
                [
                    "https://ts.hust.edu.vn",
                    "https://ctt.hust.edu.vn",
                    "https://down.hust.edu.vn",
                ],
                allow_insecure_ssl=allow_insecure,
                client=sec,
                insecure_client=insec,
            )

    urls, summary = asyncio.run(_run(True))
    assert {item.canonical_url for item in urls} == {
        "https://ts.hust.edu.vn/de-an-tuyen-sinh.pdf",
        "https://ctt.hust.edu.vn/lich-thi",
    }
    # Host SSL bypass is cached after /robots.txt, so /sitemap.xml skips secure_client
    assert "https://ts.hust.edu.vn/sitemap.xml" not in secure_calls
    assert "https://ctt.hust.edu.vn/sitemap.xml" not in secure_calls
    assert "https://ts.hust.edu.vn/sitemap.xml" in insecure_calls
    # Non-SSL ConnectError on down.hust.edu.vn does NOT trigger insecure_client
    assert not any("down.hust.edu.vn" in u for u in insecure_calls)
    assert len(summary.errors) == 1
    assert "down.hust.edu.vn" in summary.errors[0]

    # When allow_insecure_ssl=False, insecure_client must never be used
    secure_calls.clear()
    insecure_calls.clear()
    urls_no_fallback, summary_no_fallback = asyncio.run(_run(False))
    assert urls_no_fallback == []
    assert insecure_calls == []
    assert len(summary_no_fallback.errors) == 3


def test_harvest_sitemaps_async_redirects_and_http_or_xml_errors() -> None:
    requested_hosts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_hosts.append(request.url.host)
        url = str(request.url)
        if url == "https://hust.edu.vn/robots.txt":
            return httpx.Response(
                200,
                text=(
                    "Sitemap: https://hust.edu.vn/redirect-ok.xml\n"
                    "Sitemap: https://hust.edu.vn/redirect-evil.xml\n"
                    "Sitemap: https://hust.edu.vn/server-error.xml\n"
                    "Sitemap: https://hust.edu.vn/broken-xml.xml\n"
                    "Sitemap: https://hust.edu.vn/timeout.xml\n"
                ),
            )
        if url == "https://hust.edu.vn/redirect-ok.xml":
            return httpx.Response(301, headers={"Location": "https://www.hust.edu.vn/real.xml"})
        if url == "https://www.hust.edu.vn/real.xml":
            return httpx.Response(200, content=_make_urlset([("https://www.hust.edu.vn/home", None)]))
        if url == "https://hust.edu.vn/redirect-evil.xml":
            return httpx.Response(302, headers={"Location": "https://evil.example.com/trap.xml"})
        if url == "https://hust.edu.vn/server-error.xml":
            return httpx.Response(500)
        if url == "https://hust.edu.vn/broken-xml.xml":
            return httpx.Response(200, content=b"<<<broken xml without sitemap root>>>")
        if url == "https://hust.edu.vn/timeout.xml":
            raise httpx.ReadTimeout("timed out")
        return httpx.Response(404)

    async def _run() -> tuple[list[HarvestedUrl], SitemapHarvestSummary]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await harvest_sitemaps_async(["https://hust.edu.vn"], client=client)

    urls, summary = asyncio.run(_run())

    assert [item.canonical_url for item in urls] == ["https://www.hust.edu.vn/home"]
    assert "evil.example.com" not in requested_hosts
    assert len(summary.errors) == 4
    assert summary.urls_found == 1

    # Empty or purely out-of-scope base_urls return empty cleanly
    async def _run_empty() -> tuple[list[HarvestedUrl], SitemapHarvestSummary]:
        return await harvest_sitemaps_async(["https://external.com", "not-a-url"])

    empty_urls, empty_summary = asyncio.run(_run_empty())
    assert empty_urls == []
    assert empty_summary == SitemapHarvestSummary(
        subdomains_scanned=0,
        sitemaps_fetched=0,
        urls_found=0,
        urls_by_subdomain={},
        errors=[],
    )


def test_harvest_sitemaps_sync_wrapper() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == "https://hust.edu.vn/robots.txt":
            return httpx.Response(200, text="Sitemap: https://hust.edu.vn/sitemap.xml\n")
        if str(request.url) == "https://hust.edu.vn/sitemap.xml":
            return httpx.Response(
                200,
                content=_make_urlset([("https://hust.edu.vn/thong-bao.pdf", "2026-12-09")]),
            )
        return httpx.Response(404)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        urls, summary = harvest_sitemaps(["https://hust.edu.vn"], client=client)
    finally:
        asyncio.run(client.aclose())

    assert len(urls) == 1
    assert urls[0].canonical_url == "https://hust.edu.vn/thong-bao.pdf"
    assert urls[0].priority == 10
    assert summary.urls_found == 1
    assert summary.errors == []


def test_harvest_sitemaps_async_cross_subdomain_index_and_default_clients(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created_verify_flags: list[object] = []
    real_async_client = httpx.AsyncClient

    def handler_for(verify: object) -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if request.url.host == "ts.hust.edu.vn" and verify is not False:
                raise ssl.SSLCertVerificationError("self-signed certificate")
            if url == "https://hust.edu.vn/robots.txt":
                return httpx.Response(200, text="Sitemap: https://hust.edu.vn/index.xml\n")
            if url == "https://hust.edu.vn/index.xml":
                return httpx.Response(
                    200,
                    content=_make_sitemapindex(["https://ts.hust.edu.vn/ts-feed.xml.gz"]),
                )
            if url == "https://ts.hust.edu.vn/ts-feed.xml.gz":
                return httpx.Response(
                    200,
                    content=gzip.compress(
                        _make_urlset([("https://ts.hust.edu.vn/tuyen-sinh-2026", None)])
                    ),
                )
            return httpx.Response(404)

        return httpx.MockTransport(handler)

    def fake_async_client(**kwargs: object) -> httpx.AsyncClient:
        verify = kwargs.get("verify", True)
        created_verify_flags.append(verify)
        return real_async_client(transport=handler_for(verify))

    monkeypatch.setattr(sitemap_harvester.httpx, "AsyncClient", fake_async_client)

    urls, summary = harvest_sitemaps(["https://hust.edu.vn"], max_sitemaps_per_host=1)

    assert [item.canonical_url for item in urls] == ["https://ts.hust.edu.vn/tuyen-sinh-2026"]
    assert summary == SitemapHarvestSummary(
        subdomains_scanned=1,
        sitemaps_fetched=2,
        urls_found=1,
        urls_by_subdomain={"ts.hust.edu.vn": 1},
        errors=[],
        hosts_with_sitemap=("hust.edu.vn", "ts.hust.edu.vn"),
    )
    assert created_verify_flags == [True, False]


@pytest.mark.parametrize(
    ("kwargs", "expected_message"),
    [
        ({"concurrency": 0}, "concurrency"),
        ({"per_host_concurrency": 0}, "per_host_concurrency"),
        ({"per_host_delay_seconds": -0.1}, "per_host_delay_seconds"),
        ({"max_retries": -1}, "max_retries"),
        ({"max_sitemaps_per_host": 0}, "max_sitemaps_per_host"),
        ({"max_depth": -1}, "max_depth"),
        ({"timeout_seconds": 0}, "timeout_seconds"),
    ],
)
def test_harvest_sitemaps_async_validates_arguments(
    kwargs: dict[str, int | float],
    expected_message: str,
) -> None:
    with pytest.raises(ValueError, match=expected_message):
        harvest_sitemaps(["https://hust.edu.vn"], **kwargs)


def test_parse_retry_after_seconds_http_date_clamp_and_fallback() -> None:
    from email.utils import format_datetime
    from datetime import datetime, timedelta, timezone

    assert _parse_retry_after("3", fallback_seconds=1.0) == 3.0
    assert _parse_retry_after("99", fallback_seconds=1.0, max_seconds=30.0) == 30.0
    assert _parse_retry_after("-5", fallback_seconds=2.0) == 0.0
    assert _parse_retry_after(None, fallback_seconds=4.0) == 4.0
    assert _parse_retry_after("not-a-date", fallback_seconds=2.0) == 2.0

    future_header = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=5), usegmt=True)
    parsed_future = _parse_retry_after(future_header, fallback_seconds=1.0)
    assert 3.0 <= parsed_future <= 6.0

    far_future = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=120), usegmt=True)
    assert _parse_retry_after(far_future, fallback_seconds=1.0, max_seconds=30.0) == 30.0


def test_harvest_sitemaps_async_per_host_concurrency_and_delay() -> None:
    active_by_host: dict[str, int] = {}
    max_active_by_host: dict[str, int] = {}
    timestamps_by_host: dict[str, list[float]] = {}

    async def _run() -> tuple[list[HarvestedUrl], SitemapHarvestSummary]:
        loop = asyncio.get_running_loop()

        class _SlowTransport(httpx.AsyncBaseTransport):
            async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
                host = request.url.host
                active_by_host[host] = active_by_host.get(host, 0) + 1
                max_active_by_host[host] = max(max_active_by_host.get(host, 0), active_by_host[host])
                timestamps_by_host.setdefault(host, []).append(loop.time())
                try:
                    await asyncio.sleep(0.02)
                    url = str(request.url)
                    if url == "https://sme.hust.edu.vn/robots.txt":
                        return httpx.Response(
                            200,
                            text=(
                                "Sitemap: https://sme.hust.edu.vn/s1.xml\n"
                                "Sitemap: https://sme.hust.edu.vn/s2.xml\n"
                                "Sitemap: https://sme.hust.edu.vn/s3.xml\n"
                            ),
                        )
                    return httpx.Response(
                        200,
                        content=_make_urlset([(f"https://sme.hust.edu.vn/page-{url[-5]}", None)]),
                    )
                finally:
                    active_by_host[host] -= 1

        async with httpx.AsyncClient(transport=_SlowTransport()) as client:
            return await harvest_sitemaps_async(
                ["https://sme.hust.edu.vn"],
                concurrency=8,
                per_host_concurrency=1,
                per_host_delay_seconds=0.05,
                client=client,
            )

    urls, summary = asyncio.run(_run())
    assert len(urls) == 3
    assert summary.sitemaps_fetched == 3
    assert summary.hosts_with_sitemap == ("sme.hust.edu.vn",)
    assert max_active_by_host["sme.hust.edu.vn"] == 1
    times = timestamps_by_host["sme.hust.edu.vn"]
    assert len(times) == 4
    for prev, curr in zip(times, times[1:]):
        assert curr - prev >= 0.04


def test_harvest_sitemaps_async_retries_429_and_503_with_retry_after(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempts: dict[str, int] = {}
    sleep_calls: list[float] = []
    real_sleep = asyncio.sleep

    async def fake_sleep(delay: float) -> None:
        sleep_calls.append(delay)
        await real_sleep(0)

    monkeypatch.setattr(sitemap_harvester.asyncio, "sleep", fake_sleep)

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        count = attempts.get(url, 0) + 1
        attempts[url] = count
        if url == "https://sme.hust.edu.vn/robots.txt":
            return httpx.Response(
                200,
                text=(
                    "Sitemap: https://sme.hust.edu.vn/rate-limited.xml\n"
                    "Sitemap: https://sme.hust.edu.vn/unavailable.xml\n"
                ),
            )
        if url == "https://sme.hust.edu.vn/rate-limited.xml":
            if count == 1:
                return httpx.Response(429, headers={"Retry-After": "2"})
            return httpx.Response(
                200,
                content=_make_urlset([("https://sme.hust.edu.vn/ok-after-429", None)]),
            )
        if url == "https://sme.hust.edu.vn/unavailable.xml":
            if count <= 2:
                return httpx.Response(503)
            return httpx.Response(
                200,
                content=_make_urlset([("https://sme.hust.edu.vn/ok-after-503", None)]),
            )
        return httpx.Response(404)

    async def _run() -> tuple[list[HarvestedUrl], SitemapHarvestSummary]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await harvest_sitemaps_async(
                ["https://sme.hust.edu.vn"],
                per_host_delay_seconds=0.0,
                client=client,
            )

    urls, summary = asyncio.run(_run())
    assert {item.canonical_url for item in urls} == {
        "https://sme.hust.edu.vn/ok-after-429",
        "https://sme.hust.edu.vn/ok-after-503",
    }
    assert summary.errors == []
    assert summary.hosts_with_sitemap == ("sme.hust.edu.vn",)
    assert attempts["https://sme.hust.edu.vn/rate-limited.xml"] == 2
    assert attempts["https://sme.hust.edu.vn/unavailable.xml"] == 3
    assert 2.0 in sleep_calls
    assert 1.0 in sleep_calls


def test_mark_subdomains_has_sitemap_updates_and_deduplicates() -> None:
    executed: list[tuple[str, object]] = []

    class _FakeCursor:
        rowcount = 2

        def __enter__(self) -> _FakeCursor:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def execute(self, sql: str, params: object = None) -> None:
            executed.append((sql, params))

    class _FakeConn:
        def cursor(self) -> _FakeCursor:
            return _FakeCursor()

    assert mark_subdomains_has_sitemap([], conn=_FakeConn()) == 0
    assert executed == []

    updated = mark_subdomains_has_sitemap(
        ["SME.HUST.EDU.VN", "sme.hust.edu.vn.", " soict.hust.edu.vn ", ""],
        conn=_FakeConn(),
    )
    assert updated == 2
    assert len(executed) == 1
    sql, params = executed[0]
    assert "UPDATE discovered_subdomains" in sql
    assert "has_sitemap = TRUE" in sql
    assert "subdomain = ANY(%s)" in sql
    assert params == (["sme.hust.edu.vn", "soict.hust.edu.vn"],)


def test_harvest_sitemaps_shared_ip_rate_limit_and_429_circuit_breaker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Two distinct hosts resolving to the SAME IP must serialize through 1 semaphore
    in_flight = 0
    max_in_flight = 0
    sleep_calls: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleep_calls.append(seconds)

    monkeypatch.setattr(sitemap_harvester.asyncio, "sleep", fake_sleep)

    async def shared_ip_handler(request: httpx.Request) -> httpx.Response:
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        try:
            await asyncio.sleep(0)
            url = str(request.url)
            if url.endswith("/robots.txt"):
                host = request.url.host
                return httpx.Response(200, text=f"Sitemap: https://{host}/sitemap.xml\n")
            if url.endswith("/sitemap.xml"):
                host = request.url.host
                return httpx.Response(200, content=_make_urlset([(f"https://{host}/page", None)]))
            return httpx.Response(404)
        finally:
            in_flight -= 1

    async def _run_shared_ip() -> tuple[list[HarvestedUrl], SitemapHarvestSummary]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(shared_ip_handler)) as client:
            return await harvest_sitemaps_async(
                ["https://hust.edu.vn", "https://sme.hust.edu.vn"],
                concurrency=8,
                per_host_concurrency=1,
                per_ip_delay_seconds=1.5,
                resolve_ip_fn=lambda _h: "202.191.59.134",
                client=client,
            )

    urls, summary = asyncio.run(_run_shared_ip())
    assert max_in_flight == 1
    assert summary.errors == []
    assert {u.subdomain for u in urls} == {"hust.edu.vn", "sme.hust.edu.vn"}
    assert any(s > 0 for s in sleep_calls)

    # 2. Circuit breaker stops fetching remaining child sitemaps after max_consecutive_429
    requested: list[str] = []

    def breaker_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        requested.append(url)
        if url == "https://sme.hust.edu.vn/robots.txt":
            return httpx.Response(
                200,
                text="\n".join(
                    f"Sitemap: https://sme.hust.edu.vn/s{i}.xml" for i in range(1, 6)
                ),
            )
        return httpx.Response(429, headers={"Retry-After": "1"})

    async def _run_breaker() -> SitemapHarvestSummary:
        async with httpx.AsyncClient(transport=httpx.MockTransport(breaker_handler)) as client:
            _, res = await harvest_sitemaps_async(
                ["https://sme.hust.edu.vn"],
                per_host_concurrency=1,
                per_ip_delay_seconds=0.0,
                max_retries=1,
                max_consecutive_429=2,
                resolve_ip_fn=lambda _h: "202.191.59.134",
                client=client,
            )
            return res

    breaker_summary = asyncio.run(_run_breaker())
    child_requests = [u for u in requested if u.endswith(".xml")]
    # Each child retries once (2 HTTP hits), circuit opens after 2 consecutive failed children (4 hits total)
    assert len(child_requests) == 4
    assert len(breaker_summary.errors) >= 2


