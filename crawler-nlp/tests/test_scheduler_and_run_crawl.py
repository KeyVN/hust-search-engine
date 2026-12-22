from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Iterator

import httpx
import pytest
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.interval import IntervalTrigger
from fastapi.testclient import TestClient

import crawler_nlp.main as main_module
import crawler_nlp.run_crawl as run_crawl
import crawler_nlp.scheduler as scheduler_module
from crawler_nlp.config import CrawlerSettings
from crawler_nlp.crawl_models import (
    AttachmentDownloadPayload,
    CrawledPagePayload,
    CrawlStatusEvent,
)
from crawler_nlp.crawl_sync import upsert_crawled_document
from crawler_nlp.db import ensure_schema
from crawler_nlp.frontier import SubdomainCoverageStats
from crawler_nlp.parallel_crawler import ParallelCrawlSummary
from crawler_nlp.scheduler import (
    CRAWL_JOB_ID,
    CrawlCycleSummary,
    DiscoveryAndSeedingSummary,
    create_crawl_scheduler,
    run_crawl_cycle,
    run_discovery_and_seeding,
)
from crawler_nlp.sitemap_harvester import HarvestedUrl, SitemapHarvestSummary
from crawler_nlp.subdomain_discovery import DiscoveredSubdomain
from crawler_nlp.tika_client import TikaClient
from crawler_nlp.url_utils import canonicalize_url, compute_doc_id, extract_subdomain

_TIMESTAMP_COLUMNS = frozenset(
    {"published_at", "crawled_at", "updated_at", "started_at", "finished_at", "created_at"}
)
_SQL_PARAM_OR_ANY_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)\s*=\s*ANY\(%s\)|%s")
_NAMED_PARAM_PATTERN = re.compile(r"%\(([A-Za-z_][A-Za-z0-9_]*)\)s")
_ALTER_ADD_COL_RE = re.compile(
    r"^\s*ALTER\s+TABLE\s+([A-Za-z_][A-Za-z0-9_]*)\s+ADD\s+COLUMN\s+IF\s+NOT\s+EXISTS\s+([A-Za-z_][A-Za-z0-9_]*)\s+(.+?)\s*;?\s*$",
    re.IGNORECASE,
)


class FakePostgresCursor:
    """SQLite-backed cursor translating psycopg3 placeholders and NOW() for tests."""

    def __init__(self, conn: FakePostgresConnection) -> None:
        self._conn = conn
        self._cursor = conn._sqlite.cursor()

    def __enter__(self) -> FakePostgresCursor:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self._cursor.close()

    def _convert_param(self, value: Any) -> Any:
        if isinstance(value, datetime):
            return value.isoformat()
        return value

    def _translate_sql(self, sql: str, params: Any = None) -> tuple[str, Any]:
        alter_match = _ALTER_ADD_COL_RE.match(sql)
        if alter_match:
            table_name, col_name, col_def = alter_match.groups()
            existing_cols = {
                row[1]
                for row in self._conn._sqlite.execute(f"PRAGMA table_info({table_name})").fetchall()
            }
            if col_name in existing_cols:
                return "SELECT 1", ()
            return f"ALTER TABLE {table_name} ADD COLUMN {col_name} {col_def}", ()

        translated = sql.replace("DEFAULT NOW()", "DEFAULT CURRENT_TIMESTAMP")
        translated = translated.replace("BIGSERIAL PRIMARY KEY", "INTEGER PRIMARY KEY AUTOINCREMENT")
        translated = translated.replace("NOW()", f"'{self._conn._next_now_iso()}'")
        if params is None:
            return translated, ()

        if isinstance(params, dict):
            translated = _NAMED_PARAM_PATTERN.sub(r":\1", translated)
            return translated, {k: self._convert_param(v) for k, v in params.items()}

        param_list = list(params)
        final_params: list[Any] = []
        parts: list[str] = []
        idx = 0
        param_idx = 0
        for match in _SQL_PARAM_OR_ANY_RE.finditer(translated):
            parts.append(translated[idx : match.start()])
            if match.group(1) is not None:
                col_name = match.group(1)
                seq = list(param_list[param_idx])
                param_idx += 1
                if seq:
                    placeholders = ", ".join("?" for _ in seq)
                    parts.append(f"{col_name} IN ({placeholders})")
                    final_params.extend(self._convert_param(item) for item in seq)
                else:
                    parts.append("1 = 0")
            else:
                parts.append("?")
                final_params.append(self._convert_param(param_list[param_idx]))
                param_idx += 1
            idx = match.end()
        parts.append(translated[idx:])
        return "".join(parts), tuple(final_params)

    def _decode_row(self, row: tuple[Any, ...] | None) -> tuple[Any, ...] | None:
        if row is None:
            return None
        col_names = [desc[0] for desc in (self._cursor.description or ())]
        decoded: list[Any] = []
        for col_name, value in zip(col_names, row):
            if col_name in _TIMESTAMP_COLUMNS and isinstance(value, str):
                decoded.append(datetime.fromisoformat(value))
            elif col_name == "is_scanned" and value is not None:
                decoded.append(bool(value))
            else:
                decoded.append(value)
        return tuple(decoded)

    def execute(self, sql: str, params: Any = None) -> FakePostgresCursor:
        translated_sql, converted_params = self._translate_sql(sql, params)
        self._cursor.execute(translated_sql, converted_params)
        return self

    def executemany(self, sql: str, seq_of_params: list[Any]) -> FakePostgresCursor:
        for params in seq_of_params:
            self.execute(sql, params)
        return self

    def fetchone(self) -> tuple[Any, ...] | None:
        return self._decode_row(self._cursor.fetchone())

    def fetchall(self) -> list[tuple[Any, ...]]:
        return [self._decode_row(row) for row in self._cursor.fetchall()]  # type: ignore[misc]


class FakePostgresConnection:
    """In-memory SQLite DB matching infra/postgres/init/01-schema.sql."""

    def __init__(self) -> None:
        self._sqlite = sqlite3.connect(":memory:", check_same_thread=False)
        self._clock = datetime(2026, 12, 9, 0, 0, 0, tzinfo=timezone.utc)
        self.commit_count = 0
        self._sqlite.executescript(
            """
            CREATE TABLE crawled_documents (
                doc_id TEXT PRIMARY KEY,
                canonical_url TEXT UNIQUE NOT NULL,
                subdomain TEXT NOT NULL,
                doc_type TEXT NOT NULL CHECK (doc_type IN ('html', 'pdf', 'docx', 'doc', 'xlsx', 'pptx', 'txt')),
                title_raw TEXT,
                content_raw TEXT,
                content_segmented TEXT,
                etag TEXT,
                last_modified TEXT,
                content_hash TEXT,
                http_status INTEGER,
                is_scanned INTEGER NOT NULL DEFAULT 0,
                consecutive_failures INTEGER NOT NULL DEFAULT 0 CHECK (consecutive_failures >= 0),
                sync_status TEXT NOT NULL CHECK (sync_status IN ('PENDING_UPSERT', 'SYNCED', 'PENDING_DELETE', 'DELETED', 'FAILED')),
                published_at TEXT,
                crawled_at TEXT,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE crawl_runs (
                run_id TEXT PRIMARY KEY,
                started_at TEXT NOT NULL,
                finished_at TEXT,
                status TEXT NOT NULL CHECK (status IN ('RUNNING', 'COMPLETED', 'FAILED')),
                pages_crawled INTEGER NOT NULL DEFAULT 0 CHECK (pages_crawled >= 0),
                docs_upserted INTEGER NOT NULL DEFAULT 0 CHECK (docs_upserted >= 0),
                docs_deleted INTEGER NOT NULL DEFAULT 0 CHECK (docs_deleted >= 0),
                errors_count INTEGER NOT NULL DEFAULT 0 CHECK (errors_count >= 0)
            );
            """
        )
        self._sqlite.commit()

    def _next_now_iso(self) -> str:
        self._clock += timedelta(microseconds=1)
        return self._clock.isoformat()

    def cursor(self) -> FakePostgresCursor:
        return FakePostgresCursor(self)

    def commit(self) -> None:
        self.commit_count += 1
        self._sqlite.commit()

    def rollback(self) -> None:
        self._sqlite.rollback()

    def close(self) -> None:
        return None


