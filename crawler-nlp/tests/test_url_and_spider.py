from __future__ import annotations

import asyncio
import base64
import datetime as dt
import hashlib
import ipaddress
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from OpenSSL import SSL
from scrapy.exceptions import DownloadCancelledError, IgnoreRequest
from scrapy.http import HtmlResponse, Request, Response
from twisted.python.failure import Failure
from twisted.web._newclient import ResponseFailed

from crawler_nlp.config import (
    DEFAULT_ALLOW_INSECURE_SSL_DOMAINS,
    DEFAULT_SEED_URLS,
    DEFAULT_SPA_DOMAINS,
    CrawlerSettings,
)
from crawler_nlp.crawl_models import (
    AttachmentDownloadPayload,
    CrawledPagePayload,
    CrawlStatusEvent,
    KnownUrlState,
    deserialize_crawl_item,
    serialize_crawl_item,
)
from crawler_nlp.spider import (
    ATTACHMENT_PRIORITY,
    HTML_PRIORITY,
    SEED_PRIORITY,
    HustClientContextFactory,
    HustRequestFingerprinter,
    HustSpider,
    SpiderStreamResult,
    SpooledAttachment,
    build_scrapy_settings,
    extract_html_content,
    iter_spooled_items,
    run_spider_collect,
    run_spider_stream,
    should_abort_playwright_request,
)
from crawler_nlp.url_utils import (
    DOCUMENT_EXTENSIONS,
    MEDIA_EXTENSIONS,
    canonicalize_url,
    clean_filename_to_title,
    compute_doc_id,
    detect_doc_type,
    extract_subdomain,
    is_allowed_hust_url,
    is_crawler_trap,
)


# ---------------------------------------------------------------------------
# Helpers for TLS certificate generation and local HTTP server tests
# ---------------------------------------------------------------------------


def _generate_ca_and_leaf(
    common_name: str,
    san_dns: str,
) -> tuple[bytes, bytes, bytes]:
    """Generate a test CA cert and a leaf cert+key signed by that CA."""
    now = dt.datetime.now(dt.timezone.utc)
    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, f"Test CA {common_name}")])
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(days=1))
        .not_valid_after(now + dt.timedelta(days=30))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(ca_key, hashes.SHA256())
    )

    leaf_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    leaf_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
    leaf_cert = (
        x509.CertificateBuilder()
        .subject_name(leaf_name)
        .issuer_name(ca_name)
        .public_key(leaf_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(days=1))
        .not_valid_after(now + dt.timedelta(days=30))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName(san_dns), x509.IPAddress(ipaddress.IPv4Address("127.0.0.1"))]),
            critical=False,
        )
        .sign(ca_key, hashes.SHA256())
    )

    ca_pem = ca_cert.public_bytes(serialization.Encoding.PEM)
    leaf_pem = leaf_cert.public_bytes(serialization.Encoding.PEM)
    leaf_key_pem = leaf_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    return ca_pem, leaf_pem, leaf_key_pem


class _DummyTLSProtocol:
    def __init__(self) -> None:
        from types import SimpleNamespace

        self.factory = SimpleNamespace(wrappedFactory=None)
        self.failures: list[Failure] = []

    def failVerification(self, failure: Failure) -> None:
        self.failures.append(failure)


def _run_memory_tls_handshake(
    factory: HustClientContextFactory,
    hostname: str,
    leaf_pem: bytes,
    leaf_key_pem: bytes,
) -> list[Failure]:
    """Perform a real OpenSSL memory-BIO handshake using factory.creatorForNetloc."""
    from cryptography.hazmat.primitives.serialization import load_pem_private_key

    server_ctx = SSL.Context(SSL.TLS_SERVER_METHOD)
    server_ctx.use_certificate(x509.load_pem_x509_certificate(leaf_pem))
    server_ctx.use_privatekey(load_pem_private_key(leaf_key_pem, password=None))

    proto = _DummyTLSProtocol()
    creator = factory.creatorForNetloc(hostname.encode("ascii"), 443)
    client_conn = creator.clientConnectionForTLS(proto)  # type: ignore[arg-type]
    client_conn.set_connect_state()

    server_conn = SSL.Connection(server_ctx, None)
    server_conn.set_accept_state()

    def _pump(src: SSL.Connection, dst: SSL.Connection) -> None:
        try:
            data = src.bio_read(65536)
            if data:
                dst.bio_write(data)
        except SSL.WantReadError:
            pass

    for _ in range(20):
        client_done = False
        server_done = False
        try:
            client_conn.do_handshake()
            client_done = True
        except SSL.WantReadError:
            pass
        _pump(client_conn, server_conn)

        try:
            server_conn.do_handshake()
            server_done = True
        except SSL.WantReadError:
            pass
        _pump(server_conn, client_conn)

        if client_done and server_done:
            return proto.failures

    raise AssertionError("TLS handshake did not complete within 20 BIO rounds")


# ---------------------------------------------------------------------------
# 1. URL Utilities Tests
# ---------------------------------------------------------------------------


def test_url_utils_preserves_existing_canonicalization_behavior() -> None:
    assert (
        canonicalize_url("HTTPS://HUST.EDU.VN:443/vi/news/?b=2&utm_source=fb&a=1&fbclid=x#sec")
        == "https://hust.edu.vn/vi/news?a=1&b=2"
    )
    assert (
        canonicalize_url("https://sv-ctt.hust.edu.vn/#/thong-bao?utm_medium=web&id=5")
        == "https://sv-ctt.hust.edu.vn/#/thong-bao?id=5"
    )
    assert (
        canonicalize_url("https://hust.edu.vn/#/ignored")
        == "https://hust.edu.vn/"
    )
    assert len(compute_doc_id("https://hust.edu.vn/")) == 64
    assert extract_subdomain("https://soict.hust.edu.vn/vi") == "soict.hust.edu.vn"


def test_is_allowed_hust_url_accepts_hust_and_rejects_external_or_non_http() -> None:
    assert is_allowed_hust_url("https://hust.edu.vn/")
    assert is_allowed_hust_url("http://soict.hust.edu.vn/vi/tuyen-sinh")
    assert is_allowed_hust_url("https://sv-ctt.hust.edu.vn/#/thong-bao")
    assert is_allowed_hust_url("https://a.b.hust.edu.vn:8443/path")

    assert not is_allowed_hust_url("")
    assert not is_allowed_hust_url("   ")
    assert not is_allowed_hust_url("ftp://hust.edu.vn/file.pdf")
    assert not is_allowed_hust_url("mailto:info@hust.edu.vn")
    assert not is_allowed_hust_url("javascript:void(0)")
    assert not is_allowed_hust_url("https://fakehust.edu.vn/")
    assert not is_allowed_hust_url("https://hust.edu.vn.evil.com/")
    assert not is_allowed_hust_url("https://google.com/?q=hust.edu.vn")
    assert not is_allowed_hust_url("http://127.0.0.1:8000/")


def test_document_and_media_extensions_and_detect_doc_type() -> None:
    assert DOCUMENT_EXTENSIONS == frozenset({"pdf", "docx", "doc", "xlsx", "pptx", "txt"})
    for ext in ("jpg", "jpeg", "png", "svg", "mp4", "mp3", "woff2", "css", "js", "zip", "rar"):
        assert ext in MEDIA_EXTENSIONS

    assert detect_doc_type("https://hust.edu.vn/files/QuyetDinh.PDF?download=1") == "pdf"
    assert detect_doc_type("https://hust.edu.vn/files/mau.docx") == "docx"
    assert detect_doc_type("https://hust.edu.vn/files/mau.doc") == "doc"
    assert detect_doc_type("https://hust.edu.vn/files/diem.xlsx") == "xlsx"
    assert detect_doc_type("https://hust.edu.vn/files/slide.pptx") == "pptx"
    assert detect_doc_type("https://hust.edu.vn/files/readme.txt") == "txt"
    assert detect_doc_type("https://hust.edu.vn/tin-tuc/hoc-bong") == "html"
    assert detect_doc_type("https://hust.edu.vn/index.php?id=10") == "html"
    assert detect_doc_type("https://hust.edu.vn/assets/logo.png") is None
    assert detect_doc_type("https://hust.edu.vn/assets/app.min.js") is None
    assert detect_doc_type("https://hust.edu.vn/assets/style.css") is None
    assert detect_doc_type("https://hust.edu.vn/archive/docs.zip") is None

    # Headers override / complement URL without extension
    assert (
        detect_doc_type(
            "https://hust.edu.vn/download?id=12",
            content_type="application/octet-stream",
            content_disposition='attachment; filename="Ke_hoach_2026.docx"',
        )
        == "docx"
    )
    assert (
        detect_doc_type(
            "https://hust.edu.vn/download?id=13",
            content_type="application/octet-stream",
            content_disposition="attachment; filename*=UTF-8''Th%C3%B4ng%20b%C3%A1o.pdf",
        )
        == "pdf"
    )
    assert (
        detect_doc_type(
            "https://hust.edu.vn/download?id=14",
            content_type="application/zip",
            content_disposition='attachment; filename="sheet.xlsx"',
        )
        == "xlsx"
    )
    assert (
        detect_doc_type(
            "https://hust.edu.vn/files/doc.pdf",
            content_type="text/html; charset=utf-8",
        )
        == "html"
    )
    assert (
        detect_doc_type(
            "https://hust.edu.vn/api/data",
            content_type="application/json",
        )
        is None
    )
    assert (
        detect_doc_type(
            "https://hust.edu.vn/styles/site.css",
            content_type="text/plain; charset=utf-8",
        )
        is None
    )


def test_clean_filename_to_title() -> None:
    assert (
        clean_filename_to_title(
            "https://hust.edu.vn/uploads/2026/Thong_bao-hoc_bong_HUST_K68.pdf?v=2#page=1"
        )
        == "Thong bao hoc bong HUST K68"
    )
    assert clean_filename_to_title("Quyet%20dinh_123.docx") == "Quyet dinh 123"
    assert clean_filename_to_title("QD.123_2026.pdf") == "QD.123 2026"
    assert clean_filename_to_title("") == ""


# ---------------------------------------------------------------------------
# 2. Config and Models Tests
# ---------------------------------------------------------------------------


