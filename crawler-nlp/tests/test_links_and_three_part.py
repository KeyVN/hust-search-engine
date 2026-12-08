from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import unicodedata
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

import httpx
import pytest
from scrapy.http import HtmlResponse, Request

import crawler_nlp.ingest_json as ingest_json
from crawler_nlp.config import CrawlerSettings
from crawler_nlp.crawl_models import (
    CrawledPagePayload,
    DocumentLinkPayload,
    deserialize_crawl_item,
    serialize_crawl_item,
)
from crawler_nlp.crawl_sync import (
    load_known_url_states,
    refresh_inlinks_for_documents,
    save_document_links,
    sync_all_pending,
    upsert_crawled_document,
)
from crawler_nlp.db import SCHEMA_MIGRATION_STATEMENTS, ensure_schema
from crawler_nlp.ingest_json import (
    load_and_prepare_json,
    load_and_prepare_json_with_links,
    load_pending_documents_from_db,
    save_document_links_to_db,
    upsert_documents_to_db,
)
from crawler_nlp.link_processing import (
    DocumentLinkRecord,
    aggregate_inlink_texts,
    extract_clean_links_from_source,
    extract_sapo_from_content,
    filter_boilerplate_links,
    is_junk_link_text,
)
from crawler_nlp.scheduler import run_crawl_cycle
from crawler_nlp.spider import HustSpider, extract_html_content
from crawler_nlp.url_utils import canonicalize_url, compute_doc_id

_TIMESTAMP_COLUMNS = frozenset(
    {"published_at", "crawled_at", "updated_at", "started_at", "finished_at", "created_at"}
)
_SQL_PARAM_OR_ANY_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)\s*=\s*ANY\(%s\)|%s")
_NAMED_PARAM_RE = re.compile(r"%\(([A-Za-z_][A-Za-z0-9_]*)\)s")
_ALTER_ADD_COL_RE = re.compile(
    r"^\s*ALTER\s+TABLE\s+([A-Za-z_][A-Za-z0-9_]*)\s+ADD\s+COLUMN\s+IF\s+NOT\s+EXISTS\s+([A-Za-z_][A-Za-z0-9_]*)\s+(.+?)\s*;?\s*$",
    re.IGNORECASE,
)


class _LegacyFakeCursor:
    def __init__(self, conn: _LegacyFakePostgresConnection) -> None:
        self._conn = conn
        self._cursor = conn._sqlite.cursor()

    def __enter__(self) -> _LegacyFakeCursor:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self._cursor.close()

    def _convert(self, value: Any) -> Any:
        return value.isoformat() if isinstance(value, datetime) else value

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
            return _NAMED_PARAM_RE.sub(r":\1", translated), {
                k: self._convert(v) for k, v in params.items()
            }

        param_list = list(params)
        final_params: list[Any] = []
        parts: list[str] = []
        idx = 0
        p_idx = 0
        for m in _SQL_PARAM_OR_ANY_RE.finditer(translated):
            parts.append(translated[idx : m.start()])
            if m.group(1) is not None:
                seq = list(param_list[p_idx])
                p_idx += 1
                if seq:
                    parts.append(f"{m.group(1)} IN ({', '.join('?' for _ in seq)})")
                    final_params.extend(self._convert(x) for x in seq)
                else:
                    parts.append("1 = 0")
            else:
                parts.append("?")
                final_params.append(self._convert(param_list[p_idx]))
                p_idx += 1
            idx = m.end()
        parts.append(translated[idx:])
        return "".join(parts), tuple(final_params)

    def execute(self, sql: str, params: Any = None) -> _LegacyFakeCursor:
        t_sql, c_params = self._translate_sql(sql, params)
        self._cursor.execute(t_sql, c_params)
        return self

    def executemany(self, sql: str, seq_of_params: list[Any]) -> _LegacyFakeCursor:
        for params in seq_of_params:
            self.execute(sql, params)
        return self

    def fetchone(self) -> Any:
        return self._decode_row(self._cursor.fetchone())

    def fetchall(self) -> list[Any]:
        return [self._decode_row(row) for row in self._cursor.fetchall()]