def _fetch_doc(conn: FakePostgresConnection, doc_id: str) -> dict[str, Any] | None:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT doc_id, canonical_url, subdomain, doc_type,
                   title_raw, content_raw, content_segmented,
                   etag, last_modified, content_hash, http_status,
                   is_scanned, consecutive_failures, sync_status,
                   published_at, crawled_at, updated_at
            FROM crawled_documents
            WHERE doc_id = %s
            """,
            (doc_id,),
        )
        row = cur.fetchone()
    if row is None:
        return None
    keys = (
        "doc_id",
        "canonical_url",
        "subdomain",
        "doc_type",
        "title_raw",
        "content_raw",
        "content_segmented",
        "etag",
        "last_modified",
        "content_hash",
        "http_status",
        "is_scanned",
        "consecutive_failures",
        "sync_status",
        "published_at",
        "crawled_at",
        "updated_at",
    )
    return dict(zip(keys, row))


def _fetch_crawl_run(conn: FakePostgresConnection, run_id: str) -> dict[str, Any] | None:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT run_id, started_at, finished_at, status,
                   pages_crawled, docs_upserted, docs_deleted, errors_count
            FROM crawl_runs
            WHERE run_id = %s
            """,
            (run_id,),
        )
        row = cur.fetchone()
    if row is None:
        return None
    keys = (
        "run_id",
        "started_at",
        "finished_at",
        "status",
        "pages_crawled",
        "docs_upserted",
        "docs_deleted",
        "errors_count",
    )
    return dict(zip(keys, row))