def test_crawler_settings_from_env_defaults_and_overrides() -> None:
    defaults = CrawlerSettings.from_env({})
    assert defaults.max_pages == 5000
    assert defaults.max_depth == 4
    assert defaults.download_delay == 1.0
    assert defaults.concurrent_requests == 8
    assert defaults.tika_base_url == "http://tika:9998"
    assert defaults.tika_timeout_seconds == 30.0
    assert defaults.max_attachment_bytes == 31457280
    assert defaults.search_service_base_url == "http://search-service:8080"
    assert defaults.internal_api_key == "changeme_internal_api_key"
    assert defaults.spa_domains == DEFAULT_SPA_DOMAINS
    assert defaults.allow_insecure_ssl_domains == DEFAULT_ALLOW_INSECURE_SSL_DOMAINS
    assert defaults.custom_ca_bundle is None
    assert defaults.seed_urls == DEFAULT_SEED_URLS
    assert defaults.crawl_interval_minutes == 360
    assert defaults.enable_scheduler is False

    custom = CrawlerSettings.from_env(
        {
            "MAX_PAGES": "40",
            "MAX_DEPTH": "3",
            "DOWNLOAD_DELAY": "0.25",
            "CONCURRENT_REQUESTS": "4",
            "TIKA_BASE_URL": "http://localhost:19998",
            "TIKA_TIMEOUT_SECONDS": "15.5",
            "MAX_ATTACHMENT_BYTES": "1048576",
            "SEARCH_SERVICE_BASE_URL": "http://localhost:18080",
            "INTERNAL_API_KEY": "secret-123",
            "SPA_DOMAINS": "sv-ctt.hust.edu.vn, ctt.hust.edu.vn",
            "ALLOW_INSECURE_SSL_DOMAINS": "",
            "CUSTOM_CA_BUNDLE": "/etc/ssl/hust-ca.pem",
            "CRAWL_SEED_URLS": "https://hust.edu.vn/, https://soict.hust.edu.vn/",
            "CRAWL_INTERVAL_MINUTES": "120",
            "ENABLE_SCHEDULER": "true",
        }
    )
    assert custom.max_pages == 40
    assert custom.max_depth == 3
    assert custom.download_delay == 0.25
    assert custom.concurrent_requests == 4
    assert custom.tika_base_url == "http://localhost:19998"
    assert custom.tika_timeout_seconds == 15.5
    assert custom.max_attachment_bytes == 1048576
    assert custom.search_service_base_url == "http://localhost:18080"
    assert custom.internal_api_key == "secret-123"
    assert custom.spa_domains == ("sv-ctt.hust.edu.vn", "ctt.hust.edu.vn")
    assert custom.allow_insecure_ssl_domains == ()
    assert custom.custom_ca_bundle == "/etc/ssl/hust-ca.pem"
    assert custom.seed_urls == ("https://hust.edu.vn/", "https://soict.hust.edu.vn/")
    assert custom.crawl_interval_minutes == 120
    assert custom.enable_scheduler is True
    assert CrawlerSettings.from_dict(custom.to_dict()) == custom

    with pytest.raises(ValueError):
        CrawlerSettings.from_env({"ENABLE_SCHEDULER": "maybe"})


def test_crawl_models_contracts_and_serialization_roundtrip() -> None:
    now = dt.datetime(2026, 12, 8, 10, 30, 0, tzinfo=dt.timezone.utc)
    state = KnownUrlState.from_mapping(
        {
            "doc_id": "a" * 64,
            "canonical_url": "https://hust.edu.vn/",
            "etag": '"v1"',
            "last_modified": "Mon, 07 Dec 2026 00:00:00 GMT",
            "content_hash": "b" * 64,
            "consecutive_failures": 1,
            "sync_status": "SYNCED",
        }
    )
    assert state.etag == '"v1"'

    # Compatibility with crawl_sync.load_known_url_states() (canonical_url as outer dict key)
    state_from_key = KnownUrlState.from_mapping(
        {
            "doc_id": "a" * 64,
            "etag": '"v1"',
            "last_modified": "Mon, 07 Dec 2026 00:00:00 GMT",
            "content_hash": "b" * 64,
            "consecutive_failures": 1,
            "sync_status": "SYNCED",
        },
        canonical_url="https://hust.edu.vn/",
    )
    assert state_from_key == state

    with pytest.raises(KeyError):
        KnownUrlState.from_mapping({"doc_id": "a" * 64})
    with pytest.raises(ValueError):
        KnownUrlState.from_mapping({"doc_id": "a" * 64}, canonical_url="   ")

    page = CrawledPagePayload(
        doc_id="a" * 64,
        canonical_url="https://hust.edu.vn/",
        subdomain="hust.edu.vn",
        doc_type="html",
        title_raw="Trang chủ HUST",
        content_raw="Đại học Bách khoa Hà Nội",
        content_hash="c" * 64,
        etag='"v2"',
        last_modified=None,
        http_status=200,
        published_at=now,
        crawled_at=now,
    )
    att = AttachmentDownloadPayload(
        doc_id="d" * 64,
        canonical_url="https://hust.edu.vn/qd.pdf",
        subdomain="hust.edu.vn",
        doc_type="pdf",
        filename="qd.pdf",
        anchor_text="Quyết định học bổng",
        raw_bytes=b"%PDF-1.4\x00binary",
        etag=None,
        last_modified=None,
        http_status=200,
        crawled_at=now,
    )
    evt = CrawlStatusEvent(
        doc_id="e" * 64,
        canonical_url="https://hust.edu.vn/old",
        http_status=404,
        etag=None,
        last_modified=None,
        event_type="gone",
    )

    assert deserialize_crawl_item(serialize_crawl_item(page)) == page
    assert deserialize_crawl_item(serialize_crawl_item(att)) == att
    assert deserialize_crawl_item(serialize_crawl_item(evt)) == evt

    with pytest.raises(ValueError):
        CrawlStatusEvent(
            doc_id="f" * 64,
            canonical_url="https://hust.edu.vn/x",
            http_status=500,
            etag=None,
            last_modified=None,
            event_type="invalid_status",  # type: ignore[arg-type]
        )


# ---------------------------------------------------------------------------
# 3. Spider Unit Tests (async start, Playwright fallback, priority, events)
# ---------------------------------------------------------------------------


def test_spider_async_start_conditional_headers_and_selective_playwright() -> None:
    # Exact dict shape returned by crawl_sync.load_known_url_states() (without inner canonical_url)
    known = {
        "https://hust.edu.vn/": {
            "doc_id": compute_doc_id("https://hust.edu.vn/"),
            "etag": '"etag-1"',
            "last_modified": "Tue, 08 Dec 2026 00:00:00 GMT",
            "content_hash": "b" * 64,
            "consecutive_failures": 0,
            "sync_status": "SYNCED",
        }
    }
    settings = CrawlerSettings()
    spider = HustSpider(
        settings=settings,
        seeds=[
            "https://hust.edu.vn/?utm_source=test",
            "https://sv-ctt.hust.edu.vn/#/thong-bao",
            "https://sv-ctt.hust.edu.vn/files/qd.pdf",
            "https://ts.hust.edu.vn/",
            "https://external-evil.com/",
            "mailto:test@hust.edu.vn",
        ],
        known_urls=known,
    )

    async def _collect() -> list[Request]:
        return [req async for req in spider.start()]

    reqs = asyncio.run(_collect())
    by_url = {req.url: req for req in reqs}
    assert set(by_url.keys()) == {
        "https://hust.edu.vn/",
        "https://sv-ctt.hust.edu.vn/#/thong-bao",
        "https://sv-ctt.hust.edu.vn/files/qd.pdf",
        "https://ts.hust.edu.vn/",
    }

    main_req = by_url["https://hust.edu.vn/"]
    assert main_req.priority == SEED_PRIORITY
    assert main_req.headers.get(b"If-None-Match") == b'"etag-1"'
    assert main_req.headers.get(b"If-Modified-Since") == b"Tue, 08 Dec 2026 00:00:00 GMT"
    assert not main_req.meta.get("playwright")

    spa_req = by_url["https://sv-ctt.hust.edu.vn/#/thong-bao"]
    assert spa_req.meta.get("playwright") is True
    assert spa_req.meta.get("playwright_context") == "default"
    assert spa_req.meta.get("playwright_context_kwargs") == {"ignore_https_errors": False}

    # Attachment on SPA host must NOT trigger Playwright and must get higher priority
    spa_pdf_req = by_url["https://sv-ctt.hust.edu.vn/files/qd.pdf"]
    assert not spa_pdf_req.meta.get("playwright")
    assert spa_pdf_req.priority == ATTACHMENT_PRIORITY


def test_request_fingerprinter_preserves_spa_hash_routes() -> None:
    fp = HustRequestFingerprinter()
    r_spa1 = Request("https://sv-ctt.hust.edu.vn/#/thong-bao")
    r_spa2 = Request("https://sv-ctt.hust.edu.vn/#/lich-thi")
    assert fp.fingerprint(r_spa1) != fp.fingerprint(r_spa2)

    r_norm1 = Request("https://hust.edu.vn/news/?utm_source=fb#top")
    r_norm2 = Request("https://HUST.EDU.VN/news")
    assert fp.fingerprint(r_norm1) == fp.fingerprint(r_norm2)