class _LegacyFakePostgresConnection:
    """In-memory SQLite connection starting with pre-migration legacy schema."""

    def __init__(self) -> None:
        self._sqlite = sqlite3.connect(":memory:")
        self._clock = datetime(2026, 12, 9, 0, 0, 0, tzinfo=timezone.utc)
        self._sqlite.executescript(
            """
            CREATE TABLE crawled_documents (
                doc_id TEXT PRIMARY KEY,
                canonical_url TEXT UNIQUE NOT NULL,
                subdomain TEXT NOT NULL,
                doc_type TEXT NOT NULL,
                title_raw TEXT,
                content_raw TEXT,
                content_segmented TEXT,
                etag TEXT,
                last_modified TEXT,
                content_hash TEXT,
                http_status INTEGER,
                is_scanned INTEGER NOT NULL DEFAULT 0,
                consecutive_failures INTEGER NOT NULL DEFAULT 0,
                sync_status TEXT NOT NULL,
                published_at TEXT,
                crawled_at TEXT,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE crawl_runs (
                run_id TEXT PRIMARY KEY,
                started_at TEXT NOT NULL,
                finished_at TEXT,
                status TEXT NOT NULL,
                pages_crawled INTEGER NOT NULL DEFAULT 0,
                docs_upserted INTEGER NOT NULL DEFAULT 0,
                docs_deleted INTEGER NOT NULL DEFAULT 0,
                errors_count INTEGER NOT NULL DEFAULT 0
            );
            """
        )

    def _next_now_iso(self) -> str:
        self._clock += timedelta(microseconds=1)
        return self._clock.isoformat()

    def cursor(self) -> _LegacyFakeCursor:
        return _LegacyFakeCursor(self)

    def commit(self) -> None:
        self._sqlite.commit()

    def close(self) -> None:
        return None


