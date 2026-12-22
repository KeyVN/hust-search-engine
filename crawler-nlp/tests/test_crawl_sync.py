from __future__ import annotations

import json
import re
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Iterator

import httpx
import pytest

import crawler_nlp.crawl_sync as crawl_sync
import crawler_nlp.db as db_module
import crawler_nlp.ingest_json as ingest_json
from crawler_nlp.crawl_sync import (
    create_crawl_run,
    finish_crawl_run,
    load_known_url_states,
    load_pending_deletes_from_db,
    record_gone,
    record_not_modified,
    record_transient_failure,
    sync_all_pending,
    sync_pending_deletes_to_search_service,
    upsert_crawled_document,
)
from crawler_nlp.ingest_json import prepare_document, sync_documents_to_search_service, upsert_documents_to_db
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
    """SQLite-backed cursor emulating psycopg3 queries used by crawl_sync and ingest_json."""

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

    def _translate_sql(
        self,
        sql: str,
        params: Any = None,
    ) -> tuple[str, Any]:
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
            converted = {k: self._convert_param(v) for k, v in params.items()}
            return translated, converted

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
        return [
            self._decode_row(row)  # type: ignore[misc]
            for row in self._cursor.fetchall()
        ]


class FakePostgresConnection:
    """In-memory SQLite connection enforcing the 01-schema.sql table contracts."""

    def __init__(self) -> None:
        self._sqlite = sqlite3.connect(":memory:")
        self._clock = datetime(2026, 12, 9, 0, 0, 0, tzinfo=timezone.utc)
        self.commit_count = 0
        self.closed = False
        self._init_schema()

    def _next_now_iso(self) -> str:
        self._clock += timedelta(microseconds=1)
        return self._clock.isoformat()

    def _init_schema(self) -> None:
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

    def cursor(self) -> FakePostgresCursor:
        return FakePostgresCursor(self)

    def commit(self) -> None:
        self.commit_count += 1
        self._sqlite.commit()

    def rollback(self) -> None:
        self._sqlite.rollback()

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def fake_db() -> FakePostgresConnection:
    return FakePostgresConnection()


def _fetch_doc_row(conn: FakePostgresConnection, doc_id: str) -> dict[str, Any] | None:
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


def test_crawl_run_lifecycle_and_validation(fake_db: FakePostgresConnection) -> None:
    run_id = create_crawl_run(conn=fake_db)
    parsed_uuid = uuid.UUID(run_id)
    assert str(parsed_uuid) == run_id

    with fake_db.cursor() as cur:
        cur.execute(
            """
            SELECT status, started_at, finished_at,
                   pages_crawled, docs_upserted, docs_deleted, errors_count
            FROM crawl_runs
            WHERE run_id = %s
            """,
            (run_id,),
        )
        row = cur.fetchone()
    assert row is not None
    assert row[0] == "RUNNING"
    assert isinstance(row[1], datetime)
    assert row[2] is None
    assert row[3:] == (0, 0, 0, 0)

    finish_crawl_run(
        run_id,
        status="COMPLETED",
        pages_crawled=42,
        docs_upserted=15,
        docs_deleted=3,
        errors_count=1,
        conn=fake_db,
    )

    with fake_db.cursor() as cur:
        cur.execute(
            """
            SELECT status, finished_at,
                   pages_crawled, docs_upserted, docs_deleted, errors_count
            FROM crawl_runs
            WHERE run_id = %s
            """,
            (run_id,),
        )
        finished_row = cur.fetchone()
    assert finished_row is not None
    assert finished_row[0] == "COMPLETED"
    assert isinstance(finished_row[1], datetime)
    assert finished_row[2:] == (42, 15, 3, 1)

    with pytest.raises(ValueError):
        finish_crawl_run(
            run_id,
            status="RUNNING",
            pages_crawled=1,
            docs_upserted=0,
            docs_deleted=0,
            errors_count=0,
            conn=fake_db,
        )
    with pytest.raises(ValueError):
        finish_crawl_run(
            run_id,
            status="FAILED",
            pages_crawled=-1,
            docs_upserted=0,
            docs_deleted=0,
            errors_count=0,
            conn=fake_db,
        )