def test_spider_playwright_thin_html_fallback_and_safe_error_recovery() -> None:
    spider = HustSpider(settings=CrawlerSettings(spa_domains=("spa.hust.edu.vn",)))
    thin_html = b"<html><head><title>SPA Shell</title></head><body><div id='app'>Loading</div></body></html>"

    # Non-SPA host with thin HTML must NOT open Playwright and must emit skipped
    non_spa_url = "https://hust.edu.vn/thin-non-spa"
    non_spa_req = Request(non_spa_url, meta={"handle_httpstatus_all": True})
    non_spa_resp = HtmlResponse(url=non_spa_url, request=non_spa_req, body=thin_html, encoding="utf-8", status=200)
    non_spa_out = list(spider.parse(non_spa_resp))
    assert len(non_spa_out) == 1
    assert isinstance(non_spa_out[0], CrawlStatusEvent)
    assert non_spa_out[0].event_type == "skipped"
    assert non_spa_out[0].skip_reason == "thin_content"

    # Explicit SPA host with thin HTML retries once via Playwright
    thin_url = "https://spa.hust.edu.vn/spa-page"
    req1 = Request(thin_url, meta={"handle_httpstatus_all": True})
    resp1 = HtmlResponse(url=thin_url, request=req1, body=thin_html, encoding="utf-8", status=200)
    out1 = list(spider.parse(resp1))

    assert len(out1) == 1
    retry_req = out1[0]
    assert isinstance(retry_req, Request)
    assert retry_req.meta["playwright"] is True
    assert retry_req.meta["playwright_retried"] is True
    assert retry_req.dont_filter is True
    assert b"If-None-Match" not in retry_req.headers

    # Even if Playwright still renders < 60 chars, it must emit skipped (not junk payload) and NOT retry again
    resp2 = HtmlResponse(
        url=thin_url,
        request=retry_req,
        body=thin_html,
        encoding="utf-8",
        status=200,
    )
    out2 = list(spider.parse(resp2))
    assert len(out2) == 1
    assert isinstance(out2[0], CrawlStatusEvent)
    assert out2[0].event_type == "skipped"
    assert out2[0].skip_reason == "thin_content"

    # If Playwright crashes/cannot start during fallback retry, recover static payload safely
    assert list(spider.handle_error(Failure(RuntimeError("No request")))) == []
    fail_obj = Failure(RuntimeError("Executable doesn't exist"))
    fail_obj.request = retry_req  # type: ignore[attr-defined]
    recovered_out = list(spider.handle_error(fail_obj))
    assert len(recovered_out) == 1
    assert isinstance(recovered_out[0], CrawledPagePayload)
    assert recovered_out[0].canonical_url == thin_url

    # Oversized download cancellation must NOT emit transient_failure
    oversized_req = Request("https://hust.edu.vn/big.pdf")
    cancel_fail = Failure(DownloadCancelledError("Received 500 bytes which is larger than download max size (100)"))
    cancel_fail.request = oversized_req  # type: ignore[attr-defined]
    assert list(spider.handle_error(cancel_fail)) == []

    # headers_received signal via PyDispatcher robustApply must not raise TypeError
    from scrapy import signals
    from scrapy.crawler import Crawler
    from scrapy.exceptions import StopDownload
    from scrapy.http.headers import Headers

    custom_settings = CrawlerSettings(max_attachment_bytes=100)
    crawler = Crawler(HustSpider, build_scrapy_settings(custom_settings))
    bound_spider = HustSpider.from_crawler(crawler, settings=custom_settings)
    res_ok = crawler.signals.send_catch_log(
        signal=signals.headers_received,
        request=Request("https://hust.edu.vn/files/ok.pdf"),
        headers=Headers({b"Content-Type": b"application/pdf"}),
        body_length=50,
        spider=bound_spider,
    )
    assert all(r[1] is None for r in res_ok)

    res_big = crawler.signals.send_catch_log(
        signal=signals.headers_received,
        request=Request("https://hust.edu.vn/files/huge.pdf"),
        headers=Headers({b"Content-Type": b"application/pdf"}),
        body_length=500,
        spider=bound_spider,
    )
    assert any(isinstance(r[1], Failure) and isinstance(r[1].value, StopDownload) for r in res_big)

    res_img = crawler.signals.send_catch_log(
        signal=signals.headers_received,
        request=Request("https://hust.edu.vn/img/logo"),
        headers=Headers({b"Content-Type": b"image/png"}),
        body_length=50,
        spider=bound_spider,
    )
    assert any(isinstance(r[1], Failure) and isinstance(r[1].value, StopDownload) for r in res_img)

    res_redirect = crawler.signals.send_catch_log(
        signal=signals.headers_received,
        request=Request("https://hust.edu.vn/redirect"),
        headers=Headers({b"Location": b"https://hust.edu.vn/next", b"Content-Type": b"application/json"}),
        body_length=0,
        spider=bound_spider,
    )
    assert all(r[1] is None for r in res_redirect)

    # Real network failure emits transient_failure
    net_req = Request("https://hust.edu.vn/timeout")
    net_fail = Failure(TimeoutError("timed out"))
    net_fail.request = net_req  # type: ignore[attr-defined]
    net_out = list(spider.handle_error(net_fail))
    assert len(net_out) == 1
    assert isinstance(net_out[0], CrawlStatusEvent)
    assert net_out[0].event_type == "transient_failure"

    # IgnoreRequest must emit skipped event with appropriate skip_reason
    ign_fail = Failure(IgnoreRequest("off-scope URL blocked"))
    ign_fail.request = net_req  # type: ignore[attr-defined]
    ign_out = list(spider.handle_error(ign_fail))
    assert len(ign_out) == 1
    assert isinstance(ign_out[0], CrawlStatusEvent)
    assert ign_out[0].event_type == "skipped"
    assert ign_out[0].skip_reason == "off_scope_redirect"

    robots_fail = Failure(IgnoreRequest("Forbidden by robots.txt"))
    robots_fail.request = net_req  # type: ignore[attr-defined]
    robots_out = list(spider.handle_error(robots_fail))
    assert len(robots_out) == 1
    assert isinstance(robots_out[0], CrawlStatusEvent)
    assert robots_out[0].event_type == "skipped"
    assert robots_out[0].skip_reason == "robots_txt"


def test_spider_status_events_link_prioritization_and_attachment_limit() -> None:
    spider = HustSpider(settings=CrawlerSettings(max_attachment_bytes=32))

    # 304, 404, 410, 503, 403
    for status, expected in [(304, "not_modified"), (404, "gone"), (410, "gone"), (503, "transient_failure")]:
        url = f"https://hust.edu.vn/status-{status}"
        resp = Response(url=url, status=status, request=Request(url))
        items = list(spider.parse(resp))
        assert len(items) == 1
        assert isinstance(items[0], CrawlStatusEvent)
        assert items[0].event_type == expected
        assert items[0].http_status == status

    forbidden = Response(url="https://hust.edu.vn/secret", status=403, request=Request("https://hust.edu.vn/secret"))
    forbidden_out = list(spider.parse(forbidden))
    assert len(forbidden_out) == 1
    assert isinstance(forbidden_out[0], CrawlStatusEvent)
    assert forbidden_out[0].event_type == "skipped"
    assert forbidden_out[0].skip_reason == "non_2xx_http_403"

    # HTML with >= 200 chars + attachment/html/media/external links
    long_text = "Đại học Bách khoa Hà Nội thông báo tuyển sinh và học bổng sinh viên. " * 6
    html_body = (
        f"<html><head><title>Tin tức</title></head><body>"
        f"<p>{long_text}</p>"
        f"<a href='/files/thong_bao.pdf'>Thông báo chính thức</a>"
        f"<a href='/files/icon_link.docx'><img alt='Biểu mẫu DOCX'/></a>"
        f"<a href='/tin-tuc/bai-1?utm_source=zalo'>Bài 1</a>"
        f"<a href='/img/banner.png'>Banner</a>"
        f"<a href='https://evil.example.com/phish'>Ngoài phạm vi</a>"
        f"</body></html>"
    ).encode("utf-8")
    page_url = "https://hust.edu.vn/tin-tuc"
    page_resp = HtmlResponse(url=page_url, status=200, body=html_body, encoding="utf-8", request=Request(page_url))
    outputs = list(spider.parse(page_resp))

    payload = outputs[0]
    assert isinstance(payload, CrawledPagePayload)
    assert payload.doc_type == "html"
    assert payload.content_hash == hashlib.sha256(
        f"{payload.title_raw}\n{payload.content_raw}".encode("utf-8")
    ).hexdigest()

    child_reqs = [item for item in outputs[1:] if isinstance(item, Request)]
    child_by_url = {req.url: req for req in child_reqs}
    assert set(child_by_url.keys()) == {
        "https://hust.edu.vn/files/thong_bao.pdf",
        "https://hust.edu.vn/files/icon_link.docx",
        "https://hust.edu.vn/tin-tuc/bai-1",
    }
    assert child_by_url["https://hust.edu.vn/files/thong_bao.pdf"].priority == ATTACHMENT_PRIORITY
    assert child_by_url["https://hust.edu.vn/files/thong_bao.pdf"].meta["anchor_text"] == "Thông báo chính thức"
    assert child_by_url["https://hust.edu.vn/files/icon_link.docx"].meta["anchor_text"] == "Biểu mẫu DOCX"
    assert child_by_url["https://hust.edu.vn/tin-tuc/bai-1"].priority == HTML_PRIORITY

    # Attachment within limit vs exceeding max_attachment_bytes (32 bytes)
    ok_pdf = Response(
        url="https://hust.edu.vn/files/ok.pdf",
        status=200,
        body=b"%PDF-1.4 small",
        request=Request("https://hust.edu.vn/files/ok.pdf", meta={"anchor_text": "Tài liệu nhỏ"}),
    )
    ok_out = list(spider.parse(ok_pdf))
    assert len(ok_out) == 1
    assert isinstance(ok_out[0], AttachmentDownloadPayload)
    assert ok_out[0].filename == "ok.pdf"
    assert ok_out[0].anchor_text == "Tài liệu nhỏ"

    big_pdf = Response(
        url="https://hust.edu.vn/files/big.pdf",
        status=200,
        body=b"%PDF-1.4 " + (b"x" * 100),
        request=Request("https://hust.edu.vn/files/big.pdf"),
    )
    big_pdf_out = list(spider.parse(big_pdf))
    assert len(big_pdf_out) == 1
    assert isinstance(big_pdf_out[0], CrawlStatusEvent)
    assert big_pdf_out[0].event_type == "skipped"
    assert big_pdf_out[0].skip_reason == "oversized_attachment"


# ---------------------------------------------------------------------------
# 4. Per-Domain TLS / ClientContextFactory Tests
# ---------------------------------------------------------------------------