def test_schema_sql_and_auto_migrate_from_legacy_db() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    schema_sql = (repo_root / "infra" / "postgres" / "init" / "01-schema.sql").read_text(
        encoding="utf-8"
    )
    for col in ("intro_raw", "intro_segmented", "inlink_text_raw", "structured_search_text"):
        assert col in schema_sql
    assert "CREATE TABLE IF NOT EXISTS document_links" in schema_sql
    assert "source_doc_id CHAR(64) NOT NULL" in schema_sql
    assert "target_doc_id CHAR(64)" in schema_sql
    assert "REFERENCES crawled_documents" not in schema_sql.split("document_links", 1)[1]
    assert "idx_document_links_source_doc_id" in schema_sql
    assert "idx_document_links_target_doc_id" in schema_sql
    assert "idx_document_links_target_url" in schema_sql

    assert any("CREATE TABLE IF NOT EXISTS document_links" in s for s in SCHEMA_MIGRATION_STATEMENTS)
    assert any(
        "ALTER TABLE crawled_documents ADD COLUMN IF NOT EXISTS intro_raw TEXT" in s
        for s in SCHEMA_MIGRATION_STATEMENTS
    )

    # Legacy FakePostgresConnection starts WITHOUT the 4 new columns and WITHOUT document_links.
    legacy_db = _LegacyFakePostgresConnection()
    before_cols = {
        row[1]
        for row in legacy_db._sqlite.execute("PRAGMA table_info(crawled_documents)").fetchall()
    }
    assert "intro_raw" not in before_cols
    tables_before = {
        row[0]
        for row in legacy_db._sqlite.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    assert "document_links" not in tables_before

    # Calling ensure_schema twice is safe and idempotent.
    ensure_schema(legacy_db)
    ensure_schema(legacy_db)

    after_cols = {
        row[1]
        for row in legacy_db._sqlite.execute("PRAGMA table_info(crawled_documents)").fetchall()
    }
    assert {"intro_raw", "intro_segmented", "inlink_text_raw", "structured_search_text"} <= after_cols
    tables_after = {
        row[0]
        for row in legacy_db._sqlite.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    assert "document_links" in tables_after

    # Auto-migrate also triggers automatically before DB read/write in crawl_sync & ingest_json.
    fresh_legacy_1 = _LegacyFakePostgresConnection()
    assert load_known_url_states(conn=fresh_legacy_1) == {}
    tables_1 = {
        row[0]
        for row in fresh_legacy_1._sqlite.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    assert "document_links" in tables_1

    fresh_legacy_2 = _LegacyFakePostgresConnection()
    prev_connect = ingest_json.connect_db
    from contextlib import contextmanager

    @contextmanager
    def _fake_connect(_dsn: str | None = None):
        yield fresh_legacy_2

    ingest_json.connect_db = _fake_connect
    try:
        assert load_pending_documents_from_db() == []
    finally:
        ingest_json.connect_db = prev_connect
    tables_2 = {
        row[0]
        for row in fresh_legacy_2._sqlite.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    assert "document_links" in tables_2


def test_olinks_handles_none_invalid_urls_junk_and_boilerplate_threshold(tmp_path: Path) -> None:
    source_id = compute_doc_id("https://hust.edu.vn/vi/news/source.html")
    raw_olinks = [
        None,
        "not-a-dict",
        123,
        {"dest": None, "atext": "Broken", "etext": "Broken"},
        {"dest": "javascript: void(0)", "atext": "Menu JS", "etext": "Menu JS"},
        {"dest": "mailto:info@hust.edu.vn", "atext": "Email", "etext": "Email"},
        {"dest": "https://facebook.com/dhbkhanoi", "atext": "Facebook HUST", "etext": "Facebook"},
        {"dest": "http://hust.edu.vn:badport/test", "atext": "Bad port", "etext": "Bad port"},
        {"dest": "https://hust.edu.vn/uploads/logo.png", "atext": "Logo", "etext": "Logo"},
        {"dest": "https://hust.edu.vn/vi/news/source.html#top", "atext": "Self link", "etext": "Self"},
        {"dest": "https://hust.edu.vn/vi/news/a.html", "atext": "vào đây", "etext": "Trình duyệt của bạn đã tắt chức năng hỗ trợ JavaScript. Để tham khảo cách bật JavaScript, hãy click chuột vào đây !"},
        {"dest": "https://hust.edu.vn/vi/news/a.html", "atext": "Click here to remain logged", "etext": "You did not use the site, Click here to remain logged . Timeout: 60 second"},
        {"dest": "https://hust.edu.vn/vi/news/a.html", "atext": "xem thêm", "etext": "Xem thêm"},
        {"dest": "https://hust.edu.vn/vi/news/a.html", "atext": "chi tiết", "etext": "chi tiết"},
        {"dest": "https://hust.edu.vn/vi/news/a.html", "atext": "Xem sơ đồ website >>", "etext": "Xem sơ đồ website >>"},
        {"dest": "https://hust.edu.vn/en", "atext": "English", "etext": "English"},
        {"dest": "https://hust.edu.vn/vi", "atext": "Tiếng Việt", "etext": "Tiếng Việt"},
        {"dest": "https://mail.hust.edu.vn/", "atext": "Email", "etext": "Email"},
        {"dest": "https://e.hust.edu.vn/", "atext": "eHUST", "etext": "eHUST"},
        {
            "dest": "https://soict.hust.edu.vn/vi/dao-tao/chuong-trinh-ai.html?utm_source=fb#sec",
            "atext": "tại đây",
            "etext": "Xem thông tin Chương trình kỹ sư Trí tuệ nhân tạo tại đây",
        },
        {
            "dest": "https://hust.edu.vn/vi/news/hoc-bong-k68.html?fbclid=123",
            "atext": "Học bổng khuyến khích học tập K68",
            "etext": "Đại học Bách khoa Hà Nội thông báo Học bổng khuyến khích học tập K68 năm học 2026.",
        },
    ]

    cleaned = extract_clean_links_from_source(source_id, raw_olinks)
    assert len(cleaned) == 2
    by_url = {link.target_url: link for link in cleaned}
    assert set(by_url.keys()) == {
        "https://soict.hust.edu.vn/vi/dao-tao/chuong-trinh-ai.html",
        "https://hust.edu.vn/vi/news/hoc-bong-k68.html",
    }
    # Junk anchor cleared while preserving informative extended context
    assert by_url["https://soict.hust.edu.vn/vi/dao-tao/chuong-trinh-ai.html"].anchor_text == ""
    assert "Trí tuệ nhân tạo" in by_url["https://soict.hust.edu.vn/vi/dao-tao/chuong-trinh-ai.html"].extended_text

    # Small unit test (3 pages < min_source_docs=20): >5% frequency filter does NOT remove shared links
    small_links = [
        DocumentLinkRecord(
            source_doc_id=compute_doc_id(f"https://hust.edu.vn/p{i}.html"),
            target_doc_id=compute_doc_id("https://hust.edu.vn/tuyen-sinh"),
            target_url="https://hust.edu.vn/tuyen-sinh",
            anchor_text="Thông tin tuyển sinh 2026",
            extended_text="Thông tin tuyển sinh 2026 Đại học Bách khoa Hà Nội",
        )
        for i in range(3)
    ]
    assert len(filter_boilerplate_links(small_links, total_source_docs=3)) == 3
    # With explicit min_source_docs=3, it triggers and drops 3/3 (100% > 5%)
    assert len(filter_boilerplate_links(small_links, total_source_docs=3, min_source_docs=3)) == 0

    # Large dataset (25 pages >= 20): menu link on 20 pages (80% > 5%) removed, unique content link on 1 page (4% <= 5%) kept
    records = []
    for i in range(25):
        olinks: list[Any] = [
            None,
            {"dest": "https://hust.edu.vn/menu-dao-tao", "atext": "Đào tạo đại học", "etext": "Đào tạo đại học"},
            {"dest": f"https://sub{i}.hust.edu.vn/about", "atext": "Giới thiệu đơn vị", "etext": "Giới thiệu đơn vị"},
        ]
        if i == 0:
            olinks.append(
                {
                    "dest": "https://hust.edu.vn/vi/news/target-doc.html",
                    "atext": "Hội thảo Trí tuệ nhân tạo HUST",
                    "etext": "Chi tiết về Hội thảo Trí tuệ nhân tạo HUST năm 2026.",
                }
            )
        records.append(
            {
                "url": f"https://hust.edu.vn/vi/news/src-{i}.html",
                "title": f"Bài viết nguồn {i}",
                "content": f"Nội dung bài viết {i} của Đại học Bách khoa Hà Nội.",
                "olinks": olinks,
            }
        )
    records.append(
        {
            "url": "https://hust.edu.vn/vi/news/target-doc.html",
            "title": "Hội thảo khoa học",
            "content": "Chương trình hội thảo khoa học thường niên.",
            "olinks": [],
        }
    )

    json_file = tmp_path / "batch26.json"
    json_file.write_text(json.dumps(records, ensure_ascii=False), encoding="utf-8")

    docs, kept_links = load_and_prepare_json_with_links(json_file)
    assert len(kept_links) == 1
    assert kept_links[0].target_url == "https://hust.edu.vn/vi/news/target-doc.html"

    target_doc = next(d for d in docs if d.canonical_url == "https://hust.edu.vn/vi/news/target-doc.html")
    assert "Hội thảo Trí tuệ nhân tạo HUST" in target_doc.inlink_text_raw
    assert "Đào tạo đại học" not in target_doc.inlink_text_raw
    assert "Giới thiệu đơn vị" not in target_doc.inlink_text_raw

    # Check junk text helper directly
    for junk in (
        "vào đây",
        "tại đây",
        "xem thêm",
        "chi tiết",
        "click here",
        "Click here to remain logged",
        "Xem sơ đồ website >>",
        "English",
        "Tiếng Việt",
        "Email",
        "eHUST",
    ):
        assert is_junk_link_text(junk)


def test_ingest_json_three_part_structure_pyvi_and_db_roundtrip(tmp_path: Path) -> None:
    nfd_title = unicodedata.normalize("NFD", "ĐƯỜNG lối phát triển Đại học Bách khoa")
    records = [
        {
            "url": "https://hust.edu.vn/vi/news/source-1.html",
            "title": "Tin tổng hợp học bổng",
            "content": "Tin tổng hợp các chương trình hỗ trợ sinh viên.",
            "olinks": [
                {
                    "dest": "https://hust.edu.vn/vi/news/target-1.html?utm_source=web",
                    "atext": "Học bổng Đường Trần Đại Nghĩa",
                    "etext": "Thông tin xét Học bổng Đường Trần Đại Nghĩa dành cho sinh viên.",
                },
                {
                    "dest": "https://hust.edu.vn/vi/news/empty-body.html",
                    "atext": "Biểu mẫu đăng ký nội trú ký túc xá",
                    "etext": "Tải Biểu mẫu đăng ký nội trú ký túc xá Bách khoa.",
                },
            ],
        },
        {
            "url": "https://hust.edu.vn/vi/news/target-1.html",
            "title": nfd_title,
            "sapo": "Tóm tắt chương trình đào tạo và nghiên cứu.",
            "content": "Nội dung chính bài viết chỉ nói về cơ sở vật chất phòng thí nghiệm.",
            "olinks": [],
        },
        {
            "url": "https://hust.edu.vn/vi/news/empty-body.html",
            "title": "Biểu mẫu ký túc xá",
            "sapo": "",
            "content": "",
            "olinks": [],
        },
    ]
    json_path = tmp_path / "three_part.json"
    json_path.write_text(json.dumps(records, ensure_ascii=False), encoding="utf-8")

    docs, links = load_and_prepare_json_with_links(json_path)
    by_url = {d.canonical_url: d for d in docs}

    target = by_url["https://hust.edu.vn/vi/news/target-1.html"]
    # Part 1: Title (NFC -> lowercase -> PyVi + đ/Đ -> d/D)
    assert target.title_raw == unicodedata.normalize("NFC", nfd_title)
    assert "đường_lối" in target.title_segmented
    assert "duong_loi" in target.title_ascii
    # Part 2: Intro = sapo + inlink_text_raw
    assert "Tóm tắt chương trình đào tạo và nghiên cứu." in target.intro_raw
    assert "Học bổng Đường Trần Đại Nghĩa" in target.intro_raw
    assert "học_bổng" in target.intro_segmented
    assert "duong" in target.intro_ascii
    assert "đ" not in target.intro_ascii
    # Part 3: Content keeps clean body in content_raw, while content_segmented/ascii includes body + inlink
    assert target.content_raw == "Nội dung chính bài viết chỉ nói về cơ sở vật chất phòng thí nghiệm."
    assert "học_bổng" not in target.content_raw
    assert "thí_nghiệm" in target.content_segmented
    assert "học_bổng" in target.content_segmented
    assert "hoc_bong" in target.content_ascii
    assert "[Tiêu đề]" in target.structured_search_text
    assert "[Nội dung giới thiệu]" in target.structured_search_text
    assert "[Nội dung văn bản]" in target.structured_search_text

    # Empty body falls back to inlink_text_raw
    empty_doc = by_url["https://hust.edu.vn/vi/news/empty-body.html"]
    assert "Biểu mẫu đăng ký nội trú ký túc xá" in empty_doc.content_raw
    assert "ký_túc_xá" in empty_doc.content_segmented

    payload = target.to_batch_payload()
    assert len(payload) == 16
    assert payload["intro_raw"] == target.intro_raw
    assert payload["intro_segmented"] == target.intro_segmented
    assert payload["intro_ascii"] == target.intro_ascii

    # DB persistence & load_pending_documents_from_db roundtrip
    fake_db = _LegacyFakePostgresConnection()
    prev_connect = ingest_json.connect_db

    @contextmanager
    def _fake_connect(_dsn: str | None = None) -> Iterator[_LegacyFakePostgresConnection]:
        yield fake_db

    ingest_json.connect_db = _fake_connect
    try:
        assert upsert_documents_to_db(docs) == 3
        assert save_document_links_to_db(links, source_doc_ids=[d.doc_id for d in docs]) == 2
        # Re-saving links is idempotent
        assert save_document_links_to_db(links, source_doc_ids=[d.doc_id for d in docs]) == 2

        with fake_db.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM document_links")
            assert cur.fetchone()[0] == 2  # type: ignore[index]

        pending = load_pending_documents_from_db()
        pending_by_url = {d.canonical_url: d for d in pending}
        loaded_target = pending_by_url["https://hust.edu.vn/vi/news/target-1.html"]
        assert loaded_target.intro_raw == target.intro_raw
        assert loaded_target.intro_segmented == target.intro_segmented
        assert loaded_target.intro_ascii == target.intro_ascii
        assert loaded_target.inlink_text_raw == target.inlink_text_raw
        assert loaded_target.structured_search_text == target.structured_search_text
        assert loaded_target.content_segmented == target.content_segmented
    finally:
        ingest_json.connect_db = prev_connect

    # load_and_prepare_json preserves list[PreparedDocument] return type
    assert len(load_and_prepare_json(json_path)) == 3

    # NukeViet flat content header stripping for sapo derivation + inlink consensus deduplication
    nukeviet_content = (
        "Thủ tướng dự lễ khánh thành Nguyễn Thu Huệ 2024-10-03T10:04:05+07:00 "
        "https://hust.edu.vn/uploads/logo.png Thứ ba - 01/10/2024 16:48 "
        "Sáng nay, Thủ tướng dự Lễ Khánh thành Trung tâm Đổi mới sáng tạo. "
        "Chi tiết chương trình diễn ra suốt cả ngày."
    )
    sapo_nv = extract_sapo_from_content(nukeviet_content, "Thủ tướng dự lễ khánh thành")
    assert sapo_nv.startswith("Sáng nay, Thủ tướng dự Lễ Khánh thành")

    target_id = compute_doc_id("https://hust.edu.vn/vi/news/hb.html")
    agg = aggregate_inlink_texts(
        [
            DocumentLinkRecord(
                source_doc_id=compute_doc_id(f"https://hust.edu.vn/s{i}.html"),
                target_doc_id=target_id,
                target_url="https://hust.edu.vn/vi/news/hb.html",
                anchor_text="Học bổng Tài năng HUST",
                extended_text="Học bổng Tài năng HUST 2026",
            )
            for i in range(3)
        ]
        + [
            DocumentLinkRecord(
                source_doc_id=compute_doc_id("https://hust.edu.vn/other.html"),
                target_doc_id=target_id,
                target_url="https://hust.edu.vn/vi/news/hb.html",
                anchor_text="Học bổng Tài năng HUST",
                extended_text="",
            )
        ]
    )
    assert agg[target_id] == "Học bổng Tài năng HUST 2026"


def test_ingest_json_cli_db_only_persists_documents_and_links(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sample_json = tmp_path / "cli_sample.json"
    sample_json.write_text(
        json.dumps(
            [
                {
                    "url": "https://hust.edu.vn/vi/news/cli-src.html",
                    "title": "Nguồn CLI",
                    "content": "Nội dung nguồn CLI.",
                    "olinks": [
                        None,
                        {"dest": "javascript:void(0)", "atext": "JS", "etext": "JS"},
                        {
                            "dest": "https://hust.edu.vn/vi/news/cli-dst.html",
                            "atext": "Đích CLI Bách khoa",
                            "etext": "Xem thông tin Đích CLI Bách khoa.",
                        },
                    ],
                },
                {
                    "url": "https://hust.edu.vn/vi/news/cli-dst.html",
                    "title": "Đích CLI",
                    "content": "Nội dung đích CLI.",
                    "olinks": [],
                },
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    fake_db = _LegacyFakePostgresConnection()

    @contextmanager
    def _fake_connect(_dsn: str | None = None) -> Iterator[_LegacyFakePostgresConnection]:
        yield fake_db

    monkeypatch.setattr(ingest_json, "connect_db", _fake_connect)
    rc = ingest_json.main(["--input", str(sample_json), "--db-only"])
    assert rc == 0

    with fake_db.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM crawled_documents")
        assert cur.fetchone()[0] == 2  # type: ignore[index]
        cur.execute("SELECT COUNT(*) FROM document_links")
        assert cur.fetchone()[0] == 1  # type: ignore[index]


def test_spider_extract_html_excludes_nav_extracts_sapo_and_extended_context() -> None:
    html = """
    <html>
      <head>
        <title>Thông báo tuyển sinh Bách khoa</title>
        <meta name="description" content="Thông tin tổng quan về tuyển sinh đại học chính quy HUST 2026." />
      </head>
      <body>
        <header><a href="https://hust.edu.vn/vi/nav-header">Menu Header</a></header>
        <nav><a href="https://hust.edu.vn/vi/nav-menu">Menu Nav</a></nav>
        <div role="navigation"><a href="https://hust.edu.vn/vi/role-nav">Role Nav</a></div>
        <aside><a href="https://hust.edu.vn/vi/sidebar">Sidebar Link</a></aside>
        <main>
          <p>
            Sinh viên xem thông báo
            <a href="/vi/news/hoc-bong-tai-nang.html?utm_source=zalo#top">Học bổng tài năng</a>
            của Đại học Bách khoa Hà Nội năm 2026.
          </p>
          <div class="card">
            <h3>Kế hoạch nhập học K71</h3>
            <p><a href="https://sv-ctt.hust.edu.vn/#/nhap-hoc?utm_medium=web">Xem thêm</a></p>
          </div>
          <p><a href="https://external.example.org/out">Ngoài HUST</a></p>
          <p><a href="javascript:void(0)">JS Link</a></p>
          <p><a href="https://hust.edu.vn/vi/news/tuyen-sinh-2026.html">Self</a></p>
        </main>
        <footer><a href="https://hust.edu.vn/vi/footer-link">Menu Footer</a></footer>
      </body>
    </html>
    """
    base_url = "https://hust.edu.vn/vi/news/tuyen-sinh-2026.html"
    extracted = extract_html_content(html, base_url=base_url)

    assert extracted.sapo == "Thông tin tổng quan về tuyển sinh đại học chính quy HUST 2026."
    out_by_url = {link.url: link for link in extracted.outlinks}
    assert set(out_by_url.keys()) == {
        "https://hust.edu.vn/vi/news/hoc-bong-tai-nang.html",
        "https://sv-ctt.hust.edu.vn/#/nhap-hoc",
    }
    hb_link = out_by_url["https://hust.edu.vn/vi/news/hoc-bong-tai-nang.html"]
    assert hb_link.anchor_text == "Học bổng tài năng"
    assert "Sinh viên xem thông báo Học bổng tài năng của Đại học Bách khoa Hà Nội năm 2026." in hb_link.extended_text

    card_link = out_by_url["https://sv-ctt.hust.edu.vn/#/nhap-hoc"]
    assert card_link.anchor_text == "Xem thêm"
    assert "Kế hoạch nhập học K71" in card_link.extended_text

    # HustSpider.parse builds CrawledPagePayload with sapo and outlinks, and serializes roundtrip
    long_filler = "Nội dung chi tiết tuyển sinh đại học Bách khoa Hà Nội. " * 6
    spider = HustSpider(settings=CrawlerSettings())
    full_html = html.replace("</main>", f"<p>{long_filler}</p></main>").encode("utf-8")
    resp = HtmlResponse(url=base_url, status=200, body=full_html, encoding="utf-8", request=Request(base_url))
    items = list(spider.parse(resp))
    payload = items[0]
    assert isinstance(payload, CrawledPagePayload)
    assert payload.sapo == "Thông tin tổng quan về tuyển sinh đại học chính quy HUST 2026."
    assert len(payload.outlinks) == 2
    assert deserialize_crawl_item(serialize_crawl_item(payload)) == payload

    # Backward compatibility: legacy serialized dict without sapo/outlinks deserializes safely
    legacy_serialized = serialize_crawl_item(payload)
    legacy_serialized.pop("sapo", None)
    legacy_serialized.pop("outlinks", None)
    restored_legacy = deserialize_crawl_item(legacy_serialized)
    assert isinstance(restored_legacy, CrawledPagePayload)
    assert restored_legacy.sapo == ""
    assert restored_legacy.outlinks == ()


def test_crawl_sync_link_persistence_idempotency_and_inlink_enrichment() -> None:
    fake_db = _LegacyFakePostgresConnection()
    url_a = canonicalize_url("https://hust.edu.vn/vi/news/page-a.html")
    id_a = compute_doc_id(url_a)
    url_b = canonicalize_url("https://soict.hust.edu.vn/vi/news/page-b.html")
    id_b = compute_doc_id(url_b)

    # 1. Target B is crawled & SYNCED first (before Page A links to it)
    assert (
        upsert_crawled_document(
            doc_id=id_b,
            canonical_url=url_b,
            subdomain="soict.hust.edu.vn",
            doc_type="html",
            title_raw="Phòng thí nghiệm AI",
            content_raw="Giới thiệu cơ sở vật chất phòng thí nghiệm.",
            content_hash="b" * 64,
            sapo="Sapo gốc của trang B.",
            conn=fake_db,
        )
        == "UPSERTED"
    )
    with fake_db.cursor() as cur:
        cur.execute("UPDATE crawled_documents SET sync_status = 'SYNCED' WHERE doc_id = %s", (id_b,))

    # 2. Source A is crawled later with outlink to B + junk link -> enriches SYNCED target B and marks B PENDING_UPSERT
    links_a = [
        DocumentLinkPayload(
            target_url=url_b,
            target_doc_id=id_b,
            anchor_text="Nghiên cứu Trí tuệ nhân tạo HUST",
            extended_text="Tham khảo phòng Nghiên cứu Trí tuệ nhân tạo HUST tại Trường CNTT.",
        ),
        DocumentLinkPayload(
            target_url="https://hust.edu.vn/vi/news/ignored.html",
            target_doc_id=compute_doc_id("https://hust.edu.vn/vi/news/ignored.html"),
            anchor_text="xem thêm",
            extended_text="Xem thêm",
        ),
    ]
    assert (
        upsert_crawled_document(
            doc_id=id_a,
            canonical_url=url_a,
            subdomain="hust.edu.vn",
            doc_type="html",
            title_raw="Trang nguồn A",
            content_raw="Bài viết A giới thiệu các nhóm nghiên cứu.",
            content_hash="a" * 64,
            outlinks=links_a,
            conn=fake_db,
        )
        == "UPSERTED"
    )

    with fake_db.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM document_links WHERE source_doc_id = %s", (id_a,))
        assert cur.fetchone()[0] == 1  # type: ignore[index]
        cur.execute(
            """
            SELECT intro_raw, intro_segmented, inlink_text_raw,
                   structured_search_text, content_raw, content_segmented, sync_status
            FROM crawled_documents WHERE doc_id = %s
            """,
            (id_b,),
        )
        row_b = cur.fetchone()
    assert row_b is not None
    intro_raw_b, intro_seg_b, inlink_b, struct_b, content_raw_b, content_seg_b, status_b = row_b
    assert "Nghiên cứu Trí tuệ nhân tạo HUST" in inlink_b
    assert intro_raw_b.startswith("Sapo gốc của trang B. | ")
    assert "Nghiên cứu Trí tuệ nhân tạo HUST" in intro_raw_b
    assert "trí_tuệ" in intro_seg_b
    assert content_raw_b == "Giới thiệu cơ sở vật chất phòng thí nghiệm."
    assert "trí_tuệ" in content_seg_b
    assert "[Nội dung giới thiệu]" in struct_b
    assert status_b == "PENDING_UPSERT"

    # 3. Saving identical links again is idempotent and does NOT flip SYNCED status
    with fake_db.cursor() as cur:
        cur.execute("UPDATE crawled_documents SET sync_status = 'SYNCED' WHERE doc_id = %s", (id_b,))
    assert save_document_links(id_a, links_a, conn=fake_db) == 1
    with fake_db.cursor() as cur:
        cur.execute("SELECT sync_status FROM crawled_documents WHERE doc_id = %s", (id_b,))
        assert cur.fetchone()[0] == "SYNCED"  # type: ignore[index]

    # 4. Adding a manual link row in document_links and calling sync_all_pending enriches target during sync
    url_c = canonicalize_url("https://hust.edu.vn/vi/news/page-c.html")
    id_c = compute_doc_id(url_c)
    with fake_db.cursor() as cur:
        cur.execute(
            """
            INSERT INTO document_links (source_doc_id, target_doc_id, target_url, anchor_text, extended_text)
            VALUES (%s, %s, %s, %s, %s)
            """,
            (id_c, id_b, url_b, "Học bổng sau đại học", "Thông tin Học bổng sau đại học tại SoICT."),
        )

    sent_batches: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        sent_batches.extend(body["documents"])
        return httpx.Response(200, json={"indexed": len(body["documents"]), "failed": []})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        stats = sync_all_pending(
            search_service_base_url="http://search-mock:8080",
            internal_api_key="test-key",
            conn=fake_db,
            client=client,
        )

    assert stats["upserted"] == 2  # A and newly-enriched B!
    by_sent_id = {doc["doc_id"]: doc for doc in sent_batches}
    assert id_b in by_sent_id
    assert "Học bổng sau đại học" in by_sent_id[id_b]["intro_raw"]
    assert "học_bổng" in by_sent_id[id_b]["intro_segmented"]
    assert "hoc_bong" in by_sent_id[id_b]["intro_ascii"]

    # 5. Removing link via save_document_links([], ...) cleans B's removed anchor text
    save_document_links(id_a, [], conn=fake_db)
    refresh_inlinks_for_documents([id_b], conn=fake_db)
    with fake_db.cursor() as cur:
        cur.execute("SELECT inlink_text_raw, intro_raw FROM crawled_documents WHERE doc_id = %s", (id_b,))
        cleaned_inlink, cleaned_intro = cur.fetchone()  # type: ignore[misc]
    assert "Nghiên cứu Trí tuệ nhân tạo HUST" not in cleaned_inlink
    assert "Học bổng sau đại học" in cleaned_inlink
    assert cleaned_intro.startswith("Sapo gốc của trang B. | ")

    # 6. Target crawled AFTER source (pre-existing link in document_links) automatically gets enriched on upsert
    url_d = canonicalize_url("https://hust.edu.vn/vi/news/page-d-uncrawled.html")
    id_d = compute_doc_id(url_d)
    save_document_links(
        id_a,
        [
            DocumentLinkPayload(
                target_url=url_d,
                target_doc_id=id_d,
                anchor_text="Quy chế đào tạo đại học chính quy",
                extended_text="Cập nhật Quy chế đào tạo đại học chính quy Bách khoa.",
            )
        ],
        conn=fake_db,
    )
    assert (
        upsert_crawled_document(
            doc_id=id_d,
            canonical_url=url_d,
            subdomain="hust.edu.vn",
            doc_type="html",
            title_raw="Quy chế đào tạo",
            content_raw="Chi tiết văn bản quy chế.",
            content_hash="d" * 64,
            sapo="Tóm tắt quy chế.",
            conn=fake_db,
        )
        == "UPSERTED"
    )
    with fake_db.cursor() as cur:
        cur.execute(
            "SELECT inlink_text_raw, intro_raw, intro_segmented, content_segmented FROM crawled_documents WHERE doc_id = %s",
            (id_d,),
        )
        inlink_d, intro_d, intro_seg_d, content_seg_d = cur.fetchone()  # type: ignore[misc]
    assert "Quy chế đào tạo đại học chính quy" in inlink_d
    assert intro_d.startswith("Tóm tắt quy chế. | ")
    assert "quy_chế" in intro_seg_d
    assert "đại_học" in content_seg_d


def test_run_crawl_cycle_persists_outlinks_and_syncs_three_part_payload() -> None:
    fake_db = _LegacyFakePostgresConnection()
    url_src = canonicalize_url("https://hust.edu.vn/vi/news/cycle-src.html")
    id_src = compute_doc_id(url_src)
    url_dst = canonicalize_url("https://hust.edu.vn/vi/news/cycle-dst.html")
    id_dst = compute_doc_id(url_dst)

    def fake_runner(_settings: CrawlerSettings, **_kwargs: Any) -> tuple[list[Any], int]:
        return (
            [
                CrawledPagePayload(
                    doc_id=id_src,
                    canonical_url=url_src,
                    subdomain="hust.edu.vn",
                    doc_type="html",
                    title_raw="Bài nguồn",
                    content_raw="Giới thiệu chương trình liên kết.",
                    content_hash=hashlib.sha256(b"src").hexdigest(),
                    sapo="Sapo bài nguồn.",
                    outlinks=(
                        DocumentLinkPayload(
                            target_url=url_dst,
                            target_doc_id=id_dst,
                            anchor_text="Học bổng Trao đổi sinh viên Nhật Bản",
                            extended_text="Xem thông báo Học bổng Trao đổi sinh viên Nhật Bản năm 2026.",
                        ),
                    ),
                ),
                CrawledPagePayload(
                    doc_id=id_dst,
                    canonical_url=url_dst,
                    subdomain="hust.edu.vn",
                    doc_type="html",
                    title_raw="Trang đích",
                    content_raw="Nội dung chi tiết hồ sơ ứng tuyển.",
                    content_hash=hashlib.sha256(b"dst").hexdigest(),
                    sapo="Sapo trang đích.",
                    outlinks=(),
                ),
            ],
            2,
        )

    pushed_docs: list[dict[str, Any]] = []

    def search_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        pushed_docs.extend(body["documents"])
        return httpx.Response(200, json={"indexed": len(body["documents"]), "failed": []})

    with httpx.Client(transport=httpx.MockTransport(search_handler)) as search_http:
        summary = run_crawl_cycle(
            CrawlerSettings(),
            sync=True,
            conn=fake_db,
            search_client=search_http,
            spider_runner=fake_runner,
        )

    assert summary.status == "COMPLETED"
    assert summary.docs_upserted == 2
    pushed_by_id = {d["doc_id"]: d for d in pushed_docs}
    assert "Sapo trang đích." in pushed_by_id[id_dst]["intro_raw"]
    assert "Học bổng Trao đổi sinh viên Nhật Bản" in pushed_by_id[id_dst]["intro_raw"]
    assert "học_bổng" in pushed_by_id[id_dst]["intro_segmented"]
    assert "trao_đổi" in pushed_by_id[id_dst]["intro_segmented"]
    assert "trao_doi" in pushed_by_id[id_dst]["intro_ascii"]
    assert "nhat" in pushed_by_id[id_dst]["intro_ascii"]