def test_upsert_unchanged_synced_skips_tokenization_and_preserves_status(
    fake_db: FakePostgresConnection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url = canonicalize_url("https://hust.edu.vn/vi/news/hoc-bong-2026.html")
    doc_id = compute_doc_id(url)
    t1 = datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 12, 2, 8, 0, tzinfo=timezone.utc)

    first_result = upsert_crawled_document(
        doc_id=doc_id,
        canonical_url=url,
        subdomain="hust.edu.vn",
        doc_type="html",
        title_raw="Thông báo học bổng",
        content_raw="Đại học Bách khoa Hà Nội xét học bổng sinh viên.",
        content_hash="a" * 64,
        etag='"v1"',
        last_modified="Mon, 01 Dec 2026 08:00:00 GMT",
        http_status=200,
        crawled_at=t1,
        conn=fake_db,
    )
    assert first_result == "UPSERTED"
    row_after_insert = _fetch_doc_row(fake_db, doc_id)
    assert row_after_insert is not None
    assert row_after_insert["sync_status"] == "PENDING_UPSERT"
    assert "học_bổng" in row_after_insert["content_segmented"]

    # Simulate already synced in Lucene + 1 prior transient failure before recovery
    with fake_db.cursor() as cur:
        cur.execute(
            """
            UPDATE crawled_documents
            SET sync_status = 'SYNCED', consecutive_failures = 1
            WHERE doc_id = %s
            """,
            (doc_id,),
        )

    def fail_if_tokenized(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("normalize_and_tokenize must not be called for UNCHANGED SYNCED doc")

    monkeypatch.setattr(crawl_sync, "normalize_and_tokenize", fail_if_tokenized)

    second_result = upsert_crawled_document(
        doc_id=doc_id,
        canonical_url=url,
        subdomain="hust.edu.vn",
        doc_type="html",
        title_raw="Thông báo học bổng",
        content_raw="Đại học Bách khoa Hà Nội xét học bổng sinh viên.",
        content_hash="a" * 64,
        etag='"v1-refreshed"',
        last_modified="Tue, 02 Dec 2026 08:00:00 GMT",
        http_status=200,
        crawled_at=t2,
        conn=fake_db,
    )
    assert second_result == "UNCHANGED"

    row_after_unchanged = _fetch_doc_row(fake_db, doc_id)
    assert row_after_unchanged is not None
    assert row_after_unchanged["sync_status"] == "SYNCED"
    assert row_after_unchanged["consecutive_failures"] == 0
    assert row_after_unchanged["etag"] == '"v1-refreshed"'
    assert row_after_unchanged["last_modified"] == "Tue, 02 Dec 2026 08:00:00 GMT"
    assert row_after_unchanged["crawled_at"] == t2


def test_upsert_requeues_when_hash_changes_or_status_not_synced(
    fake_db: FakePostgresConnection,
) -> None:
    url = canonicalize_url("https://soict.hust.edu.vn/quy-dinh.pdf")
    doc_id = compute_doc_id(url)

    assert (
        upsert_crawled_document(
            doc_id=doc_id,
            canonical_url=url,
            subdomain="soict.hust.edu.vn",
            doc_type="pdf",
            title_raw="Quy định đào tạo",
            content_raw="Quy định đào tạo đại học chính quy.",
            content_hash="1" * 64,
            is_scanned=True,
            published_at=datetime(2026, 11, 15, 0, 0, tzinfo=timezone.utc),
            conn=fake_db,
        )
        == "UPSERTED"
    )

    # Same hash while still PENDING_UPSERT (not SYNCED yet) -> UPSERTED
    assert (
        upsert_crawled_document(
            doc_id=doc_id,
            canonical_url=url,
            subdomain="soict.hust.edu.vn",
            doc_type="pdf",
            title_raw="Quy định đào tạo",
            content_raw="Quy định đào tạo đại học chính quy.",
            content_hash="1" * 64,
            is_scanned=True,
            conn=fake_db,
        )
        == "UPSERTED"
    )

    with fake_db.cursor() as cur:
        cur.execute("UPDATE crawled_documents SET sync_status = 'SYNCED' WHERE doc_id = %s", (doc_id,))

    # Content hash changed -> re-tokenize and set PENDING_UPSERT
    assert (
        upsert_crawled_document(
            doc_id=doc_id,
            canonical_url=url,
            subdomain="soict.hust.edu.vn",
            doc_type="pdf",
            title_raw="Quy định đào tạo mới",
            content_raw="Cập nhật quy chế tuyển sinh đại học.",
            content_hash="2" * 64,
            is_scanned=False,
            conn=fake_db,
        )
        == "UPSERTED"
    )
    row = _fetch_doc_row(fake_db, doc_id)
    assert row is not None
    assert row["sync_status"] == "PENDING_UPSERT"
    assert row["content_hash"] == "2" * 64
    assert row["is_scanned"] is False
    assert "tuyển_sinh" in row["content_segmented"]

    # Reviving a DELETED doc with 200 OK sets it back to PENDING_UPSERT
    with fake_db.cursor() as cur:
        cur.execute("UPDATE crawled_documents SET sync_status = 'DELETED' WHERE doc_id = %s", (doc_id,))
    assert (
        upsert_crawled_document(
            doc_id=doc_id,
            canonical_url=url,
            subdomain="soict.hust.edu.vn",
            doc_type="pdf",
            title_raw="Quy định đào tạo mới",
            content_raw="Cập nhật quy chế tuyển sinh đại học.",
            content_hash="2" * 64,
            conn=fake_db,
        )
        == "UPSERTED"
    )
    revived = _fetch_doc_row(fake_db, doc_id)
    assert revived is not None
    assert revived["sync_status"] == "PENDING_UPSERT"


def test_load_known_url_states_strips_char64_padding(fake_db: FakePostgresConnection) -> None:
    padded_id = "abc123".ljust(64)
    padded_hash = "deadbeef".ljust(64)
    with fake_db.cursor() as cur:
        cur.execute(
            """
            INSERT INTO crawled_documents (
                doc_id, canonical_url, subdomain, doc_type,
                title_raw, content_raw, content_segmented,
                etag, last_modified, content_hash, http_status,
                is_scanned, consecutive_failures, sync_status,
                crawled_at, updated_at
            ) VALUES (
                %s, %s, %s, 'html',
                'Title', 'Body', 'body',
                '"etag-1"', 'Wed, 02 Dec 2026 00:00:00 GMT', %s, 200,
                0, 2, 'SYNCED',
                NOW(), NOW()
            )
            """,
            (padded_id, "https://hust.edu.vn/short", "hust.edu.vn", padded_hash),
        )

    states = load_known_url_states(conn=fake_db)
    assert states == {
        "https://hust.edu.vn/short": {
            "doc_id": "abc123",
            "etag": '"etag-1"',
            "last_modified": "Wed, 02 Dec 2026 00:00:00 GMT",
            "content_hash": "deadbeef",
            "consecutive_failures": 2,
            "sync_status": "SYNCED",
        }
    }


def test_record_not_modified_resets_failures_without_changing_sync_status(
    fake_db: FakePostgresConnection,
) -> None:
    url1 = "https://hust.edu.vn/synced-304"
    id1 = compute_doc_id(url1)
    url2 = "https://hust.edu.vn/failed-304"
    id2 = compute_doc_id(url2)

    upsert_crawled_document(
        id1, url1, "hust.edu.vn", "html", "T1", "Nội dung 1", "h1" * 32,
        etag='"e1"', last_modified="Mon, 01 Dec 2026 00:00:00 GMT", conn=fake_db
    )
    upsert_crawled_document(
        id2, url2, "hust.edu.vn", "html", "T2", "Nội dung 2", "h2" * 32,
        etag='"e2"', last_modified="Mon, 01 Dec 2026 00:00:00 GMT", conn=fake_db
    )
    with fake_db.cursor() as cur:
        cur.execute(
            "UPDATE crawled_documents SET sync_status = 'SYNCED', consecutive_failures = 2 WHERE doc_id = %s",
            (id1,),
        )
        cur.execute(
            "UPDATE crawled_documents SET sync_status = 'FAILED', consecutive_failures = 1 WHERE doc_id = %s",
            (id2,),
        )

    t304 = datetime(2026, 12, 5, 10, 30, tzinfo=timezone.utc)
    record_not_modified(id1, crawled_at=t304, conn=fake_db)
    record_not_modified(id2, etag='"e2-new"', crawled_at=t304, conn=fake_db)

    r1 = _fetch_doc_row(fake_db, id1)
    r2 = _fetch_doc_row(fake_db, id2)
    assert r1 is not None and r2 is not None

    assert r1["sync_status"] == "SYNCED"
    assert r1["consecutive_failures"] == 0
    assert r1["http_status"] == 304
    assert r1["etag"] == '"e1"'
    assert r1["last_modified"] == "Mon, 01 Dec 2026 00:00:00 GMT"
    assert r1["crawled_at"] == t304

    assert r2["sync_status"] == "FAILED"
    assert r2["consecutive_failures"] == 0
    assert r2["http_status"] == 304
    assert r2["etag"] == '"e2-new"'


def test_record_gone_marks_existing_non_deleted_as_pending_delete(
    fake_db: FakePostgresConnection,
) -> None:
    missing_id = compute_doc_id("https://hust.edu.vn/never-seen")
    assert record_gone(missing_id, http_status=404, conn=fake_db) is False
    assert _fetch_doc_row(fake_db, missing_id) is None

    url_404 = "https://hust.edu.vn/gone-404"
    id_404 = compute_doc_id(url_404)
    url_410 = "https://hust.edu.vn/gone-410"
    id_410 = compute_doc_id(url_410)
    upsert_crawled_document(
        id_404, url_404, "hust.edu.vn", "html", "T", "Body", "c" * 64, conn=fake_db
    )
    upsert_crawled_document(
        id_410, url_410, "hust.edu.vn", "html", "T", "Body", "d" * 64, conn=fake_db
    )
    with fake_db.cursor() as cur:
        cur.execute("UPDATE crawled_documents SET sync_status = 'SYNCED' WHERE doc_id = %s", (id_404,))
        cur.execute("UPDATE crawled_documents SET sync_status = 'DELETED' WHERE doc_id = %s", (id_410,))

    assert record_gone(id_404, http_status=404, conn=fake_db) is True
    row_404 = _fetch_doc_row(fake_db, id_404)
    assert row_404 is not None
    assert row_404["sync_status"] == "PENDING_DELETE"
    assert row_404["http_status"] == 404

    # Already DELETED record returns False and remains DELETED
    assert record_gone(id_410, http_status=410, conn=fake_db) is False
    row_410 = _fetch_doc_row(fake_db, id_410)
    assert row_410 is not None
    assert row_410["sync_status"] == "DELETED"

    # Non-deleted PENDING_UPSERT record transitions on 410 as well
    url_410_live = "https://hust.edu.vn/gone-410-live"
    id_410_live = compute_doc_id(url_410_live)
    upsert_crawled_document(
        id_410_live, url_410_live, "hust.edu.vn", "html", "T", "Body", "e" * 64, conn=fake_db
    )
    assert record_gone(id_410_live, http_status=410, conn=fake_db) is True
    row_live = _fetch_doc_row(fake_db, id_410_live)
    assert row_live is not None
    assert row_live["sync_status"] == "PENDING_DELETE"
    assert row_live["http_status"] == 410


def test_transient_failures_delete_only_on_third_consecutive_failure(
    fake_db: FakePostgresConnection,
) -> None:
    unknown_id = compute_doc_id("https://hust.edu.vn/unknown")
    assert record_transient_failure(unknown_id, http_status=503, conn=fake_db) == (0, False)

    url = "https://hust.edu.vn/flaky"
    doc_id = compute_doc_id(url)
    upsert_crawled_document(
        doc_id, url, "hust.edu.vn", "html", "Flaky", "Nội dung ổn định", "f" * 64, conn=fake_db
    )
    with fake_db.cursor() as cur:
        cur.execute("UPDATE crawled_documents SET sync_status = 'SYNCED' WHERE doc_id = %s", (doc_id,))

    # 1st failure (503) -> consecutive_failures = 1, still SYNCED
    assert record_transient_failure(doc_id, http_status=503, conn=fake_db) == (1, False)
    r1 = _fetch_doc_row(fake_db, doc_id)
    assert r1 is not None and r1["sync_status"] == "SYNCED" and r1["http_status"] == 503

    # 2nd failure (timeout -> http_status=None) -> consecutive_failures = 2, still SYNCED
    assert record_transient_failure(doc_id, http_status=None, conn=fake_db) == (2, False)
    r2 = _fetch_doc_row(fake_db, doc_id)
    assert r2 is not None and r2["sync_status"] == "SYNCED" and r2["consecutive_failures"] == 2

    # A 304 resets the failure streak back to 0
    record_not_modified(doc_id, conn=fake_db)
    assert record_transient_failure(doc_id, http_status=502, conn=fake_db) == (1, False)
    assert record_transient_failure(doc_id, http_status=504, conn=fake_db) == (2, False)

    # 3rd consecutive failure -> transitions to PENDING_DELETE
    assert record_transient_failure(doc_id, http_status=500, conn=fake_db) == (3, True)
    r3 = _fetch_doc_row(fake_db, doc_id)
    assert r3 is not None
    assert r3["sync_status"] == "PENDING_DELETE"
    assert r3["consecutive_failures"] == 3
    assert r3["http_status"] == 500

    # Once DELETED, transient failures must not move it back to PENDING_DELETE
    with fake_db.cursor() as cur:
        cur.execute("UPDATE crawled_documents SET sync_status = 'DELETED' WHERE doc_id = %s", (doc_id,))
    assert record_transient_failure(doc_id, http_status=500, conn=fake_db) == (3, False)
    r4 = _fetch_doc_row(fake_db, doc_id)
    assert r4 is not None and r4["sync_status"] == "DELETED"


def test_sync_all_pending_handles_batching_partial_upsert_failures_and_delete_retries(
    fake_db: FakePostgresConnection,
) -> None:
    # Seed 5 pre-existing SYNCED docs (simulating the 1,543 already-ingested articles)
    existing_docs = [
        prepare_document(
            {
                "url": f"https://hust.edu.vn/vi/news/existing-{i}.html",
                "title": f"Bài cũ {i}",
                "content": f"Nội dung bài viết đã lập chỉ mục số {i}.",
            }
        )
        for i in range(5)
    ]
    pre_docs = [d for d in existing_docs if d is not None]

    @contextmanager
    def _fake_connect(_dsn: str | None = None) -> Iterator[FakePostgresConnection]:
        yield fake_db

    # Use ingest_json directly via monkeypatched connect_db? Better: test ingest_json seed with conn bridge
    prev_ingest_connect = ingest_json.connect_db
    ingest_json.connect_db = _fake_connect
    try:
        upsert_documents_to_db(pre_docs)
        with httpx.Client(
            transport=httpx.MockTransport(
                lambda _req: httpx.Response(200, json={"indexed": len(pre_docs), "failed": []})
            )
        ) as ok_client:
            seed_stats = sync_documents_to_search_service(
                pre_docs,
                search_service_base_url="http://search-service:8080",
                internal_api_key="test-key",
                update_db=True,
                client=ok_client,
            )
        assert seed_stats == {"synced": 5, "failed": 0, "batches": 1}
    finally:
        ingest_json.connect_db = prev_ingest_connect

    # Add 103 new PENDING_UPSERT docs (> MAX_BATCH_SIZE=100 to test batch splitting)
    new_ids: list[str] = []
    for i in range(103):
        url = canonicalize_url(f"https://hust.edu.vn/vi/news/new-{i}.html")
        doc_id = compute_doc_id(url)
        new_ids.append(doc_id)
        upsert_crawled_document(
            doc_id=doc_id,
            canonical_url=url,
            subdomain=extract_subdomain(url),
            doc_type="html",
            title_raw=f"Thông báo mới {i}",
            content_raw=f"Sinh viên Bách khoa theo dõi thông báo {i}.",
            content_hash=f"{i:064x}",
            conn=fake_db,
        )

    # Mark 2 of the 5 existing docs as PENDING_DELETE (404 & 3x 503); leave the other 3 untouched
    deleted_404_id = pre_docs[0].doc_id
    deleted_503_id = pre_docs[1].doc_id
    untouched_ids = [d.doc_id for d in pre_docs[2:]]
    assert record_gone(deleted_404_id, http_status=404, conn=fake_db) is True
    for _ in range(3):
        record_transient_failure(deleted_503_id, http_status=503, conn=fake_db)

    partial_fail_id = new_ids[10]
    recorded_calls: list[tuple[str, str, dict[str, str], dict[str, Any]]] = []
    upsert_partial_should_fail = True
    delete_should_fail = True

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        recorded_calls.append((request.method, str(request.url), dict(request.headers), body))
        if request.method == "POST":
            doc_ids = [item["doc_id"] for item in body["documents"]]
            if upsert_partial_should_fail and partial_fail_id in doc_ids:
                return httpx.Response(
                    200,
                    json={
                        "indexed": len(doc_ids) - 1,
                        "failed": [{"doc_id": partial_fail_id, "reason": "simulated error"}],
                    },
                )
            return httpx.Response(200, json={"indexed": len(doc_ids), "failed": []})

        if request.method == "DELETE":
            if delete_should_fail:
                return httpx.Response(500, json={"error": "search-service unavailable"})
            return httpx.Response(200, json={"deleted": len(body["doc_ids"])})

        return httpx.Response(405)

    with httpx.Client(transport=httpx.MockTransport(handler)) as mock_client:
        stats1 = sync_all_pending(
            search_service_base_url="http://search-service:8080",
            internal_api_key="secret-internal-key",
            conn=fake_db,
            client=mock_client,
        )

    assert stats1 == {
        "upserted": 102,
        "upsert_failed": 1,
        "deleted": 0,
        "delete_failed": 2,
    }

    # Check batching (100 + 3 for POST, 2 for DELETE) and headers
    post_calls = [c for c in recorded_calls if c[0] == "POST"]
    delete_calls = [c for c in recorded_calls if c[0] == "DELETE"]
    assert [len(c[3]["documents"]) for c in post_calls] == [100, 3]
    assert [len(c[3]["doc_ids"]) for c in delete_calls] == [2]
    for _method, url, headers, _body in recorded_calls:
        assert url == "http://search-service:8080/internal/documents/batch"
        assert headers["x-internal-api-key"] == "secret-internal-key"

    # Partial failure -> failed doc is FAILED, others SYNCED
    failed_row = _fetch_doc_row(fake_db, partial_fail_id)
    ok_row = _fetch_doc_row(fake_db, new_ids[0])
    assert failed_row is not None and failed_row["sync_status"] == "FAILED"
    assert ok_row is not None and ok_row["sync_status"] == "SYNCED"

    # Failed DELETE must stay PENDING_DELETE (never FAILED / PENDING_UPSERT)
    for del_id in (deleted_404_id, deleted_503_id):
        del_row = _fetch_doc_row(fake_db, del_id)
        assert del_row is not None and del_row["sync_status"] == "PENDING_DELETE"

    # Untouched pre-existing docs MUST remain SYNCED
    for keep_id in untouched_ids:
        keep_row = _fetch_doc_row(fake_db, keep_id)
        assert keep_row is not None and keep_row["sync_status"] == "SYNCED"

    # Cycle 2: search-service recovers -> retries FAILED upsert + PENDING_DELETE
    upsert_partial_should_fail = False
    delete_should_fail = False
    recorded_calls.clear()
    with httpx.Client(transport=httpx.MockTransport(handler)) as mock_client:
        stats2 = sync_all_pending(
            search_service_base_url="http://search-service:8080",
            internal_api_key="secret-internal-key",
            conn=fake_db,
            client=mock_client,
        )

    assert stats2 == {
        "upserted": 1,
        "upsert_failed": 0,
        "deleted": 2,
        "delete_failed": 0,
    }
    retried_row = _fetch_doc_row(fake_db, partial_fail_id)
    assert retried_row is not None and retried_row["sync_status"] == "SYNCED"
    for del_id in (deleted_404_id, deleted_503_id):
        del_row = _fetch_doc_row(fake_db, del_id)
        assert del_row is not None and del_row["sync_status"] == "DELETED"
    for keep_id in untouched_ids:
        keep_row = _fetch_doc_row(fake_db, keep_id)
        assert keep_row is not None and keep_row["sync_status"] == "SYNCED"


def test_sync_pending_deletes_chunks_over_100_and_handles_timeouts(
    fake_db: FakePostgresConnection,
) -> None:
    doc_ids: list[str] = []
    for i in range(150):
        url = f"https://hust.edu.vn/vi/news/del-{i}.html"
        doc_id = compute_doc_id(url)
        doc_ids.append(doc_id)
        upsert_crawled_document(
            doc_id, url, "hust.edu.vn", "html", f"Del {i}", f"Body {i}", f"{i:064x}", conn=fake_db
        )
        assert record_gone(doc_id, http_status=404, conn=fake_db) is True

    loaded_ids = load_pending_deletes_from_db(conn=fake_db)
    assert loaded_ids == doc_ids

    # Timeout on batch 1, 200 OK on batch 2 (partial batch recovery)
    call_idx = 0
    seen_batches: list[list[str]] = []

    def timeout_then_ok(request: httpx.Request) -> httpx.Response:
        nonlocal call_idx
        call_idx += 1
        payload = json.loads(request.content.decode("utf-8"))
        seen_batches.append(payload["doc_ids"])
        if call_idx == 1:
            raise httpx.ReadTimeout("timed out waiting for search-service", request=request)
        return httpx.Response(200, json={"deleted": len(payload["doc_ids"])})

    with httpx.Client(transport=httpx.MockTransport(timeout_then_ok)) as mock_client:
        stats = sync_pending_deletes_to_search_service(
            loaded_ids,
            search_service_base_url="http://search-service:8080",
            internal_api_key="key-123",
            batch_size=100,
            update_db=True,
            conn=fake_db,
            client=mock_client,
        )

    assert [len(b) for b in seen_batches] == [100, 50]
    assert stats == {"deleted": 50, "failed": 100, "batches": 2}
    assert len(load_pending_deletes_from_db(conn=fake_db)) == 100
    assert _fetch_doc_row(fake_db, doc_ids[0])["sync_status"] == "PENDING_DELETE"  # type: ignore[index]
    assert _fetch_doc_row(fake_db, doc_ids[100])["sync_status"] == "DELETED"  # type: ignore[index]

    with pytest.raises(ValueError):
        sync_pending_deletes_to_search_service(
            doc_ids[:1],
            search_service_base_url="http://search-service:8080",
            internal_api_key="key-123",
            batch_size=101,
            conn=fake_db,
        )


def test_connect_db_dsn_compatibility_and_commit_behavior(
    fake_db: FakePostgresConnection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed_dsns: list[str | None] = []

    @contextmanager
    def fake_connect_db(dsn: str | None = None) -> Iterator[FakePostgresConnection]:
        observed_dsns.append(dsn)
        yield fake_db

    monkeypatch.setattr(db_module, "connect_db", fake_connect_db)

    test_dsn = "postgresql://hust_search:pass@localhost:5432/hust_search"
    run_id = create_crawl_run(dsn=test_dsn)
    url = canonicalize_url("https://hust.edu.vn/vi/news/dsn-check.html")
    doc_id = compute_doc_id(url)
    assert (
        upsert_crawled_document(
            doc_id,
            url,
            "hust.edu.vn",
            "html",
            "Kiểm tra DSN",
            "Nội dung kiểm tra kết nối PostgreSQL.",
            "9" * 64,
            dsn=test_dsn,
        )
        == "UPSERTED"
    )

    with httpx.Client(
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(200, json={"indexed": 1, "failed": []})
        )
    ) as mock_client:
        stats = sync_all_pending(
            search_service_base_url="http://search-service:8080",
            internal_api_key="secret",
            dsn=test_dsn,
            client=mock_client,
        )

    assert stats == {"upserted": 1, "upsert_failed": 0, "deleted": 0, "delete_failed": 0}
    finish_crawl_run(
        run_id,
        status="COMPLETED",
        pages_crawled=1,
        docs_upserted=1,
        docs_deleted=0,
        errors_count=0,
        dsn=test_dsn,
    )

    assert observed_dsns
    assert all(dsn == test_dsn for dsn in observed_dsns)
    assert fake_db.commit_count >= 4
    row = _fetch_doc_row(fake_db, doc_id)
    assert row is not None and row["sync_status"] == "SYNCED"


def test_conn_factory_support(fake_db: FakePostgresConnection) -> None:
    @contextmanager
    def factory() -> Iterator[FakePostgresConnection]:
        yield fake_db

    run_id = create_crawl_run(conn_factory=factory)
    url = canonicalize_url("https://hust.edu.vn/vi/news/factory-check.html")
    doc_id = compute_doc_id(url)
    upsert_crawled_document(
        doc_id,
        url,
        "hust.edu.vn",
        "txt",
        "Factory",
        "Kiểm tra conn_factory",
        "8" * 64,
        conn_factory=factory,
    )
    with httpx.Client(
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(200, json={"indexed": 1, "failed": []})
        )
    ) as mock_client:
        stats = sync_all_pending(
            search_service_base_url="http://search-service:8080",
            internal_api_key="secret",
            conn_factory=factory,
            client=mock_client,
        )
    assert stats == {"upserted": 1, "upsert_failed": 0, "deleted": 0, "delete_failed": 0}
    finish_crawl_run(
        run_id,
        status="COMPLETED",
        pages_crawled=1,
        docs_upserted=1,
        docs_deleted=0,
        errors_count=0,
        conn_factory=factory,
    )
    assert _fetch_doc_row(fake_db, doc_id)["sync_status"] == "SYNCED"  # type: ignore[index]