def test_client_context_factory_per_domain_tls_and_custom_ca_bundle(tmp_path: Path) -> None:
    _, leaf_ts_pem, leaf_ts_key = _generate_ca_and_leaf("ts.hust.edu.vn", "ts.hust.edu.vn")
    ca_a_pem, leaf_hust_pem, leaf_hust_key = _generate_ca_and_leaf("hust.edu.vn", "hust.edu.vn")
    _, untrusted_hust_pem, untrusted_hust_key = _generate_ca_and_leaf("hust.edu.vn", "hust.edu.vn")

    ca_bundle = tmp_path / "hust-ca.pem"
    ca_bundle.write_bytes(ca_a_pem)

    factory = HustClientContextFactory(
        allow_insecure_ssl_domains=("ts.hust.edu.vn",),
        custom_ca_bundle=str(ca_bundle),
    )

    # ts.hust.edu.vn is in allow_insecure_ssl_domains -> untrusted self-signed cert succeeds
    failures_ts = _run_memory_tls_handshake(factory, "ts.hust.edu.vn", leaf_ts_pem, leaf_ts_key)
    assert failures_ts == []

    # hust.edu.vn signed by custom_ca_bundle succeeds cleanly
    failures_hust_ok = _run_memory_tls_handshake(factory, "hust.edu.vn", leaf_hust_pem, leaf_hust_key)
    assert failures_hust_ok == []

    # hust.edu.vn signed by an untrusted CA fails TLS handshake!
    with pytest.raises(SSL.Error):
        _run_memory_tls_handshake(factory, "hust.edu.vn", untrusted_hust_pem, untrusted_hust_key)

    # Hostname mismatch fails TLS verification even when signed by trusted CA
    with pytest.raises(SSL.Error):
        _run_memory_tls_handshake(factory, "soict.hust.edu.vn", leaf_hust_pem, leaf_hust_key)

    # Verify from_crawler picks up ALLOW_INSECURE_SSL_DOMAINS and CUSTOM_CA_BUNDLE
    from scrapy.crawler import Crawler

    scrapy_settings = build_scrapy_settings(
        CrawlerSettings(
            allow_insecure_ssl_domains=("ts.hust.edu.vn",),
            custom_ca_bundle=str(ca_bundle),
        )
    )
    crawler = Crawler(HustSpider, scrapy_settings)
    crawler_factory = HustClientContextFactory.from_crawler(crawler)
    assert crawler_factory.is_insecure_domain("ts.hust.edu.vn")
    assert not crawler_factory.is_insecure_domain("hust.edu.vn")
    assert crawler_factory.custom_ca_bundle == str(ca_bundle)

    with pytest.raises(FileNotFoundError):
        HustClientContextFactory(custom_ca_bundle=str(tmp_path / "missing.pem"))


# ---------------------------------------------------------------------------
# 5. End-to-End Subprocess Runner Integration Tests (Repeated Cycles Safe)
# ---------------------------------------------------------------------------