def _seed_synced_doc(
    conn: FakePostgresConnection,
    url: str,
    *,
    title: str,
    content: str,
    etag: str | None = None,
    last_modified: str | None = None,
    consecutive_failures: int = 0,
) -> tuple[str, str]:
    canon = canonicalize_url(url)
    doc_id = compute_doc_id(canon)
    content_hash = hashlib.sha256(f"{title}\n{content}".encode("utf-8")).hexdigest()
    upsert_crawled_document(
        doc_id=doc_id,
        canonical_url=canon,
        subdomain=extract_subdomain(canon),
        doc_type="html",
        title_raw=title,
        content_raw=content,
        content_hash=content_hash,
        etag=etag,
        last_modified=last_modified,
        conn=conn,
    )
    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE crawled_documents
            SET sync_status = 'SYNCED', consecutive_failures = %s
            WHERE doc_id = %s
            """,
            (consecutive_failures, doc_id),
        )
    return doc_id, content_hash


def test_run_crawl_cycle_end_to_end_html_attachments_tika_events_and_batch_sync(
    caplog: pytest.LogCaptureFixture,
) -> None:
    fake_db = FakePostgresConnection()
    now = datetime(2026, 12, 9, 1, 0, tzinfo=timezone.utc)

    # Seed pre-existing SYNCED docs (simulating the 1,543 already-ingested articles)
    untouched_id, _ = _seed_synced_doc(
        fake_db,
        "https://hust.edu.vn/vi/news/existing-1543.html",
        title="Bài viết cũ đã nạp",
        content="Nội dung bài viết đã có sẵn trong chỉ mục từ trước.",
    )
    not_mod_id, _ = _seed_synced_doc(
        fake_db,
        "https://hust.edu.vn/vi/news/unchanged-304.html",
        title="Thông báo ổn định",
        content="Thông báo không đổi trả về HTTP 304.",
        etag='"etag-304"',
        last_modified="Mon, 07 Dec 2026 00:00:00 GMT",
        consecutive_failures=1,
    )
    same_hash_id, same_hash = _seed_synced_doc(
        fake_db,
        "https://hust.edu.vn/vi/news/same-hash.html",
        title="Quy chế không đổi",
        content="Quy chế đào tạo đại học chính quy Đại học Bách khoa Hà Nội.",
    )
    gone_id, _ = _seed_synced_doc(
        fake_db,
        "https://hust.edu.vn/vi/news/removed.html",
        title="Tin đã xóa",
        content="Tin này đã bị gỡ khỏi cổng thông tin.",
    )
    flaky_delete_id, _ = _seed_synced_doc(
        fake_db,
        "https://hust.edu.vn/vi/news/flaky-3x.html",
        title="Trang lỗi 3 lần",
        content="Trang gặp lỗi máy chủ liên tiếp.",
        consecutive_failures=2,
    )
    flaky_keep_id, _ = _seed_synced_doc(
        fake_db,
        "https://hust.edu.vn/vi/news/flaky-1x.html",
        title="Trang lỗi 1 lần",
        content="Trang tạm thời lỗi 503 lần đầu.",
        consecutive_failures=0,
    )

    new_html_url = canonicalize_url("https://hust.edu.vn/vi/news/hoc-bong-2026.html")
    new_html_id = compute_doc_id(new_html_url)
    pdf_ok_url = canonicalize_url("https://soict.hust.edu.vn/files/quyet_dinh_hoc_bong.pdf")
    pdf_ok_id = compute_doc_id(pdf_ok_url)
    pdf_scan_url = canonicalize_url("https://ts.hust.edu.vn/files/bieu_mau_scan_2026.pdf")
    pdf_scan_id = compute_doc_id(pdf_scan_url)
    docx_url = canonicalize_url("https://hust.edu.vn/files/ke_hoach_dao_tao.docx")
    docx_id = compute_doc_id(docx_url)
    pdf_broken_url = canonicalize_url("https://hust.edu.vn/files/hong_tika.pdf")
    pdf_broken_id = compute_doc_id(pdf_broken_url)
    pdf_timeout_url = canonicalize_url("https://hust.edu.vn/files/timeout_tika.pdf")
    pdf_timeout_id = compute_doc_id(pdf_timeout_url)
    unknown_503_url = canonicalize_url("https://hust.edu.vn/vi/news/never-seen-503.html")
    unknown_503_id = compute_doc_id(unknown_503_url)

    captured_runner_call: dict[str, Any] = {}

    def fake_spider_runner(
        settings: CrawlerSettings,
        *,
        seeds: Any = None,
        known_urls: Any = None,
        enable_playwright: bool = True,
    ) -> tuple[list[Any], int]:
        captured_runner_call["settings"] = settings
        captured_runner_call["seeds"] = seeds
        captured_runner_call["known_urls"] = known_urls
        captured_runner_call["enable_playwright"] = enable_playwright

        items = [
            CrawledPagePayload(
                doc_id=new_html_id,
                canonical_url=new_html_url,
                subdomain="hust.edu.vn",
                doc_type="html",
                title_raw="Học bổng HUST 2026",
                content_raw="Đại học Bách khoa Hà Nội cấp học bổng cho sinh viên xuất sắc.",
                content_hash=hashlib.sha256(
                    "Học bổng HUST 2026\nĐại học Bách khoa Hà Nội cấp học bổng cho sinh viên xuất sắc.".encode(
                        "utf-8"
                    )
                ).hexdigest(),
                etag='"html-v1"',
                http_status=200,
                published_at=now,
                crawled_at=now,
            ),
            CrawledPagePayload(
                doc_id=same_hash_id,
                canonical_url=canonicalize_url("https://hust.edu.vn/vi/news/same-hash.html"),
                subdomain="hust.edu.vn",
                doc_type="html",
                title_raw="Quy chế không đổi",
                content_raw="Quy chế đào tạo đại học chính quy Đại học Bách khoa Hà Nội.",
                content_hash=same_hash,
                etag='"same-hash-etag"',
                http_status=200,
                crawled_at=now,
            ),
            AttachmentDownloadPayload(
                doc_id=pdf_ok_id,
                canonical_url=pdf_ok_url,
                subdomain="soict.hust.edu.vn",
                doc_type="pdf",
                filename="quyet_dinh_hoc_bong.pdf",
                anchor_text="Quyết định học bổng",
                raw_bytes=b"%PDF-1.4 normal",
                http_status=200,
                crawled_at=now,
            ),
            AttachmentDownloadPayload(
                doc_id=pdf_scan_id,
                canonical_url=pdf_scan_url,
                subdomain="ts.hust.edu.vn",
                doc_type="pdf",
                filename="bieu_mau_scan_2026.pdf",
                anchor_text="Biểu mẫu scan tuyển sinh",
                raw_bytes=b"%PDF-1.4 scanned",
                http_status=200,
                crawled_at=now,
            ),
            AttachmentDownloadPayload(
                doc_id=docx_id,
                canonical_url=docx_url,
                subdomain="hust.edu.vn",
                doc_type="docx",
                filename="ke_hoach_dao_tao.docx",
                anchor_text="Kế hoạch đào tạo năm học",
                raw_bytes=b"PK\x03\x04docx-bytes",
                http_status=200,
                crawled_at=now,
            ),
            AttachmentDownloadPayload(
                doc_id=pdf_broken_id,
                canonical_url=pdf_broken_url,
                subdomain="hust.edu.vn",
                doc_type="pdf",
                filename="hong_tika.pdf",
                anchor_text="Tệp lỗi Tika",
                raw_bytes=b"corrupt-pdf",
                http_status=200,
                crawled_at=now,
            ),
            AttachmentDownloadPayload(
                doc_id=pdf_timeout_id,
                canonical_url=pdf_timeout_url,
                subdomain="hust.edu.vn",
                doc_type="pdf",
                filename="timeout_tika.pdf",
                anchor_text="Tệp timeout Tika",
                raw_bytes=b"slow-pdf",
                http_status=200,
                crawled_at=now,
            ),
            CrawlStatusEvent(
                doc_id=not_mod_id,
                canonical_url="https://hust.edu.vn/vi/news/unchanged-304.html",
                http_status=304,
                etag='"etag-304"',
                last_modified="Mon, 07 Dec 2026 00:00:00 GMT",
                event_type="not_modified",
            ),
            CrawlStatusEvent(
                doc_id=gone_id,
                canonical_url="https://hust.edu.vn/vi/news/removed.html",
                http_status=404,
                event_type="gone",
            ),
            CrawlStatusEvent(
                doc_id=flaky_delete_id,
                canonical_url="https://hust.edu.vn/vi/news/flaky-3x.html",
                http_status=503,
                event_type="transient_failure",
            ),
            CrawlStatusEvent(
                doc_id=flaky_keep_id,
                canonical_url="https://hust.edu.vn/vi/news/flaky-1x.html",
                http_status=503,
                event_type="transient_failure",
            ),
            CrawlStatusEvent(
                doc_id=unknown_503_id,
                canonical_url=unknown_503_url,
                http_status=503,
                event_type="transient_failure",
            ),
        ]
        return items, 12

    tika_requests: list[str] = []

    def tika_handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "PUT"
        assert str(request.url) == "http://tika-mock:9998/rmeta/text"
        assert request.headers["accept"] == "application/json"
        disp = request.headers.get("content-disposition", "")
        tika_requests.append(disp)

        if "quyet_dinh_hoc_bong.pdf" in disp:
            return httpx.Response(
                200,
                json=[
                    {
                        "X-TIKA:content": (
                            "Quyết định cấp học bổng khuyến khích học tập của Đại học Bách khoa Hà Nội "
                            "dành cho sinh viên hệ chính quy có thành tích xuất sắc học kỳ 2026.1."
                        ),
                        "xmpTPg:NPages": "2",
                        "dc:title": "Quyết định học bổng chính quy 2026",
                        "dcterms:created": "2026-12-08T09:00:00Z",
                    }
                ],
            )
        if "bieu_mau_scan_2026.pdf" in disp:
            return httpx.Response(
                200,
                json=[
                    {
                        "X-TIKA:content": "   ",
                        "xmpTPg:NPages": 1,
                    }
                ],
            )
        if "ke_hoach_dao_tao.docx" in disp:
            return httpx.Response(
                200,
                json=[
                    {
                        "X-TIKA:content": "Kế hoạch giảng dạy và học tập học kỳ 1 năm học 2026-2027 tại HUST.",
                    }
                ],
            )
        if "hong_tika.pdf" in disp:
            return httpx.Response(500, json={"error": "Tika parse crash"})
        if "timeout_tika.pdf" in disp:
            raise httpx.ReadTimeout("Tika timed out", request=request)
        return httpx.Response(404)

    search_upserted_payloads: list[dict[str, Any]] = []
    search_deleted_ids: list[str] = []

    def search_handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "http://search-mock:8080/internal/documents/batch"
        assert request.headers["x-internal-api-key"] == "secret-key-04"
        body = json.loads(request.content.decode("utf-8"))
        if request.method == "POST":
            docs = body["documents"]
            search_upserted_payloads.extend(docs)
            return httpx.Response(200, json={"indexed": len(docs), "failed": []})
        if request.method == "DELETE":
            ids = body["doc_ids"]
            search_deleted_ids.extend(ids)
            return httpx.Response(200, json={"deleted": len(ids)})
        return httpx.Response(405)

    settings = CrawlerSettings(
        tika_base_url="http://tika-mock:9998",
        search_service_base_url="http://search-mock:8080",
        internal_api_key="secret-key-04",
    )

    with (
        httpx.Client(transport=httpx.MockTransport(tika_handler)) as tika_http,
        httpx.Client(transport=httpx.MockTransport(search_handler)) as search_http,
    ):
        tika_client = TikaClient(base_url=settings.tika_base_url, client=tika_http)
        summary = run_crawl_cycle(
            settings,
            seeds=["https://hust.edu.vn/"],
            sync=True,
            enable_playwright=False,
            conn=fake_db,
            tika_client=tika_client,
            search_client=search_http,
            spider_runner=fake_spider_runner,
        )

    assert isinstance(summary, CrawlCycleSummary)
    assert summary.status == "COMPLETED"
    assert summary.pages_crawled == 12
    assert summary.items_seen == 12
    assert summary.html_upserted == 1
    assert summary.attachment_upserted == 3
    assert summary.unchanged_skipped == 2  # same_hash + 304
    assert summary.gone_marked == 1
    assert summary.transient_failures == 3
    assert summary.docs_upserted == 4  # new_html + pdf_ok + pdf_scan + docx
    assert summary.docs_deleted == 2  # gone + flaky_3x
    assert summary.errors_count == 5  # 2 TikaExtractionError (500 + timeout) + 3 transient_failure events
    assert summary.doc_type_counts == {"html": 2, "pdf": 2, "docx": 1}

    # Spider received known_urls from DB including etag/last_modified for conditional requests
    passed_known = captured_runner_call["known_urls"]
    assert "https://hust.edu.vn/vi/news/unchanged-304.html" in passed_known
    assert passed_known["https://hust.edu.vn/vi/news/unchanged-304.html"]["etag"] == '"etag-304"'
    assert "https://hust.edu.vn/vi/news/existing-1543.html" in passed_known

    # Verify Tika warning logged for broken and timed-out attachments without crashing cycle
    assert any("hong_tika.pdf" in rec.message for rec in caplog.records)
    assert any("timeout_tika.pdf" in rec.message for rec in caplog.records)

    # Verify search-service payloads
    upserted_by_id = {doc["doc_id"]: doc for doc in search_upserted_payloads}
    assert set(upserted_by_id.keys()) == {new_html_id, pdf_ok_id, pdf_scan_id, docx_id}
    assert same_hash_id not in upserted_by_id
    assert upserted_by_id[pdf_ok_id]["doc_type"] == "pdf"
    assert upserted_by_id[pdf_ok_id]["is_scanned"] is False
    assert upserted_by_id[pdf_ok_id]["title_raw"] == "Quyết định học bổng chính quy 2026"
    assert upserted_by_id[pdf_scan_id]["is_scanned"] is True
    assert "Biểu mẫu scan tuyển sinh" in upserted_by_id[pdf_scan_id]["content_raw"]
    assert upserted_by_id[docx_id]["doc_type"] == "docx"
    assert upserted_by_id[docx_id]["title_raw"] == "Kế hoạch đào tạo năm học"

    assert set(search_deleted_ids) == {gone_id, flaky_delete_id}

    # Verify PostgreSQL states (especially pre-existing untouched article & 1x failure kept SYNCED)
    assert _fetch_doc(fake_db, untouched_id)["sync_status"] == "SYNCED"  # type: ignore[index]
    assert _fetch_doc(fake_db, not_mod_id)["sync_status"] == "SYNCED"  # type: ignore[index]
    assert _fetch_doc(fake_db, not_mod_id)["consecutive_failures"] == 0  # type: ignore[index]
    assert _fetch_doc(fake_db, same_hash_id)["sync_status"] == "SYNCED"  # type: ignore[index]
    assert _fetch_doc(fake_db, gone_id)["sync_status"] == "DELETED"  # type: ignore[index]
    assert _fetch_doc(fake_db, flaky_delete_id)["sync_status"] == "DELETED"  # type: ignore[index]
    flaky_keep_row = _fetch_doc(fake_db, flaky_keep_id)
    assert flaky_keep_row is not None
    assert flaky_keep_row["sync_status"] == "SYNCED"
    assert flaky_keep_row["consecutive_failures"] == 1
    assert _fetch_doc(fake_db, unknown_503_id) is None
    assert _fetch_doc(fake_db, pdf_broken_id) is None
    assert _fetch_doc(fake_db, pdf_timeout_id) is None

    run_row = _fetch_crawl_run(fake_db, summary.run_id)
    assert run_row is not None
    assert run_row["status"] == "COMPLETED"
    assert run_row["finished_at"] is not None
    assert run_row["pages_crawled"] == 12
    assert run_row["docs_upserted"] == 4
    assert run_row["docs_deleted"] == 2
    assert run_row["errors_count"] == 5


def test_run_crawl_cycle_db_only_skips_sync_and_closes_owned_tika_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_db = FakePostgresConnection()
    url = canonicalize_url("https://hust.edu.vn/vi/news/db-only.html")
    doc_id = compute_doc_id(url)

    close_calls: list[str] = []
    orig_close = TikaClient.close

    def tracked_close(self: TikaClient) -> None:
        close_calls.append(self.base_url)
        orig_close(self)

    monkeypatch.setattr(TikaClient, "close", tracked_close)

    def fail_if_sync_called(*_args: Any, **_kwargs: Any) -> dict[str, int]:
        raise AssertionError("sync_all_pending must not be called when sync=False")

    monkeypatch.setattr(scheduler_module, "sync_all_pending", fail_if_sync_called)

    def fake_runner(_settings: CrawlerSettings, **_kwargs: Any) -> tuple[list[Any], int]:
        return (
            [
                CrawledPagePayload(
                    doc_id=doc_id,
                    canonical_url=url,
                    subdomain="hust.edu.vn",
                    doc_type="html",
                    title_raw="DB Only",
                    content_raw="Chỉ lưu PostgreSQL không gọi search-service.",
                    content_hash=hashlib.sha256(
                        "DB Only\nChỉ lưu PostgreSQL không gọi search-service.".encode("utf-8")
                    ).hexdigest(),
                    http_status=200,
                )
            ],
            1,
        )

    settings = CrawlerSettings(tika_base_url="http://owned-tika:9998")
    summary = run_crawl_cycle(
        settings,
        sync=False,
        conn=fake_db,
        spider_runner=fake_runner,
    )
    assert summary.status == "COMPLETED"
    assert summary.html_upserted == 1
    assert summary.docs_upserted == 0
    assert summary.docs_deleted == 0
    assert _fetch_doc(fake_db, doc_id)["sync_status"] == "PENDING_UPSERT"  # type: ignore[index]
    assert close_calls == ["http://owned-tika:9998"]

    # Caller-provided TikaClient must NOT be closed by run_crawl_cycle
    close_calls.clear()
    with httpx.Client(transport=httpx.MockTransport(lambda _req: httpx.Response(200, json=[]))) as hc:
        caller_tika = TikaClient(base_url="http://caller-tika:9998", client=hc)
        run_crawl_cycle(
            settings,
            sync=False,
            conn=fake_db,
            tika_client=caller_tika,
            spider_runner=fake_runner,
        )
        assert close_calls == []


def test_run_crawl_cycle_sync_partial_failures_and_fatal_failure_marks_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_db = FakePostgresConnection()
    url_ok = canonicalize_url("https://hust.edu.vn/vi/news/sync-ok.html")
    id_ok = compute_doc_id(url_ok)
    url_fail = canonicalize_url("https://hust.edu.vn/vi/news/sync-fail.html")
    id_fail = compute_doc_id(url_fail)
    del_id, _ = _seed_synced_doc(
        fake_db,
        "https://hust.edu.vn/vi/news/delete-fail.html",
        title="Xóa lỗi",
        content="Sẽ lỗi khi xóa trên search-service.",
    )

    def fake_runner(_settings: CrawlerSettings, **_kwargs: Any) -> tuple[list[Any], int]:
        return (
            [
                CrawledPagePayload(
                    doc_id=id_ok,
                    canonical_url=url_ok,
                    subdomain="hust.edu.vn",
                    doc_type="html",
                    title_raw="OK",
                    content_raw="Nội dung đồng bộ thành công.",
                    content_hash="a" * 64,
                ),
                CrawledPagePayload(
                    doc_id=id_fail,
                    canonical_url=url_fail,
                    subdomain="hust.edu.vn",
                    doc_type="html",
                    title_raw="Fail",
                    content_raw="Nội dung đồng bộ lỗi.",
                    content_hash="b" * 64,
                ),
                CrawlStatusEvent(
                    doc_id=del_id,
                    canonical_url="https://hust.edu.vn/vi/news/delete-fail.html",
                    http_status=410,
                    event_type="gone",
                ),
            ],
            3,
        )

    def partial_search_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(
                200,
                json={"indexed": 1, "failed": [{"doc_id": id_fail, "reason": "index error"}]},
            )
        if request.method == "DELETE":
            return httpx.Response(503, json={"error": "delete unavailable"})
        return httpx.Response(405)

    with httpx.Client(transport=httpx.MockTransport(partial_search_handler)) as search_http:
        summary = run_crawl_cycle(
            CrawlerSettings(),
            sync=True,
            conn=fake_db,
            search_client=search_http,
            spider_runner=fake_runner,
        )

    assert summary.docs_upserted == 1
    assert summary.docs_deleted == 0
    assert summary.errors_count == 2  # 1 upsert_failed + 1 delete_failed
    assert _fetch_doc(fake_db, id_ok)["sync_status"] == "SYNCED"  # type: ignore[index]
    assert _fetch_doc(fake_db, id_fail)["sync_status"] == "FAILED"  # type: ignore[index]
    assert _fetch_doc(fake_db, del_id)["sync_status"] == "PENDING_DELETE"  # type: ignore[index]

    # Fatal crash in spider_runner must mark crawl_runs.status = 'FAILED', close Tika, and re-raise
    closed_on_crash: list[bool] = []
    orig_close = TikaClient.close

    def track_crash_close(self: TikaClient) -> None:
        closed_on_crash.append(True)
        orig_close(self)

    monkeypatch.setattr(TikaClient, "close", track_crash_close)

    def crashing_runner(_settings: CrawlerSettings, **_kwargs: Any) -> tuple[list[Any], int]:
        raise RuntimeError("boom during crawl")

    with pytest.raises(RuntimeError, match="boom during crawl"):
        run_crawl_cycle(
            CrawlerSettings(),
            conn=fake_db,
            spider_runner=crashing_runner,
        )

    assert closed_on_crash == [True]
    with fake_db.cursor() as cur:
        cur.execute(
            "SELECT status, finished_at, errors_count FROM crawl_runs ORDER BY started_at DESC LIMIT 1"
        )
        last_run = cur.fetchone()
    assert last_run is not None
    assert last_run[0] == "FAILED"
    assert last_run[1] is not None
    assert last_run[2] >= 1


def test_create_crawl_scheduler_registers_apscheduler_job_and_executes_safely() -> None:
    fake_db = FakePostgresConnection()

    @contextmanager
    def db_factory() -> Iterator[FakePostgresConnection]:
        yield fake_db

    runner_calls = 0

    def fake_runner(_settings: CrawlerSettings, **_kwargs: Any) -> tuple[list[Any], int]:
        nonlocal runner_calls
        runner_calls += 1
        return ([], 0)

    settings = CrawlerSettings(crawl_interval_minutes=15)
    scheduler = create_crawl_scheduler(
        settings,
        sync=False,
        conn_factory=db_factory,
        spider_runner=fake_runner,
    )
    try:
        assert isinstance(scheduler, BackgroundScheduler)
        job = scheduler.get_job(CRAWL_JOB_ID)
        assert job is not None
        assert job.id == "hust_incremental_crawl"
        assert job.max_instances == 1
        assert job.coalesce is True
        assert isinstance(job.trigger, IntervalTrigger)
        assert job.trigger.interval == timedelta(minutes=15)

        # Triggering the registered job function runs run_crawl_cycle cleanly
        job.func()
        assert runner_calls == 1
        with fake_db.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM crawl_runs WHERE status = 'COMPLETED'")
            assert cur.fetchone()[0] == 1  # type: ignore[index]

        # Start and shutdown lifecycle must work without hanging
        scheduler.start()
        assert scheduler.running is True
    finally:
        if scheduler.running:
            scheduler.shutdown(wait=False)
    assert scheduler.running is False

    # Scheduled job swallows exceptions after recording FAILED so APScheduler keeps running
    def exploding_runner(_settings: CrawlerSettings, **_kwargs: Any) -> tuple[list[Any], int]:
        raise RuntimeError("transient scheduler crash")

    err_scheduler = create_crawl_scheduler(
        settings,
        sync=False,
        conn_factory=db_factory,
        spider_runner=exploding_runner,
    )
    err_job = err_scheduler.get_job(CRAWL_JOB_ID)
    assert err_job is not None
    err_job.func()
    with fake_db.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM crawl_runs WHERE status = 'FAILED'")
        assert cur.fetchone()[0] == 1  # type: ignore[index]

    with pytest.raises(ValueError):
        create_crawl_scheduler(CrawlerSettings(crawl_interval_minutes=0))


def test_run_crawl_cli_flags_settings_override_summary_and_exit_codes(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("TIKA_BASE_URL", "http://env-tika:9998")
    monkeypatch.setenv("SEARCH_SERVICE_BASE_URL", "http://env-search:8080")
    monkeypatch.setenv("INTERNAL_API_KEY", "env-secret-key")
    monkeypatch.setenv("CRAWL_INTERVAL_MINUTES", "90")

    calls: list[dict[str, Any]] = []

    def fake_run_cycle(
        settings: CrawlerSettings | None = None,
        *,
        seeds: Any = None,
        sync: bool = True,
        enable_playwright: bool = True,
        **_kwargs: Any,
    ) -> CrawlCycleSummary:
        calls.append(
            {
                "settings": settings,
                "seeds": seeds,
                "sync": sync,
                "enable_playwright": enable_playwright,
            }
        )
        return CrawlCycleSummary(
            run_id="run-123",
            status="COMPLETED",
            pages_crawled=12,
            items_seen=10,
            html_upserted=7,
            attachment_upserted=3,
            unchanged_skipped=0,
            gone_marked=0,
            transient_failures=0,
            docs_upserted=10 if sync else 0,
            docs_deleted=1 if sync else 0,
            errors_count=0,
            doc_type_counts={"html": 7, "pdf": 3},
        )

    monkeypatch.setattr(run_crawl, "run_crawl_cycle", fake_run_cycle)

    rc_db_only = run_crawl.main(
        [
            "--max-pages",
            "40",
            "--max-depth",
            "2",
            "--seeds",
            "https://hust.edu.vn/",
            "--seeds",
            "https://soict.hust.edu.vn/, https://ts.hust.edu.vn/",
            "--db-only",
            "--no-playwright",
        ]
    )
    assert rc_db_only == 0
    assert len(calls) == 1
    c1 = calls[0]
    s1: CrawlerSettings = c1["settings"]
    assert s1.max_pages == 40
    assert s1.max_depth == 2
    assert s1.seed_urls == (
        "https://hust.edu.vn/",
        "https://soict.hust.edu.vn/",
        "https://ts.hust.edu.vn/",
    )
    # Env settings MUST NOT be dropped when overriding from CLI
    assert s1.tika_base_url == "http://env-tika:9998"
    assert s1.search_service_base_url == "http://env-search:8080"
    assert s1.internal_api_key == "env-secret-key"
    assert s1.crawl_interval_minutes == 90
    assert c1["seeds"] == s1.seed_urls
    assert c1["sync"] is False
    assert c1["enable_playwright"] is False

    out1 = capsys.readouterr().out
    for expected_key in (
        "run_id: run-123",
        "status: COMPLETED",
        "pages_crawled: 12",
        "docs_upserted: 0",
        "docs_deleted: 0",
        "errors_count: 0",
        '"html": 7',
        '"pdf": 3',
    ):
        assert expected_key in out1

    rc_sync = run_crawl.main(
        [
            "--sync",
            "--search-url",
            "http://localhost:18080",
            "--tika-url",
            "http://localhost:19998",
            "--api-key",
            "cli-secret",
        ]
    )
    assert rc_sync == 0
    c2 = calls[1]
    s2: CrawlerSettings = c2["settings"]
    assert s2.search_service_base_url == "http://localhost:18080"
    assert s2.tika_base_url == "http://localhost:19998"
    assert s2.internal_api_key == "cli-secret"
    assert c2["seeds"] is None
    assert c2["sync"] is True
    assert c2["enable_playwright"] is True
    out2 = capsys.readouterr().out
    assert "docs_upserted: 10" in out2
    assert "docs_deleted: 1" in out2

    # COMPLETED with partial errors_count > 0 prints errors_count and returns 0
    monkeypatch.setattr(
        run_crawl,
        "run_crawl_cycle",
        lambda *_a, **_kw: CrawlCycleSummary(
            run_id="run-partial",
            status="COMPLETED",
            pages_crawled=8,
            docs_upserted=6,
            docs_deleted=1,
            errors_count=2,
            doc_type_counts={"html": 6},
        ),
    )
    assert run_crawl.main(["--max-pages", "8"]) == 0
    partial_out = capsys.readouterr().out
    assert "status: COMPLETED" in partial_out
    assert "errors_count: 2" in partial_out

    # Fatal failure -> exit code 1
    def failing_run_cycle(*_args: Any, **_kwargs: Any) -> CrawlCycleSummary:
        raise RuntimeError("db unavailable")

    monkeypatch.setattr(run_crawl, "run_crawl_cycle", failing_run_cycle)
    assert run_crawl.main(["--max-pages", "5"]) == 1
    err = capsys.readouterr().err
    assert "FAILED" in err

    # Non-COMPLETED status -> exit code 1
    monkeypatch.setattr(
        run_crawl,
        "run_crawl_cycle",
        lambda *_a, **_kw: CrawlCycleSummary(run_id="run-fail", status="FAILED", errors_count=1),
    )
    assert run_crawl.main(["--max-pages", "5"]) == 1

    # Conflicting / invalid CLI flags
    with pytest.raises(SystemExit):
        run_crawl.main(["--db-only", "--sync"])
    with pytest.raises(SystemExit):
        run_crawl.main(["--max-pages", "-1"])
    with pytest.raises(SystemExit):
        run_crawl.main(["--seeds", " , "])


def test_fastapi_lifespan_scheduler_disabled_and_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Default / ENABLE_SCHEDULER=false -> no scheduler started, endpoints intact
    monkeypatch.setenv("ENABLE_SCHEDULER", "false")

    def fail_if_created(_settings: CrawlerSettings) -> Any:
        raise AssertionError("create_crawl_scheduler must not run when ENABLE_SCHEDULER=false")

    monkeypatch.setattr(main_module, "create_crawl_scheduler", fail_if_created)
    with TestClient(main_module.app) as client:
        assert main_module.app.state.scheduler is None
        health = client.get("/health")
        assert health.status_code == 200
        assert health.json() == {"status": "UP", "service": "crawler-nlp"}
        tok = client.post("/tokenize", json={"text": "Sinh viên Bách khoa", "remove_stopwords": False})
        assert tok.status_code == 200
        assert tok.json()["tokens"] == ["sinh_viên", "bách_khoa"]

    # 2. ENABLE_SCHEDULER=true -> starts scheduler on startup and calls shutdown(wait=False)
    class FakeScheduler:
        def __init__(self, settings: CrawlerSettings) -> None:
            self.settings = settings
            self.running = False
            self.start_calls = 0
            self.shutdown_waits: list[bool] = []

        def start(self) -> None:
            self.start_calls += 1
            self.running = True

        def shutdown(self, wait: bool = True) -> None:
            self.shutdown_waits.append(wait)
            self.running = False

    created: list[FakeScheduler] = []

    def fake_create(settings: CrawlerSettings) -> FakeScheduler:
        sched = FakeScheduler(settings)
        created.append(sched)
        return sched

    monkeypatch.setenv("ENABLE_SCHEDULER", "true")
    monkeypatch.setenv("CRAWL_INTERVAL_MINUTES", "45")
    monkeypatch.setattr(main_module, "create_crawl_scheduler", fake_create)

    with TestClient(main_module.app) as client:
        assert len(created) == 1
        assert created[0].settings.enable_scheduler is True
        assert created[0].settings.crawl_interval_minutes == 45
        assert created[0].start_calls == 1
        assert main_module.app.state.scheduler is created[0]
        assert client.get("/health").json() == {"status": "UP", "service": "crawler-nlp"}

    assert created[0].shutdown_waits == [False]
    assert main_module.app.state.scheduler is None

    # 3. Also verify real APScheduler BackgroundScheduler works cleanly inside lifespan
    monkeypatch.setattr(main_module, "create_crawl_scheduler", create_crawl_scheduler)
    with TestClient(main_module.app) as client:
        real_sched = main_module.app.state.scheduler
        assert isinstance(real_sched, BackgroundScheduler)
        assert real_sched.running is True
        assert real_sched.get_job(CRAWL_JOB_ID) is not None
        assert client.get("/health").status_code == 200
    assert real_sched.running is False


def test_run_discovery_and_seeding_wires_discovery_sitemaps_links_and_settings() -> None:
    fake_db = FakePostgresConnection()
    ensure_schema(fake_db)
    fake_db.commit()

    with fake_db.cursor() as cur:
        cur.execute(
            "INSERT INTO document_links (source_doc_id, target_url) VALUES (%s, %s)",
            ("a" * 64, "https://soict.hust.edu.vn/vi/news/from-link.html"),
        )
    fake_db.commit()

    discovered_payload = [
        DiscoveredSubdomain(
            subdomain="seee.hust.edu.vn",
            base_url="https://seee.hust.edu.vn/",
            discovery_source="seed",
            is_alive=True,
            http_status=200,
        ),
        DiscoveredSubdomain(
            subdomain="dead.hust.edu.vn",
            base_url="https://dead.hust.edu.vn/",
            discovery_source="crtsh",
            is_alive=False,
            error="NXDOMAIN",
        ),
    ]
    captured_sitemap_bases: list[list[str]] = []

    def fake_discover(**_kwargs: Any) -> list[DiscoveredSubdomain]:
        return discovered_payload

    def fake_harvest(base_urls: list[str], **kwargs: Any) -> tuple[list[HarvestedUrl], SitemapHarvestSummary]:
        captured_sitemap_bases.append(list(base_urls))
        assert kwargs["allow_insecure_ssl"] is True
        urls = [
            HarvestedUrl(
                canonical_url="https://seee.hust.edu.vn/tuyen-sinh-2026.html",
                subdomain="seee.hust.edu.vn",
                doc_type="html",
                priority=5,
            ),
            HarvestedUrl(
                canonical_url="https://seee.hust.edu.vn/files/thong-bao.pdf",
                subdomain="seee.hust.edu.vn",
                doc_type="pdf",
                priority=10,
            ),
        ]
        return (
            urls,
            SitemapHarvestSummary(
                subdomains_scanned=len(base_urls),
                sitemaps_fetched=1,
                urls_found=len(urls),
                urls_by_subdomain={"seee.hust.edu.vn": 2},
                errors=[],
            ),
        )

    settings = CrawlerSettings(
        seed_urls=("https://hust.edu.vn/", "https://dead.hust.edu.vn/"),
        allow_insecure_ssl_fallback_hust=True,
    )
    summary = run_discovery_and_seeding(
        settings,
        conn=fake_db,
        discover_fn=fake_discover,
        harvest_sitemaps_fn=fake_harvest,
    )

    assert isinstance(summary, DiscoveryAndSeedingSummary)
    assert summary.subdomains_discovered == 2
    assert summary.subdomains_alive == 1
    assert summary.subdomains_saved == 2
    assert summary.settings_seeds_inserted == 2
    assert summary.subdomain_seeds_inserted == 1
    assert summary.sitemaps_scanned == 2  # seee.hust.edu.vn + hust.edu.vn (dead.hust.edu.vn excluded)
    assert summary.sitemaps_fetched == 1
    assert summary.sitemap_urls_found == 2
    assert summary.sitemap_seeds_inserted == 2
    assert summary.document_link_seeds_inserted == 1
    assert summary.total_frontier_seeded == 6
    assert summary.errors == []

    assert captured_sitemap_bases == [["https://seee.hust.edu.vn/", "https://hust.edu.vn/"]]

    with fake_db.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM discovered_subdomains")
        assert cur.fetchone()[0] == 2  # type: ignore[index]
        cur.execute(
            "SELECT canonical_url, discovery_source, priority FROM crawl_frontier ORDER BY canonical_url"
        )
        frontier_rows = {row[0]: (row[1], row[2]) for row in cur.fetchall()}

    assert frontier_rows["https://seee.hust.edu.vn/files/thong-bao.pdf"] == ("sitemap", 10)
    assert frontier_rows["https://seee.hust.edu.vn/tuyen-sinh-2026.html"] == ("sitemap", 5)
    assert frontier_rows["https://soict.hust.edu.vn/vi/news/from-link.html"] == ("document_links", 2)
    assert frontier_rows["https://seee.hust.edu.vn/"] == ("subdomain_discovery", 5)


def test_run_discovery_and_seeding_marks_has_sitemap_and_handles_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_db = FakePostgresConnection()
    marked_calls: list[tuple[tuple[str, ...], dict[str, Any]]] = []

    def fake_mark(subdomains: Any, **kwargs: Any) -> int:
        marked_calls.append((tuple(subdomains), kwargs))
        return len(tuple(subdomains))

    monkeypatch.setattr(scheduler_module, "mark_subdomains_has_sitemap", fake_mark)

    def fake_discover(**_kwargs: Any) -> list[DiscoveredSubdomain]:
        return [
            DiscoveredSubdomain(
                subdomain="seee.hust.edu.vn",
                base_url="https://seee.hust.edu.vn/",
                discovery_source="seed",
                is_alive=True,
                http_status=200,
            ),
            DiscoveredSubdomain(
                subdomain="sme.hust.edu.vn",
                base_url="https://sme.hust.edu.vn/",
                discovery_source="seed",
                is_alive=True,
                http_status=200,
            ),
        ]

    def fake_harvest_explicit(base_urls: list[str], **_kwargs: Any) -> tuple[list[HarvestedUrl], SitemapHarvestSummary]:
        return (
            [],
            SitemapHarvestSummary(
                subdomains_scanned=len(base_urls),
                sitemaps_fetched=2,
                urls_found=0,
                urls_by_subdomain={},
                errors=[],
                hosts_with_sitemap=("seee.hust.edu.vn", "sme.hust.edu.vn"),
            ),
        )

    settings = CrawlerSettings(seed_urls=("https://seee.hust.edu.vn/",))
    run_discovery_and_seeding(
        settings,
        conn=fake_db,
        do_seed_from_links=False,
        discover_fn=fake_discover,
        harvest_sitemaps_fn=fake_harvest_explicit,
    )
    assert len(marked_calls) == 1
    assert marked_calls[0][0] == ("seee.hust.edu.vn", "sme.hust.edu.vn")
    assert marked_calls[0][1]["conn"] is fake_db

    # Fallback to urls_by_subdomain when hosts_with_sitemap is empty
    marked_calls.clear()

    def fake_harvest_fallback(base_urls: list[str], **_kwargs: Any) -> tuple[list[HarvestedUrl], SitemapHarvestSummary]:
        return (
            [],
            SitemapHarvestSummary(
                subdomains_scanned=len(base_urls),
                sitemaps_fetched=1,
                urls_found=3,
                urls_by_subdomain={"sme.hust.edu.vn": 3},
                errors=[],
            ),
        )

    run_discovery_and_seeding(
        settings,
        conn=fake_db,
        do_discover_subdomains=False,
        do_seed_from_links=False,
        harvest_sitemaps_fn=fake_harvest_fallback,
    )
    assert len(marked_calls) == 1
    assert marked_calls[0][0] == ("sme.hust.edu.vn",)

    # Errors during mark_subdomains_has_sitemap are swallowed safely
    def exploding_mark(_subdomains: Any, **_kwargs: Any) -> int:
        raise RuntimeError("discovered_subdomains missing")

    monkeypatch.setattr(scheduler_module, "mark_subdomains_has_sitemap", exploding_mark)
    summary = run_discovery_and_seeding(
        settings,
        conn=fake_db,
        do_discover_subdomains=False,
        do_seed_from_links=False,
        harvest_sitemaps_fn=fake_harvest_explicit,
    )
    assert summary.sitemaps_fetched == 2


def test_create_crawl_scheduler_parallel_mode_and_error_isolation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_db = FakePostgresConnection()

    @contextmanager
    def db_factory() -> Iterator[FakePostgresConnection]:
        yield fake_db

    discovery_calls: list[dict[str, Any]] = []
    parallel_calls: list[dict[str, Any]] = []

    def fake_discovery(settings: CrawlerSettings, **kwargs: Any) -> DiscoveryAndSeedingSummary:
        discovery_calls.append({"settings": settings, **kwargs})
        return DiscoveryAndSeedingSummary(total_frontier_seeded=4)

    def fake_parallel(settings: CrawlerSettings, **kwargs: Any) -> ParallelCrawlSummary:
        parallel_calls.append({"settings": settings, **kwargs})
        return ParallelCrawlSummary(
            run_id="parallel-run-1",
            status="COMPLETED",
            waves_completed=2,
            workers=3,
            pages_crawled=15,
            docs_upserted=12,
            docs_deleted=1,
            errors_count=0,
        )

    monkeypatch.setattr(scheduler_module, "run_discovery_and_seeding", fake_discovery)
    monkeypatch.setattr(scheduler_module, "run_parallel_crawl", fake_parallel)

    settings = CrawlerSettings(crawl_interval_minutes=20)
    scheduler = create_crawl_scheduler(
        settings,
        seeds=["https://soict.hust.edu.vn/"],
        sync=False,
        enable_playwright=False,
        conn_factory=db_factory,
        use_parallel=True,
        workers=3,
        waves=2,
        wave_size=50,
        discover_before_crawl=True,
        harvest_sitemaps_before_crawl=True,
        seed_from_links_before_crawl=True,
    )
    job = scheduler.get_job(CRAWL_JOB_ID)
    assert job is not None
    job.func()

    assert len(discovery_calls) == 1
    assert discovery_calls[0]["do_discover_subdomains"] is True
    assert discovery_calls[0]["do_harvest_sitemaps"] is True
    assert discovery_calls[0]["do_seed_from_links"] is True
    assert discovery_calls[0]["seeds"] == ["https://soict.hust.edu.vn/"]

    assert len(parallel_calls) == 1
    assert parallel_calls[0]["workers"] == 3
    assert parallel_calls[0]["waves"] == 2
    assert parallel_calls[0]["wave_size"] == 50
    assert parallel_calls[0]["sync"] is False
    assert parallel_calls[0]["enable_playwright"] is False

    # Parallel scheduled failure is logged and swallowed cleanly
    monkeypatch.setattr(
        scheduler_module,
        "run_parallel_crawl",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("parallel crash")),
    )
    job.func()


def test_run_crawl_cli_discovery_parallel_continuous_and_stats_flags(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def fail_if_legacy_called(*_args: Any, **_kwargs: Any) -> CrawlCycleSummary:
        raise AssertionError("run_crawl_cycle must not run when Wave 2 flags are active")

    monkeypatch.setattr(run_crawl, "run_crawl_cycle", fail_if_legacy_called)

    discovery_calls: list[dict[str, Any]] = []
    parallel_calls: list[dict[str, Any]] = []
    seeded_calls: list[dict[str, Any]] = []
    stats_calls = 0

    def fake_discovery(settings: CrawlerSettings, **kwargs: Any) -> DiscoveryAndSeedingSummary:
        discovery_calls.append({"settings": settings, **kwargs})
        return DiscoveryAndSeedingSummary(
            subdomains_discovered=10,
            subdomains_alive=8,
            subdomains_saved=10,
            subdomain_seeds_inserted=8,
            sitemaps_scanned=8,
            sitemaps_fetched=5,
            sitemap_urls_found=120,
            sitemap_seeds_inserted=115,
            document_link_seeds_inserted=25,
            settings_seeds_inserted=4,
            total_frontier_seeded=152,
            errors=[],
        )

    def fake_parallel(settings: CrawlerSettings, **kwargs: Any) -> ParallelCrawlSummary:
        parallel_calls.append({"settings": settings, **kwargs})
        return ParallelCrawlSummary(
            run_id="par-123",
            status="COMPLETED",
            waves_completed=3,
            workers=kwargs["workers"] or settings.crawl_workers,
            pages_crawled=42,
            items_seen=45,
            html_upserted=30,
            attachment_upserted=10,
            unchanged_skipped=2,
            gone_marked=1,
            transient_failures=2,
            docs_upserted=40,
            docs_deleted=1,
            new_urls_seeded=18,
            errors_count=2,
            doc_type_counts={"html": 30, "pdf": 10},
        )

    def fake_seed_urls(urls: Any, **kwargs: Any) -> int:
        seeded_calls.append({"urls": tuple(urls), **kwargs})
        return len(urls)

    def fake_get_stats() -> dict[str, Any]:
        nonlocal stats_calls
        stats_calls += 1
        return {
            "total": 200,
            "pending": 100,
            "leased": 4,
            "done": 90,
            "failed": 2,
            "skipped": 4,
            "crawled_docs": 88,
            "subdomains": {
                "hust.edu.vn": SubdomainCoverageStats(
                    subdomain="hust.edu.vn",
                    pending=60,
                    leased=2,
                    done=50,
                    failed=1,
                    skipped=2,
                    crawled_docs=49,
                    total_frontier=115,
                ),
                "soict.hust.edu.vn": SubdomainCoverageStats(
                    subdomain="soict.hust.edu.vn",
                    pending=40,
                    leased=2,
                    done=40,
                    failed=1,
                    skipped=2,
                    crawled_docs=39,
                    total_frontier=85,
                ),
            },
        }

    monkeypatch.setattr(run_crawl, "run_discovery_and_seeding", fake_discovery)
    monkeypatch.setattr(run_crawl, "run_parallel_crawl", fake_parallel)
    monkeypatch.setattr(run_crawl, "seed_frontier_urls", fake_seed_urls)
    monkeypatch.setattr(run_crawl, "get_frontier_stats", fake_get_stats)

    # 1. Discovery/seeding only
    rc_disc = run_crawl.main(["--discover-subdomains", "--harvest-sitemaps", "--seed-from-links"])
    assert rc_disc == 0
    assert len(discovery_calls) == 1
    assert len(parallel_calls) == 0
    assert stats_calls == 0
    disc_out = capsys.readouterr().out
    assert "subdomains_alive: 8" in disc_out
    assert "total_frontier_seeded: 152" in disc_out

    # 2. Combined discovery + parallel + stats
    rc_all = run_crawl.main(
        [
            "--discover-subdomains",
            "--harvest-sitemaps",
            "--seed-from-links",
            "--workers",
            "6",
            "--waves",
            "3",
            "--wave-size",
            "250",
            "--max-pages-per-subdomain",
            "300",
            "--tika-concurrency",
            "8",
            "--db-only",
            "--no-playwright",
            "--stats",
        ]
    )
    assert rc_all == 0
    assert len(discovery_calls) == 2
    assert len(parallel_calls) == 1
    assert stats_calls == 1
    p1 = parallel_calls[0]
    assert p1["workers"] == 6
    assert p1["waves"] == 3
    assert p1["wave_size"] == 250
    assert p1["continuous"] is False
    assert p1["max_pages_per_subdomain"] == 300
    assert p1["tika_concurrency"] == 8
    assert p1["sync"] is False
    assert p1["enable_playwright"] is False
    assert p1["settings"].crawl_workers == 6
    assert p1["settings"].wave_size == 250
    assert p1["settings"].max_pages_per_subdomain == 300
    assert p1["settings"].tika_concurrency == 8
    combined_out = capsys.readouterr().out
    assert "Discovery & seeding summary:" in combined_out
    assert "Parallel crawl summary:" in combined_out
    assert "run_id: par-123" in combined_out
    assert "waves_completed: 3" in combined_out
    assert "Frontier coverage stats:" in combined_out
    assert "soict.hust.edu.vn: pending=40" in combined_out

    # 3. Continuous mode with explicit --seeds (seeds frontier without discovery)
    rc_cont = run_crawl.main(["--continuous", "--workers", "2", "--seeds", "https://soict.hust.edu.vn/"])
    assert rc_cont == 0
    assert len(seeded_calls) == 1
    assert seeded_calls[0]["urls"] == ("https://soict.hust.edu.vn/",)
    assert parallel_calls[1]["continuous"] is True
    assert parallel_calls[1]["workers"] == 2

    # 4. --stats standalone
    capsys.readouterr()
    rc_stats = run_crawl.main(["--stats"])
    assert rc_stats == 0
    stats_out = capsys.readouterr().out
    assert "total: 200" in stats_out
    assert "crawled_docs: 88" in stats_out
    assert "hust.edu.vn: pending=60" in stats_out

    # 5. Non-COMPLETED ParallelCrawlSummary -> exit code 1
    monkeypatch.setattr(
        run_crawl,
        "run_parallel_crawl",
        lambda *_a, **_kw: ParallelCrawlSummary(run_id="par-fail", status="FAILED", errors_count=1),
    )
    assert run_crawl.main(["--workers", "2"]) == 1

    # 6. Invalid numeric Wave 2 flags
    for bad_args in (
        ["--workers", "0"],
        ["--waves", "0"],
        ["--wave-size", "0"],
        ["--tika-concurrency", "0"],
        ["--max-pages-per-subdomain", "-1"],
    ):
        with pytest.raises(SystemExit):
            run_crawl.main(bad_args)


def test_scheduler_process_status_event_handles_skipped_safely() -> None:
    skipped_event = CrawlStatusEvent(
        doc_id=compute_doc_id("https://hust.edu.vn/skip-me"),
        canonical_url="https://hust.edu.vn/skip-me",
        event_type="skipped",
        origin_url="https://hust.edu.vn/skip-me",
        skip_reason="robots_txt",
    )
    result = scheduler_module._process_status_event(
        skipped_event,
        known_doc_ids=set(),
        db_kwargs={},
    )
    assert result == (0, 0, 0, 0)

    fake_db = FakePostgresConnection()
    summary = run_crawl_cycle(
        CrawlerSettings(),
        seeds=["https://hust.edu.vn/skip-me"],
        sync=False,
        enable_playwright=False,
        conn=fake_db,
        spider_runner=lambda *_a, **_kw: ([skipped_event], 1),
    )
    assert summary.status == "COMPLETED"
    assert summary.errors_count == 0
    assert summary.gone_marked == 0
    assert summary.transient_failures == 0