def test_sync_all_pending_noop_and_edge_validations(
    fake_db: FakePostgresConnection,
) -> None:
    def fail_if_called(_request: httpx.Request) -> httpx.Response:
        raise AssertionError("No HTTP request expected when nothing is pending")

    with httpx.Client(transport=httpx.MockTransport(fail_if_called)) as mock_client:
        stats = sync_all_pending(
            search_service_base_url="http://search-service:8080",
            internal_api_key="secret",
            conn=fake_db,
            client=mock_client,
        )
    assert stats == {
        "upserted": 0,
        "upsert_failed": 0,
        "deleted": 0,
        "delete_failed": 0,
    }

    with pytest.raises(ValueError):
        upsert_crawled_document(
            "d" * 64,
            "https://hust.edu.vn/file.exe",
            "hust.edu.vn",
            "exe",
            "Bad",
            "Bad",
            "e" * 64,
            conn=fake_db,
        )

    with pytest.raises(ValueError):
        record_transient_failure("d" * 64, failure_threshold=0, conn=fake_db)

    # Verify update_db=False and 401 unauthorized keep PENDING_DELETE intact
    url = "https://hust.edu.vn/vi/news/auth-del.html"
    doc_id = compute_doc_id(url)
    upsert_crawled_document(
        doc_id, url, "hust.edu.vn", "html", "T", "Body", "c" * 64, conn=fake_db
    )
    assert record_gone(doc_id, http_status=404, conn=fake_db) is True

    with httpx.Client(
        transport=httpx.MockTransport(lambda _req: httpx.Response(200, json={"deleted": 1}))
    ) as ok_client:
        dry_stats = sync_pending_deletes_to_search_service(
            [doc_id],
            search_service_base_url="http://search-service:8080",
            internal_api_key="secret",
            update_db=False,
            conn=fake_db,
            client=ok_client,
        )
    assert dry_stats == {"deleted": 1, "failed": 0, "batches": 1}
    assert _fetch_doc_row(fake_db, doc_id)["sync_status"] == "PENDING_DELETE"  # type: ignore[index]

    with httpx.Client(
        transport=httpx.MockTransport(lambda _req: httpx.Response(401, json={"error": "Unauthorized"}))
    ) as unauth_client:
        unauth_stats = sync_pending_deletes_to_search_service(
            [doc_id],
            search_service_base_url="http://search-service:8080",
            internal_api_key="wrong-key",
            update_db=True,
            conn=fake_db,
            client=unauth_client,
        )
    assert unauth_stats == {"deleted": 0, "failed": 1, "batches": 1}
    assert _fetch_doc_row(fake_db, doc_id)["sync_status"] == "PENDING_DELETE"  # type: ignore[index]


@pytest.mark.parametrize("status_code", [301, 404, 429, 500])
def test_upsert_crawled_document_skips_non_2xx_status(
    fake_db: FakePostgresConnection,
    status_code: int,
) -> None:
    url = f"https://hust.edu.vn/vi/news/status-{status_code}.html"
    doc_id = compute_doc_id(url)

    result = upsert_crawled_document(
        doc_id=doc_id,
        canonical_url=url,
        subdomain="hust.edu.vn",
        doc_type="html",
        title_raw=f"HTTP {status_code}",
        content_raw="Nội dung lỗi HTTP không được lưu.",
        content_hash="f" * 64,
        http_status=status_code,
        conn=fake_db,
    )

    assert result == "SKIPPED_NON_2XX"
    assert _fetch_doc_row(fake_db, doc_id) is None