def test_run_spider_collect_e2e_repeated_cycles_robots_priorities_and_events() -> None:
    long_body = "Đại học Bách khoa Hà Nội thông báo tuyển sinh học bổng nghiên cứu khoa học. " * 6
    thin_body = "<div>Loading SPA</div>"
    index_links = "".join(
        f'<a href="/extra-{i}.html">Trang phụ {i}</a>' for i in range(1, 10)
    )
    index_html = (
        "<html><head><title>Cổng thông tin</title></head><body>"
        f"<p>{long_body}</p>"
        f"{index_links}"
        '<a href="/files/quyet_dinh.pdf">Quyết định học bổng</a>'
        '<a href="/files/oversized.pdf">Tài liệu quá khổ</a>'
        '<a href="/private/secret.html">Riêng tư</a>'
        '<a href="/static/logo.png">Ảnh logo</a>'
        '<a href="/thin-spa">SPA mỏng</a>'
        '<a href="https://outside.example.org/page">Ngoài trường</a>'
        "</body></html>"
    ).encode("utf-8")

    visited_paths: list[str] = []

    class MockHustHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            visited_paths.append(self.path)
            if self.path == "/robots.txt":
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.end_headers()
                self.wfile.write(b"User-agent: *\nDisallow: /private/\n")
            elif self.path == "/":
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("ETag", '"home-v1"')
                self.end_headers()
                self.wfile.write(index_html)
            elif self.path == "/thin-spa":
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(f"<html><head><title>Thin</title></head><body>{thin_body}</body></html>".encode("utf-8"))
            elif self.path.startswith("/extra-"):
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(
                    f"<html><head><title>Extra {self.path}</title></head><body><p>{long_body}</p></body></html>".encode("utf-8")
                )
            elif self.path == "/files/quyet_dinh.pdf":
                pdf_bytes = b"%PDF-1.4 sample content"
                self.send_response(200)
                self.send_header("Content-Type", "application/pdf")
                self.send_header("Content-Length", str(len(pdf_bytes)))
                self.end_headers()
                self.wfile.write(pdf_bytes)
            elif self.path == "/files/oversized.pdf":
                huge_bytes = b"%PDF-1.4 " + (b"A" * 512)
                self.send_response(200)
                self.send_header("Content-Type", "application/pdf")
                self.send_header("Content-Length", str(len(huge_bytes)))
                self.end_headers()
                self.wfile.write(huge_bytes)
            elif self.path == "/unchanged":
                if self.headers.get("If-None-Match") == '"unchanged-v1"':
                    self.send_response(304)
                    self.end_headers()
                else:
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b"changed")
            elif self.path == "/gone":
                self.send_response(410)
                self.end_headers()
            elif self.path == "/flaky":
                self.send_response(503)
                self.end_headers()
            else:
                self.send_response(404)
                self.end_headers()

    server = ThreadingHTTPServer(("127.0.0.1", 0), MockHustHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base_url = f"http://127.0.0.1:{server.server_address[1]}"
        settings = CrawlerSettings(
            max_pages=8,
            max_depth=2,
            download_delay=0.0,
            concurrent_requests=2,
            max_attachment_bytes=128,
        )
        # Exact dict shape returned by crawl_sync.load_known_url_states() (without inner canonical_url)
        known_urls = {
            f"{base_url}/unchanged": {
                "doc_id": compute_doc_id(f"{base_url}/unchanged"),
                "etag": '"unchanged-v1"',
                "last_modified": None,
                "content_hash": None,
                "consecutive_failures": 0,
                "sync_status": "SYNCED",
            }
        }
        seeds = [
            f"{base_url}/",
            f"{base_url}/unchanged",
            f"{base_url}/gone",
            f"{base_url}/flaky",
            "https://evil.example.org/skip",
        ]

        # Cycle 1 (with Playwright enabled: thin-spa falls back safely even if Chromium is absent)
        items_1, pages_1 = run_spider_collect(
            settings,
            seeds=seeds,
            known_urls=known_urls,
            allow_hosts=("127.0.0.1",),
            enable_playwright=True,
        )
        assert pages_1 >= 4
        assert "/private/secret.html" not in visited_paths
        assert "/static/logo.png" not in visited_paths

        attachments = [x for x in items_1 if isinstance(x, AttachmentDownloadPayload)]
        assert [a.filename for a in attachments] == ["quyet_dinh.pdf"]
        assert attachments[0].anchor_text == "Quyết định học bổng"
        assert attachments[0].raw_bytes == b"%PDF-1.4 sample content"

        events_by_url = {
            x.canonical_url: x for x in items_1 if isinstance(x, CrawlStatusEvent)
        }
        assert events_by_url[f"{base_url}/unchanged"].event_type == "not_modified"
        assert events_by_url[f"{base_url}/gone"].event_type == "gone"
        assert events_by_url[f"{base_url}/flaky"].event_type == "transient_failure"

        # Cycle 2 in the SAME process must succeed without Twisted ReactorNotRestartable
        items_2, pages_2 = run_spider_collect(
            settings,
            seeds=[f"{base_url}/", f"{base_url}/unchanged"],
            known_urls=known_urls,
            allow_hosts=("127.0.0.1",),
            enable_playwright=False,
        )
        assert pages_2 >= 2
        assert any(
            isinstance(x, CrawledPagePayload) and x.canonical_url == f"{base_url}/"
            for x in items_2
        )
        assert any(
            isinstance(x, CrawlStatusEvent)
            and x.canonical_url == f"{base_url}/unchanged"
            and x.event_type == "not_modified"
            for x in items_2
        )

        # Check Scrapy settings builder output
        scrapy_cfg = build_scrapy_settings(settings, enable_playwright=True)
        assert scrapy_cfg["ROBOTSTXT_OBEY"] is True
        assert (
            scrapy_cfg["SCHEDULER_PRIORITY_QUEUE"]
            == "scrapy.pqueues.DownloaderAwarePriorityQueue"
        )
        assert scrapy_cfg["AUTOTHROTTLE_ENABLED"] is True
        assert scrapy_cfg["AUTOTHROTTLE_START_DELAY"] == 0.25
        assert scrapy_cfg["AUTOTHROTTLE_MAX_DELAY"] == 10.0
        assert scrapy_cfg["AUTOTHROTTLE_TARGET_CONCURRENCY"] == float(
            getattr(settings, "per_domain_concurrent_requests", 3)
        )
        assert scrapy_cfg["CLOSESPIDER_PAGECOUNT"] == 8
        assert scrapy_cfg["DEPTH_LIMIT"] == 2
        assert scrapy_cfg["DOWNLOAD_DELAY"] == 0.0
        assert scrapy_cfg["CONCURRENT_REQUESTS"] == getattr(
            settings, "global_concurrent_requests", 2
        )
        assert scrapy_cfg["CONCURRENT_REQUESTS_PER_DOMAIN"] == getattr(
            settings, "per_domain_concurrent_requests", 3
        )
        assert (
            scrapy_cfg["PLAYWRIGHT_ABORT_REQUEST"]
            == "crawler_nlp.spider.should_abort_playwright_request"
        )

        default_cfg = build_scrapy_settings(CrawlerSettings(), enable_playwright=True)
        assert default_cfg["CONCURRENT_REQUESTS"] == 32
        assert default_cfg["CONCURRENT_REQUESTS_PER_DOMAIN"] == 3
        assert default_cfg["AUTOTHROTTLE_ENABLED"] is True
        assert default_cfg["AUTOTHROTTLE_START_DELAY"] == 1.0
        assert default_cfg["AUTOTHROTTLE_MAX_DELAY"] == 10.0
        assert default_cfg["AUTOTHROTTLE_TARGET_CONCURRENCY"] == 3.0
        assert default_cfg["DOWNLOAD_TIMEOUT"] == 15
        assert default_cfg["PLAYWRIGHT_DEFAULT_NAVIGATION_TIMEOUT"] == 18000
        assert (
            default_cfg["SCHEDULER_PRIORITY_QUEUE"]
            == "scrapy.pqueues.DownloaderAwarePriorityQueue"
        )
        assert (
            default_cfg["PLAYWRIGHT_ABORT_REQUEST"]
            == "crawler_nlp.spider.should_abort_playwright_request"
        )

        no_pw_cfg = build_scrapy_settings(CrawlerSettings(), enable_playwright=False)
        assert "PLAYWRIGHT_ABORT_REQUEST" not in no_pw_cfg
    finally:
        server.shutdown()
        server.server_close()


# ---------------------------------------------------------------------------
# 6. Priority Queue, Playwright Abort, Trap Filtering, Stream Spool, SSL Fallback
# ---------------------------------------------------------------------------


def test_build_scrapy_settings_custom_concurrency_and_playwright_abort() -> None:
    custom_like = SimpleNamespace(
        max_depth=3,
        download_delay=0.5,
        concurrent_requests=8,
        global_concurrent_requests=24,
        per_domain_concurrent_requests=4,
        allow_insecure_ssl_domains=("ts.hust.edu.vn",),
        allow_insecure_ssl_fallback_hust=False,
        custom_ca_bundle=None,
        max_pages=100,
    )
    cfg = build_scrapy_settings(custom_like, enable_playwright=True)  # type: ignore[arg-type]
    assert cfg["CONCURRENT_REQUESTS"] == 24
    assert cfg["CONCURRENT_REQUESTS_PER_DOMAIN"] == 4
    assert cfg["AUTOTHROTTLE_ENABLED"] is True
    assert cfg["AUTOTHROTTLE_START_DELAY"] == 0.5
    assert cfg["AUTOTHROTTLE_MAX_DELAY"] == 10.0
    assert cfg["AUTOTHROTTLE_TARGET_CONCURRENCY"] == 4.0
    assert cfg["ALLOW_INSECURE_SSL_FALLBACK_HUST"] is False
    assert (
        cfg["SCHEDULER_PRIORITY_QUEUE"]
        == "scrapy.pqueues.DownloaderAwarePriorityQueue"
    )
    assert (
        cfg["PLAYWRIGHT_ABORT_REQUEST"]
        == "crawler_nlp.spider.should_abort_playwright_request"
    )

    for blocked in ("image", "media", "font", "IMAGE", "Font"):
        assert should_abort_playwright_request(SimpleNamespace(resource_type=blocked)) is True
    for allowed in ("document", "script", "xhr", "fetch", "stylesheet", None, ""):
        assert should_abort_playwright_request(SimpleNamespace(resource_type=allowed)) is False
    assert should_abort_playwright_request(SimpleNamespace()) is False


def test_spider_blocks_crawler_traps_in_start_build_and_child_links(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "crawler_nlp.spider.is_crawler_trap",
        lambda url: "calendar" in url or "sort=asc" in url or "page=999" in url,
    )
    spider = HustSpider(
        settings=CrawlerSettings(),
        seeds=[
            "https://hust.edu.vn/",
            "https://hust.edu.vn/calendar/2099",
        ],
        collect_in_memory=False,
    )

    async def _collect_start() -> list[Request]:
        return [req async for req in spider.start()]

    start_reqs = asyncio.run(_collect_start())
    assert [req.url for req in start_reqs] == ["https://hust.edu.vn/"]
    assert spider._build_request("https://hust.edu.vn/tin-tuc?sort=asc") is None

    long_body = "Đại học Bách khoa Hà Nội thông báo tuyển sinh và học bổng sinh viên. " * 6
    html = (
        "<html><head><title>Tin tức</title></head><body>"
        f"<p>{long_body}</p>"
        "<a href='/tin-tuc/bai-hop-le'>Hợp lệ</a>"
        "<a href='/tin-tuc?page=999'>Phân trang bẫy</a>"
        "<a href='/calendar/next'>Lịch bẫy</a>"
        "</body></html>"
    ).encode("utf-8")
    resp = HtmlResponse(
        url="https://hust.edu.vn/",
        status=200,
        body=html,
        encoding="utf-8",
        request=Request("https://hust.edu.vn/"),
    )
    outputs = list(spider.parse(resp))
    # collect_in_memory=False must not keep emitted items inside spider.collected_items
    assert spider.collected_items == []
    child_urls = [item.url for item in outputs if isinstance(item, Request)]
    assert child_urls == ["https://hust.edu.vn/tin-tuc/bai-hop-le"]


def test_run_spider_stream_writes_disk_spool_without_base64_and_streams_items(
    tmp_path: Path,
) -> None:
    pdf_bytes = b"%PDF-1.4\x00binary-spool-payload-" + (b"Z" * 64)
    long_body = "Đại học Bách khoa Hà Nội công bố tài liệu hướng dẫn sinh viên. " * 6
    index_html = (
        "<html><head><title>Cổng tài liệu</title></head><body>"
        f"<p>{long_body}</p>"
        '<a href="/files/huong_dan.pdf">Hướng dẫn PDF</a>'
        "</body></html>"
    ).encode("utf-8")

    class StreamMockHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            if self.path == "/robots.txt":
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.end_headers()
                self.wfile.write(b"User-agent: *\nAllow: /\n")
            elif self.path == "/":
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(index_html)
            elif self.path == "/files/huong_dan.pdf":
                self.send_response(200)
                self.send_header("Content-Type", "application/pdf")
                self.send_header("Content-Length", str(len(pdf_bytes)))
                self.end_headers()
                self.wfile.write(pdf_bytes)
            else:
                self.send_response(404)
                self.end_headers()

    server = ThreadingHTTPServer(("127.0.0.1", 0), StreamMockHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base_url = f"http://127.0.0.1:{server.server_address[1]}"
        settings = CrawlerSettings(
            max_pages=5,
            max_depth=2,
            download_delay=0.0,
            concurrent_requests=2,
            max_attachment_bytes=1024 * 1024,
        )
        out_dir = tmp_path / "stream_out"
        result = run_spider_stream(
            settings,
            output_dir=out_dir,
            seeds=[f"{base_url}/"],
            allow_hosts=("127.0.0.1",),
            enable_playwright=False,
        )
        assert isinstance(result, SpiderStreamResult)
        assert result.jsonl_path.is_file()
        assert result.spool_dir.is_dir()
        assert result.pages_crawled >= 2
        assert result.items_count >= 2

        raw_jsonl = result.jsonl_path.read_text(encoding="utf-8")
        assert '"attachment_spool"' in raw_jsonl
        assert "raw_bytes_b64" not in raw_jsonl
        encoded_pdf = base64.b64encode(pdf_bytes).decode("ascii")
        assert encoded_pdf not in raw_jsonl

        spooled_items = list(iter_spooled_items(result.jsonl_path))
        spooled_atts = [x for x in spooled_items if isinstance(x, SpooledAttachment)]
        assert len(spooled_atts) == 1
        assert not any(isinstance(x, AttachmentDownloadPayload) for x in spooled_items)
        att_meta = spooled_atts[0]
        assert att_meta.filename == "huong_dan.pdf"
        assert att_meta.anchor_text == "Hướng dẫn PDF"
        assert att_meta.spool_path.is_file()
        assert att_meta.spool_path.parent == result.spool_dir
        assert att_meta.spool_path.name == f"{att_meta.doc_id}.pdf"
        assert att_meta.read_bytes() == pdf_bytes

        loaded_items = list(iter_spooled_items(result.jsonl_path, load_attachment_bytes=True))
        loaded_atts = [x for x in loaded_items if isinstance(x, AttachmentDownloadPayload)]
        assert len(loaded_atts) == 1
        assert loaded_atts[0].raw_bytes == pdf_bytes
        assert loaded_atts[0].doc_id == att_meta.doc_id

        # Also verify iter_spooled_items handles legacy 'attachment' alongside 'page' & 'status_event'
        legacy_att = AttachmentDownloadPayload(
            doc_id="1" * 64,
            canonical_url="https://hust.edu.vn/legacy.pdf",
            subdomain="hust.edu.vn",
            doc_type="pdf",
            filename="legacy.pdf",
            anchor_text="Legacy",
            raw_bytes=b"%PDF-legacy",
        )
        status_evt = CrawlStatusEvent(
            doc_id="2" * 64,
            canonical_url="https://hust.edu.vn/missing",
            http_status=404,
            event_type="gone",
        )
        mixed_jsonl = tmp_path / "mixed.jsonl"
        mixed_jsonl.write_text(
            "\n".join(
                [
                    json.dumps(serialize_crawl_item(legacy_att)),
                    json.dumps(serialize_crawl_item(status_evt)),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        mixed_loaded = list(iter_spooled_items(mixed_jsonl, load_attachment_bytes=True))
        assert mixed_loaded == [legacy_att, status_evt]
    finally:
        server.shutdown()
        server.server_close()


def test_hust_ssl_fallback_only_for_hust_domains_and_dynamic_context_factory(
    tmp_path: Path,
) -> None:
    _, leaf_soict_pem, leaf_soict_key = _generate_ca_and_leaf(
        "soict.hust.edu.vn", "soict.hust.edu.vn"
    )
    ca_pem, _, _ = _generate_ca_and_leaf("hust.edu.vn", "hust.edu.vn")
    _, untrusted_hust_pem, untrusted_hust_key = _generate_ca_and_leaf(
        "hust.edu.vn", "hust.edu.vn"
    )

    ca_bundle = tmp_path / "ca.pem"
    ca_bundle.write_bytes(ca_pem)
    factory = HustClientContextFactory(
        allow_insecure_ssl_domains=(),
        custom_ca_bundle=str(ca_bundle),
    )

    # Strict verification must reject untrusted soict.hust.edu.vn initially
    with pytest.raises(SSL.Error):
        _run_memory_tls_handshake(factory, "soict.hust.edu.vn", leaf_soict_pem, leaf_soict_key)

    # Wire mock crawler.engine.downloader.contextFactory into HustSpider.from_crawler
    from scrapy.crawler import Crawler

    scrapy_settings = build_scrapy_settings(CrawlerSettings(), enable_playwright=True)
    crawler = Crawler(HustSpider, scrapy_settings)
    crawler.engine = SimpleNamespace(downloader=SimpleNamespace(contextFactory=factory))
    spider = HustSpider.from_crawler(crawler, settings=CrawlerSettings())
    assert spider._context_factory is factory
    assert spider.allow_insecure_ssl_fallback_hust is True

    # 1. Twisted ResponseFailed wrapping OpenSSL.SSL.Error on *.hust.edu.vn triggers fallback retry
    hust_req = Request(
        "https://soict.hust.edu.vn/vi/news",
        priority=5,
        meta={"anchor_text": "Tin SOICT"},
    )
    ssl_exc = SSL.Error([("SSL routines", "", "unable to get local issuer certificate")])
    wrapped_failure = Failure(ResponseFailed([Failure(ssl_exc)]))
    wrapped_failure.request = hust_req  # type: ignore[attr-defined]

    out_retry = list(spider.handle_error(wrapped_failure))
    assert len(out_retry) == 1
    retry_req = out_retry[0]
    assert isinstance(retry_req, Request)
    assert retry_req.dont_filter is True
    assert retry_req.meta["ssl_fallback_retried"] is True
    assert retry_req.priority == 5
    assert retry_req.meta["anchor_text"] == "Tin SOICT"
    assert "soict.hust.edu.vn" in spider._auto_insecure_domains
    assert factory.is_insecure_domain("soict.hust.edu.vn")
    assert not factory.is_insecure_domain("hust.edu.vn")

    # After dynamic fallback registration, soict.hust.edu.vn succeeds while hust.edu.vn remains strict
    assert _run_memory_tls_handshake(factory, "soict.hust.edu.vn", leaf_soict_pem, leaf_soict_key) == []
    with pytest.raises(SSL.Error):
        _run_memory_tls_handshake(factory, "hust.edu.vn", untrusted_hust_pem, untrusted_hust_key)

    # 2. Second failure on already-retried request emits transient_failure (no infinite loop)
    second_failure = Failure(RuntimeError("SSL: CERTIFICATE_VERIFY_FAILED"))
    second_failure.request = retry_req  # type: ignore[attr-defined]
    second_out = list(spider.handle_error(second_failure))
    assert len(second_out) == 1
    assert isinstance(second_out[0], CrawlStatusEvent)
    assert second_out[0].event_type == "transient_failure"

    # 3. Playwright request on HUST SPA host updates ignore_https_errors=True on retry
    pw_req = Request(
        "https://sv-ctt.hust.edu.vn/#/thong-bao",
        meta={
            "playwright": True,
            "playwright_context": "default",
            "playwright_context_kwargs": {"ignore_https_errors": False},
        },
    )
    pw_fail = Failure(RuntimeError("Page.goto: net::ERR_CERT_AUTHORITY_INVALID"))
    pw_fail.request = pw_req  # type: ignore[attr-defined]
    pw_out = list(spider.handle_error(pw_fail))
    assert len(pw_out) == 1
    pw_retry = pw_out[0]
    assert isinstance(pw_retry, Request)
    assert pw_retry.dont_filter is True
    assert pw_retry.meta["ssl_fallback_retried"] is True
    assert pw_retry.meta["playwright"] is True
    assert pw_retry.meta["playwright_context"] == "insecure"
    assert pw_retry.meta["playwright_context_kwargs"] == {"ignore_https_errors": True}

    # 4. External domains and 127.0.0.1 MUST NEVER receive insecure SSL fallback
    for forbidden_url in (
        "https://external-evil.com/login",
        "https://127.0.0.1:8443/local-test",
    ):
        ext_req = Request(forbidden_url)
        ext_fail = Failure(RuntimeError("self-signed certificate in certificate chain"))
        ext_fail.request = ext_req  # type: ignore[attr-defined]
        ext_out = list(spider.handle_error(ext_fail))
        assert len(ext_out) == 1
        assert isinstance(ext_out[0], CrawlStatusEvent)
        assert ext_out[0].event_type == "transient_failure"
        host = extract_subdomain(forbidden_url)
        assert not factory.is_insecure_domain(host)
        assert host not in spider._auto_insecure_domains

    # 5. Respect allow_insecure_ssl_fallback_hust=False even for HUST domains
    strict_settings = SimpleNamespace(
        seed_urls=DEFAULT_SEED_URLS,
        spa_domains=DEFAULT_SPA_DOMAINS,
        allow_insecure_ssl_domains=(),
        allow_insecure_ssl_fallback_hust=False,
        max_attachment_bytes=1024,
        max_pages_per_subdomain=0,
    )
    strict_factory = HustClientContextFactory()
    strict_spider = HustSpider(settings=strict_settings)  # type: ignore[arg-type]
    strict_spider._context_factory = strict_factory
    strict_req = Request("https://ctt.hust.edu.vn/")
    strict_fail = Failure(RuntimeError("CERTIFICATE_VERIFY_FAILED"))
    strict_fail.request = strict_req  # type: ignore[attr-defined]
    strict_out = list(strict_spider.handle_error(strict_fail))
    assert len(strict_out) == 1
    assert isinstance(strict_out[0], CrawlStatusEvent)
    assert strict_out[0].event_type == "transient_failure"
    assert not strict_factory.is_insecure_domain("ctt.hust.edu.vn")

    # 6. Late resolution via Scrapy 2.13 download handler _contextFactory on spider_opened
    handler_factory = HustClientContextFactory()
    late_crawler = Crawler(HustSpider, scrapy_settings)
    late_spider = HustSpider.from_crawler(late_crawler, settings=CrawlerSettings())
    assert late_spider._context_factory is None
    late_crawler.engine = SimpleNamespace(
        downloader=SimpleNamespace(
            handlers=SimpleNamespace(_handlers={"https": SimpleNamespace(_contextFactory=handler_factory)})
        )
    )
    late_spider._on_spider_opened(late_spider)
    assert late_spider._context_factory is handler_factory

    # 7. max_pages_per_subdomain caps newly scheduled child links once quota is reached
    capped_settings = SimpleNamespace(
        seed_urls=DEFAULT_SEED_URLS,
        spa_domains=DEFAULT_SPA_DOMAINS,
        allow_insecure_ssl_domains=(),
        allow_insecure_ssl_fallback_hust=True,
        max_attachment_bytes=1024,
        max_pages_per_subdomain=1,
    )
    capped_spider = HustSpider(settings=capped_settings)  # type: ignore[arg-type]
    assert capped_spider._build_request("https://soict.hust.edu.vn/p1") is not None
    capped_spider._subdomain_page_counts["soict.hust.edu.vn"] = 1
    assert capped_spider._build_request("https://soict.hust.edu.vn/p2") is None
    assert capped_spider._build_request("https://hust.edu.vn/p1") is not None


# ---------------------------------------------------------------------------
# Regression tests for extraction quality, junk blocking, dates, origin_url, RAM
# ---------------------------------------------------------------------------


def test_extract_html_strips_boilerplate_and_unescapes_entities() -> None:
    article_body = (
        "Đại học Bách khoa Hà Nội công bố thông tin tuyển sinh &amp; học bổng "
        "&quot;Tài năng trẻ&quot; năm 2026 dành cho tân sinh viên K71."
    )
    html = f"""
    <html>
      <head>
        <title>Thông báo tuyển sinh &amp; học bổng &#39;2026&#39;</title>
        <meta name="description" content="Tóm tắt về tuyển sinh &amp; học bổng." />
      </head>
      <body>
        <a class="skip-link" href="#main">Skip to content</a>
        <div class="topbar">Đăng nhập | Nhập từ khóa tìm kiếm</div>
        <header><nav class="navbar">Trang chủ Giới thiệu Đào tạo</nav></header>
        <div class="page-wrapper header-container">
          <div class="breadcrumb">Trang chủ » Tin tức</div>
          <aside class="sidebar">Menu phụ bên phải</aside>
          <form class="search-form"><input placeholder="Tìm kiếm" /></form>
          <main id="news-bodyhtml">
            <article>
              <p>Skip to content | Toggle navigation | Đăng nhập {article_body}</p>
            </article>
          </main>
        </div>
        <footer class="site-footer">Bản quyền thuộc ĐHBK Hà Nội</footer>
        <script>var secret = "noise";</script>
        <style>.hidden {{ display: none; }}</style>
      </body>
    </html>
    """
    extracted = extract_html_content(html, "https://hust.edu.vn/vi/news/tuyen-sinh-2026")
    assert extracted.title_raw == "Thông báo tuyển sinh & học bổng '2026'"
    assert extracted.sapo == "Tóm tắt về tuyển sinh & học bổng."
    assert "tuyển sinh & học bổng" in extracted.content_raw
    assert '"Tài năng trẻ"' in extracted.content_raw
    for noise in (
        "Skip to content",
        "Toggle navigation",
        "Đăng nhập",
        "Menu phụ bên phải",
        "Bản quyền thuộc ĐHBK Hà Nội",
        "Trang chủ » Tin tức",
        "var secret",
    ):
        assert noise not in extracted.content_raw


def test_spider_blocks_3xx_429_5xx_soft404_undefined_and_thin_pages() -> None:
    spider = HustSpider(settings=CrawlerSettings(spa_domains=("sv-ctt.hust.edu.vn",)))

    # 3xx (other than 304) and 403 emit skipped
    for status in (301, 302, 307, 403):
        url = f"https://hust.edu.vn/redir-{status}"
        resp = Response(url=url, status=status, request=Request(url))
        out = list(spider.parse(resp))
        assert len(out) == 1
        assert isinstance(out[0], CrawlStatusEvent)
        assert out[0].event_type == "skipped"
        assert out[0].skip_reason == f"non_2xx_http_{status}"

    # 429, 408, 5xx emit transient_failure
    for status in (408, 429, 500, 502, 503):
        url = f"https://hust.edu.vn/err-{status}"
        resp = Response(url=url, status=status, request=Request(url))
        out = list(spider.parse(resp))
        assert len(out) == 1
        assert isinstance(out[0], CrawlStatusEvent)
        assert out[0].event_type == "transient_failure"
        assert out[0].http_status == status

    # Soft-404 pages emit skipped
    soft404_html = (
        "<html><head><title>404 Not Found</title></head>"
        "<body><main><p>Error code: 404 - Page Not Found. Không tìm thấy trang bạn yêu cầu trên hệ thống.</p></main></body></html>"
    ).encode("utf-8")
    soft404_resp = HtmlResponse(
        url="https://hust.edu.vn/missing-article",
        status=200,
        body=soft404_html,
        encoding="utf-8",
        request=Request("https://hust.edu.vn/missing-article"),
    )
    soft404_out = list(spider.parse(soft404_resp))
    assert len(soft404_out) == 1
    assert isinstance(soft404_out[0], CrawlStatusEvent)
    assert soft404_out[0].event_type == "skipped"
    assert soft404_out[0].skip_reason == "soft_404"

    # URL ending in /undefined emits skipped even if content is long
    long_body = ("Đại học Bách khoa Hà Nội thông báo quan trọng về lịch học. " * 10).encode("utf-8")
    undef_resp = HtmlResponse(
        url="https://hust.edu.vn/uploads/undefined",
        status=200,
        body=b"<html><head><title>Ok</title></head><body><main><p>" + long_body + b"</p></main></body></html>",
        encoding="utf-8",
        request=Request("https://hust.edu.vn/uploads/undefined"),
    )
    undef_out = list(spider.parse(undef_resp))
    assert len(undef_out) == 1
    assert isinstance(undef_out[0], CrawlStatusEvent)
    assert undef_out[0].event_type == "skipped"
    assert undef_out[0].skip_reason in {"undefined_url", "crawler_trap"}

    # Thin HTML (< 60 chars) on non-SPA host emits skipped without Playwright retry
    thin_resp = HtmlResponse(
        url="https://hust.edu.vn/short-page",
        status=200,
        body="<html><head><title>Short</title></head><body><p>Ngắn gọn.</p></body></html>".encode("utf-8"),
        encoding="utf-8",
        request=Request("https://hust.edu.vn/short-page"),
    )
    thin_out = list(spider.parse(thin_resp))
    assert len(thin_out) == 1
    assert isinstance(thin_out[0], CrawlStatusEvent)
    assert thin_out[0].event_type == "skipped"
    assert thin_out[0].skip_reason == "thin_content"


def test_extract_published_at_nukeviet_wordpress_and_jsonld() -> None:
    # 1. JSON-LD datePublished (@graph)
    jsonld_html = """
    <html><head>
      <script type="application/ld+json">
        {"@context":"https://schema.org","@graph":[{"@type":"Article","datePublished":"2026-03-15T10:00:00+07:00"}]}
      </script>
    </head><body><p>Nội dung bài viết JSON-LD đầy đủ.</p></body></html>
    """
    assert extract_html_content(jsonld_html, "https://hust.edu.vn/a").published_at == dt.datetime(
        2026, 3, 15, 3, 0, 0, tzinfo=dt.timezone.utc
    )

    # 2. meta og:updated_time
    meta_html = """
    <html><head><meta property="og:updated_time" content="2026-04-20T08:30:00Z" /></head>
    <body><p>Nội dung meta.</p></body></html>
    """
    assert extract_html_content(meta_html, "https://hust.edu.vn/b").published_at == dt.datetime(
        2026, 4, 20, 8, 30, 0, tzinfo=dt.timezone.utc
    )

    # 3. NukeViet .time class with dd/mm/yyyy HH:MM (UTC+7 -> UTC)
    nv_html = """
    <html><body>
      <div class="time">Thứ ba, 15/08/2026 14:30</div>
      <div id="news-bodyhtml">Nội dung bài viết NukeViet.</div>
    </body></html>
    """
    assert extract_html_content(nv_html, "https://hust.edu.vn/c").published_at == dt.datetime(
        2026, 8, 15, 7, 30, 0, tzinfo=dt.timezone.utc
    )

    # 4. WordPress .entry-date with dd-mm-yyyy
    wp_html = """
    <html><body>
      <span class="entry-date">05-09-2026</span>
      <div class="entry-content">Nội dung bài viết WordPress.</div>
    </body></html>
    """
    assert extract_html_content(wp_html, "https://soict.hust.edu.vn/d").published_at == dt.datetime(
        2026, 9, 5, 0, 0, 0, tzinfo=dt.timezone.utc
    ) - dt.timedelta(hours=7)

    # 5. Out-of-range year ignored
    bad_year_html = """
    <html><body><span class="date">01/01/1995</span><p>Old</p></body></html>
    """
    assert extract_html_content(bad_year_html, "https://hust.edu.vn/e").published_at is None


def test_origin_url_propagated_across_redirect_and_serialization(tmp_path: Path) -> None:
    # 1. Backward compatibility: legacy JSON missing origin_url deserializes to None
    legacy_page_json = {
        "kind": "page",
        "doc_id": "abc",
        "canonical_url": "https://hust.edu.vn/new",
        "subdomain": "hust.edu.vn",
        "doc_type": "html",
        "title_raw": "T",
        "content_raw": "C",
        "content_hash": "h",
        "http_status": 200,
    }
    assert deserialize_crawl_item(legacy_page_json).origin_url is None

    # 2. Roundtrip preserves origin_url on all 3 models
    page = CrawledPagePayload(
        doc_id="d1",
        canonical_url="https://hust.edu.vn/new",
        subdomain="hust.edu.vn",
        doc_type="html",
        title_raw="T",
        content_raw="C",
        content_hash="h",
        origin_url="https://hust.edu.vn/old",
    )
    assert deserialize_crawl_item(serialize_crawl_item(page)).origin_url == "https://hust.edu.vn/old"

    att = AttachmentDownloadPayload(
        doc_id="d2",
        canonical_url="https://hust.edu.vn/files/new.pdf",
        subdomain="hust.edu.vn",
        doc_type="pdf",
        filename="new.pdf",
        anchor_text="PDF",
        raw_bytes=b"%PDF-1.4",
        origin_url="https://hust.edu.vn/files/old.pdf",
    )
    assert deserialize_crawl_item(serialize_crawl_item(att)).origin_url == "https://hust.edu.vn/files/old.pdf"

    ev = CrawlStatusEvent(
        doc_id="d3",
        canonical_url="https://hust.edu.vn/gone-new",
        http_status=404,
        event_type="gone",
        origin_url="https://hust.edu.vn/gone-old",
    )
    assert deserialize_crawl_item(serialize_crawl_item(ev)).origin_url == "https://hust.edu.vn/gone-old"

    # 3. Spider propagates origin_url from redirect_urls[0]
    spider = HustSpider(settings=CrawlerSettings())
    long_text = "Đại học Bách khoa Hà Nội thông báo tuyển sinh đại học chính quy năm 2026. " * 4
    req = Request(
        "https://hust.edu.vn/vi/new-url",
        meta={"redirect_urls": ["https://hust.edu.vn/vi/old-url"]},
    )
    resp = HtmlResponse(
        url="https://hust.edu.vn/vi/new-url",
        status=200,
        body=f"<html><head><title>Tin mới</title></head><body><main><p>{long_text}</p></main></body></html>".encode("utf-8"),
        encoding="utf-8",
        request=req,
    )
    out = list(spider.parse(resp))
    assert isinstance(out[0], CrawledPagePayload)
    assert out[0].origin_url == "https://hust.edu.vn/vi/old-url"

    # 4. SpooledAttachment preserves origin_url
    spool_file = tmp_path / "att.pdf"
    spool_file.write_bytes(b"%PDF-1.4 ok")
    spooled = SpooledAttachment(
        doc_id="d4",
        canonical_url="https://hust.edu.vn/new.pdf",
        subdomain="hust.edu.vn",
        doc_type="pdf",
        filename="new.pdf",
        anchor_text="PDF",
        spool_path=spool_file,
        origin_url="https://hust.edu.vn/old.pdf",
    )
    assert spooled.to_payload().origin_url == "https://hust.edu.vn/old.pdf"


def test_build_scrapy_settings_playwright_ram_caps() -> None:
    cfg = build_scrapy_settings(CrawlerSettings(), enable_playwright=True)
    assert cfg["PLAYWRIGHT_MAX_CONTEXTS"] == 1
    assert cfg["PLAYWRIGHT_MAX_PAGES_PER_CONTEXT"] == 2
    launch_args = cfg["PLAYWRIGHT_LAUNCH_OPTIONS"]["args"]
    assert "--disable-dev-shm-usage" in launch_args
    assert "--no-sandbox" in launch_args


def test_url_utils_blocks_junk_urls() -> None:
    for junk in (
        "https://hust.edu.vn/vi/undefined",
        "https://hust.edu.vn/vi/undefined/",
        "https://hust.edu.vn/RELEASE-NOTES.txt",
        "https://soict.hust.edu.vn/docs/release-notes.txt",
        "https://hust.edu.vn/login",
        "https://ctt.hust.edu.vn/Account/Login.aspx",
        "https://ctt.hust.edu.vn/account/login.aspx",
    ):
        assert is_crawler_trap(junk) is True, f"Expected junk URL to be blocked: {junk}"


def test_max_depth_zero_does_not_yield_child_links_and_keeps_outlinks() -> None:
    spider = HustSpider(settings=CrawlerSettings(max_depth=0))
    body_text = "Đại học Bách khoa Hà Nội thông báo chương trình đào tạo và học bổng năm 2026. " * 5
    html = (
        f"<html><head><title>Thông báo</title></head><body><main>"
        f"<p>{body_text}</p><a href='/child-article'>Bài con</a>"
        f"</main></body></html>"
    ).encode("utf-8")
    resp = HtmlResponse(
        url="https://hust.edu.vn/parent",
        status=200,
        body=html,
        encoding="utf-8",
        request=Request("https://hust.edu.vn/parent"),
    )
    out = list(spider.parse(resp))
    assert len(out) == 1
    assert isinstance(out[0], CrawledPagePayload)
    assert any("child-article" in link.target_url for link in out[0].outlinks)


def test_spider_skipped_events_and_serialization_roundtrip() -> None:
    ev = CrawlStatusEvent(
        doc_id="s1",
        canonical_url="https://hust.edu.vn/blocked",
        event_type="skipped",
        origin_url="https://hust.edu.vn/orig",
        skip_reason="robots_txt",
    )
    restored = deserialize_crawl_item(serialize_crawl_item(ev))
    assert isinstance(restored, CrawlStatusEvent)
    assert restored.event_type == "skipped"
    assert restored.skip_reason == "robots_txt"
    assert restored.origin_url == "https://hust.edu.vn/orig"

    # Redirected to login trap emits skipped(crawler_trap)
    spider = HustSpider(settings=CrawlerSettings(max_depth=0))
    trap_resp = HtmlResponse(
        url="https://cms.tsdtlt.hust.edu.vn/login",
        status=200,
        body=b"<html><body>Login</body></html>",
        encoding="utf-8",
        request=Request(
            "https://cms.tsdtlt.hust.edu.vn/login",
            meta={"redirect_urls": ["https://cms.tsdtlt.hust.edu.vn/"]},
        ),
    )
    trap_out = list(spider.parse(trap_resp))
    assert len(trap_out) == 1
    assert isinstance(trap_out[0], CrawlStatusEvent)
    assert trap_out[0].event_type == "skipped"
    assert trap_out[0].skip_reason == "crawler_trap"
    assert trap_out[0].origin_url == "https://cms.tsdtlt.hust.edu.vn/"

    # Off-scope redirect emits skipped(off_scope_redirect)
    off_resp = Response(
        url="https://evil.example.com/",
        status=200,
        request=Request(
            "https://evil.example.com/",
            meta={"redirect_urls": ["https://hust.edu.vn/go-out"]},
        ),
    )
    off_out = list(spider.parse(off_resp))
    assert len(off_out) == 1
    assert isinstance(off_out[0], CrawlStatusEvent)
    assert off_out[0].event_type == "skipped"
    assert off_out[0].skip_reason == "off_scope_redirect"
    assert off_out[0].origin_url == "https://hust.edu.vn/go-out"

    # Unsupported content type emits skipped(unsupported_doc_type)
    unsup_resp = Response(
        url="https://hust.edu.vn/archive.zip",
        status=200,
        headers={b"Content-Type": b"application/zip"},
        request=Request("https://hust.edu.vn/archive.zip"),
    )
    unsup_out = list(spider.parse(unsup_resp))
    assert len(unsup_out) == 1
    assert isinstance(unsup_out[0], CrawlStatusEvent)
    assert unsup_out[0].event_type == "skipped"
    assert unsup_out[0].skip_reason == "unsupported_doc_type"


def test_is_technical_subdomain_strict_label_matching() -> None:
    from crawler_nlp.url_utils import is_technical_subdomain

    for tech in (
        "api.giving.hust.edu.vn",
        "api-uat.giving.hust.edu.vn",
        "bkoffice-api.hust.edu.vn",
        "mail.hust.edu.vn",
        "webmail.hust.edu.vn",
        "sso.giving.hust.edu.vn",
        "login.icech.hust.edu.vn",
        "hust-dev.hust.edu.vn",
        "test.hust.edu.vn",
        "ns1.hust.edu.vn",
        "crl-root-ca.hust.edu.vn",
        "credentials-manager.bksign.hust.edu.vn",
    ):
        assert is_technical_subdomain(tech) is True, f"Should block technical host: {tech}"
        assert is_crawler_trap(f"https://{tech}/") is True

    for valid in (
        "hust.edu.vn",
        "soict.hust.edu.vn",
        "cms.tsdtlt.hust.edu.vn",
        "contest.hust.edu.vn",
        "demographics.hust.edu.vn",
        "development-studies.hust.edu.vn",
        "sme.hust.edu.vn",
        "fami.hust.edu.vn",
    ):
        assert is_technical_subdomain(valid) is False, f"Must not block valid host: {valid}"


def test_scrapy_settings_and_request_allow_redirect_middleware_for_301_308() -> None:
    cfg = build_scrapy_settings(CrawlerSettings(), enable_playwright=False)
    assert "HTTPERROR_ALLOW_ALL" not in cfg
    assert cfg["REDIRECT_ENABLED"] is True
    allowed = set(cfg["HTTPERROR_ALLOWED_CODES"])
    assert {304, 403, 404, 429, 500, 503}.issubset(allowed)
    assert allowed.isdisjoint({301, 302, 303, 307, 308})

    spider = HustSpider(settings=CrawlerSettings(max_depth=0))
    req = spider._build_request("https://hust.edu.vn/gioi-thieu")
    assert req is not None
    assert "handle_httpstatus_all" not in req.meta
    req_allowed = set(req.meta["handle_httpstatus_list"])
    assert 304 in req_allowed and 404 in req_allowed and 429 in req_allowed
    assert req_allowed.isdisjoint({301, 302, 303, 307, 308})


def test_spider_follows_301_and_308_trailing_slash_redirects_and_blocks_offscope() -> None:
    long_body = (
        "Đại học Bách khoa Hà Nội công bố thông tin giới thiệu và tuyển sinh chính quy năm 2026. "
        * 4
    )

    class _RedirectHandler(BaseHTTPRequestHandler):
        def log_message(self, _format: str, *_args: object) -> None:
            return

        def do_GET(self) -> None:
            if self.path == "/robots.txt":
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"User-agent: *\nAllow: /\n")
            elif self.path == "/gioi-thieu":
                self.send_response(301)
                self.send_header("Location", "/gioi-thieu/")
                self.end_headers()
            elif self.path == "/album":
                self.send_response(308)
                self.send_header("Location", "/album/")
                self.end_headers()
            elif self.path in {"/gioi-thieu/", "/album/"}:
                html = (
                    f"<html><head><title>Trang {self.path}</title></head>"
                    f"<body><main><p>{long_body}</p></main></body></html>"
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(html)
            elif self.path == "/go-external":
                self.send_response(302)
                self.send_header("Location", "https://evil.example.org/phish")
                self.end_headers()
            else:
                self.send_response(404)
                self.end_headers()

    server = ThreadingHTTPServer(("127.0.0.1", 0), _RedirectHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base_url = f"http://127.0.0.1:{server.server_address[1]}"
        settings = CrawlerSettings(
            max_pages=10,
            max_depth=0,
            download_delay=0.0,
            concurrent_requests=2,
        )
        items, _ = run_spider_collect(
            settings,
            seeds=[
                f"{base_url}/gioi-thieu",
                f"{base_url}/album",
                f"{base_url}/go-external",
            ],
            allow_hosts=("127.0.0.1",),
            enable_playwright=False,
        )
        pages = {p.origin_url: p for p in items if isinstance(p, CrawledPagePayload)}
        assert f"{base_url}/gioi-thieu" in pages
        assert pages[f"{base_url}/gioi-thieu"].http_status == 200
        assert f"{base_url}/album" in pages
        assert pages[f"{base_url}/album"].http_status == 200
        # Off-scope redirect must be blocked (never emitted as CrawledPagePayload)
        assert not any("evil.example.org" in p.canonical_url for p in pages.values())
        off_events = [
            ev
            for ev in items
            if isinstance(ev, CrawlStatusEvent)
            and ev.event_type == "skipped"
            and ev.skip_reason == "off_scope_redirect"
        ]
        assert len(off_events) == 1
    finally:
        server.shutdown()
        server.server_close()


def test_soft_404_extended_patterns_and_tomcat_docs() -> None:
    spider = HustSpider(settings=CrawlerSettings(max_depth=2))

    cases = [
        (
            "https://bulletin.hust.edu.vn/",
            "Account Suspended",
            "This Account has been suspended. Please contact your hosting provider.",
        ),
        (
            "https://tsngoaingu.hust.edu.vn/",
            "404",
            "Tên miền của bạn đã được trỏ thành công! Vui lòng xuất bản Landing Page với tên miền trên.",
        ),
        (
            "https://bkcs.hust.edu.vn/missing",
            "bkcs",
            "It seems we can’t find what you’re looking for. Perhaps searching can help.",
        ),
        (
            "https://bkcs.hust.edu.vn/missing-straight",
            "bkcs",
            "It seems we can't find what you're looking for. Perhaps searching can help.",
        ),
        (
            "https://misc.hust.edu.vn/manual",
            "Apache Tomcat 10 (10.1.55) - Documentation Index",
            "This is the top-level entry point of the documentation bundle for the Apache Tomcat Servlet/JSP container. "
            + ("Details about Tomcat configuration. " * 25),
        ),
    ]
    for url, title, body in cases:
        html = (
            f"<html><head><title>{title}</title></head>"
            f"<body><main><p>{body}</p><a href='/child-page'>Child</a></main></body></html>"
        ).encode("utf-8")
        resp = HtmlResponse(url=url, status=200, body=html, encoding="utf-8", request=Request(url))
        out = list(spider.parse(resp))
        assert len(out) == 1, f"Soft-404 should not yield child links: {url}"
        assert isinstance(out[0], CrawlStatusEvent)
        assert out[0].event_type == "skipped"
        assert out[0].skip_reason == "soft_404"


def test_thin_content_150_threshold_keeps_hub_outlinks_only() -> None:
    spider = HustSpider(settings=CrawlerSettings(max_depth=2))
    short_100 = "Thông tin tóm tắt ngắn gọn về hội thảo khoa học tại Đại học Bách khoa Hà Nội năm 2026."
    assert 60 <= len(short_100) < 150

    non_hub_html = (
        f"<html><head><title>Short Article</title></head>"
        f"<body><main><p>{short_100}</p><a href='/other-page'>Other</a></main></body></html>"
    ).encode("utf-8")
    non_hub_resp = HtmlResponse(
        url="https://fami.hust.edu.vn/news/short-article",
        status=200,
        body=non_hub_html,
        encoding="utf-8",
        request=Request("https://fami.hust.edu.vn/news/short-article"),
    )
    non_hub_out = list(spider.parse(non_hub_resp))
    assert len(non_hub_out) == 1
    assert isinstance(non_hub_out[0], CrawlStatusEvent)
    assert non_hub_out[0].skip_reason == "thin_content"

    hub_html = (
        f"<html><head><title>Home | SRL-FED</title></head>"
        f"<body><main><p>{short_100}</p><a href='/vi/news/bai-viet-dai.html'>Bài viết</a></main></body></html>"
    ).encode("utf-8")
    hub_resp = HtmlResponse(
        url="https://srl-fed.hust.edu.vn/",
        status=200,
        body=hub_html,
        encoding="utf-8",
        request=Request("https://srl-fed.hust.edu.vn/"),
    )
    hub_out = list(spider.parse(hub_resp))
    assert isinstance(hub_out[0], CrawlStatusEvent)
    assert hub_out[0].skip_reason == "thin_content"
    child_reqs = [item for item in hub_out[1:] if isinstance(item, Request)]
    assert [req.url for req in child_reqs] == ["https://srl-fed.hust.edu.vn/vi/news/bai-viet-dai.html"]


def test_extract_html_strips_skip_to_main_and_trailing_rating_blocks() -> None:
    html = """
    <html>
      <head>
        <title>Weighted composition operators</title>
        <meta name="description" content="Skip to main content Tóm tắt nghiên cứu toán học. Đánh giá bài viết Xem thêm 18/03/2024. Bài cũ" />
      </head>
      <body>
        <main>
          <p>Skip to main content Weighted composition operators on harmonic Fock spaces are studied in detail for Banach spaces. Đánh giá bài viết Xem thêm 18/03/2024. Regularized dynamics for monotone inverse variational inequalities</p>
        </main>
      </body>
    </html>
    """
    extracted = extract_html_content(html, "https://fami.hust.edu.vn/publication/wco")
    assert "Skip to main content" not in extracted.content_raw
    assert "Đánh giá bài viết" not in extracted.content_raw
    assert "Regularized dynamics" not in extracted.content_raw
    assert "Weighted composition operators on harmonic Fock spaces" in extracted.content_raw
    assert "Skip to main content" not in extracted.sapo
    assert "Đánh giá bài viết" not in extracted.sapo
    assert extracted.sapo == "Tóm tắt nghiên cứu toán học."
