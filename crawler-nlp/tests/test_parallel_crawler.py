from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
import time
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest

import crawler_nlp.parallel_crawler as parallel_crawler
from crawler_nlp.config import CrawlerSettings
from crawler_nlp.crawl_models import (
    AttachmentDownloadPayload,
    CrawledPagePayload,
    CrawlStatusEvent,
    DocumentLinkPayload,
    serialize_crawl_item,
)
from crawler_nlp.crawl_sync import upsert_crawled_document
from crawler_nlp.parallel_crawler import (
    FrontierItem,
    ParallelCrawlSummary,
    SpiderStreamResult,
    run_parallel_crawl,
)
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


class _StrictFakePostgresCursor:
    """SQLite-backed cursor mimicking psycopg3 and asserting serialized conn access."""

    def __init__(self, conn: ThreadSafeCheckingFakePostgresConnection) -> None:
        self._conn = conn
        conn._enter_access()
        self._cursor = conn._sqlite.cursor()

    def __enter__(self) -> _StrictFakePostgresCursor:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        try:
            self._cursor.close()
        finally:
            self._conn._exit_access()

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

    def execute(self, sql: str, params: Any = None) -> _StrictFakePostgresCursor:
        translated_sql, converted_params = self._translate_sql(sql, params)
        self._cursor.execute(translated_sql, converted_params)
        return self

    def executemany(self, sql: str, seq_of_params: Sequence[Any]) -> _StrictFakePostgresCursor:
        for params in seq_of_params:
            self.execute(sql, params)
        return self

    def fetchone(self) -> tuple[Any, ...] | None:
        return self._decode_row(self._cursor.fetchone())

    def fetchall(self) -> list[tuple[Any, ...]]:
        return [self._decode_row(row) for row in self._cursor.fetchall()]  # type: ignore[misc]


class ThreadSafeCheckingFakePostgresConnection:
    """In-memory SQLite fake Postgres connection that catches unsynchronized concurrent access."""

    def __init__(self) -> None:
        self._sqlite = sqlite3.connect(":memory:", check_same_thread=False)
        self._clock = datetime(2026, 12, 9, 0, 0, 0, tzinfo=timezone.utc)
        self._guard_lock = threading.Lock()
        self._active_owner: int | None = None
        self._depth = 0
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

    def _enter_access(self) -> None:
        tid = threading.get_ident()
        with self._guard_lock:
            if self._active_owner is not None and self._active_owner != tid:
                raise AssertionError(
                    f"Unsynchronized concurrent access to shared conn: owner={self._active_owner}, caller={tid}"
                )
            self._active_owner = tid
            self._depth += 1

    def _exit_access(self) -> None:
        with self._guard_lock:
            self._depth -= 1
            if self._depth <= 0:
                self._depth = 0
                self._active_owner = None

    def _next_now_iso(self) -> str:
        self._clock += timedelta(microseconds=1)
        return self._clock.isoformat()

    def cursor(self) -> _StrictFakePostgresCursor:
        return _StrictFakePostgresCursor(self)

    def commit(self) -> None:
        self.commit_count += 1
        self._sqlite.commit()

    def close(self) -> None:
        return None


class InMemoryFrontier:
    """Thread-safe in-memory frontier simulator matching crawler_nlp.frontier semantics."""

    def __init__(self, initial_urls: Sequence[str] = ()) -> None:
        self._lock = threading.Lock()
        self.items: dict[str, dict[str, Any]] = {}
        self.reclaim_calls = 0
        self.release_calls: list[str] = []
        self.mark_done_calls: list[tuple[list[str], str | None]] = []
        self.mark_failed_calls: list[tuple[list[str], str | None]] = []
        self.mark_skipped_calls: list[tuple[list[str], str | None]] = []
        self.seed_calls: list[tuple[list[str], str]] = []
        self.seed(initial_urls, discovery_source="seed")

    def seed(self, urls: Sequence[str], *, discovery_source: str = "seed") -> int:
        inserted = 0
        with self._lock:
            for raw_url in urls:
                canon = canonicalize_url(raw_url)
                doc_id = compute_doc_id(canon)
                if doc_id in self.items:
                    continue
                self.items[doc_id] = {
                    "item": FrontierItem(
                        doc_id=doc_id,
                        canonical_url=canon,
                        subdomain=extract_subdomain(canon),
                        depth=0,
                        priority=0,
                        discovery_source=discovery_source,
                        retry_count=0,
                    ),
                    "status": "PENDING",
                    "leased_by": None,
                    "expired": False,
                    "last_error": None,
                    "retry_count": 0,
                }
                inserted += 1
            self.seed_calls.append((list(urls), discovery_source))
        return inserted

    def add_expired_lease(self, raw_url: str, *, worker_id: str = "dead-worker") -> str:
        canon = canonicalize_url(raw_url)
        doc_id = compute_doc_id(canon)
        with self._lock:
            self.items[doc_id] = {
                "item": FrontierItem(
                    doc_id=doc_id,
                    canonical_url=canon,
                    subdomain=extract_subdomain(canon),
                    depth=0,
                    priority=5,
                    discovery_source="seed",
                    retry_count=0,
                ),
                "status": "LEASED",
                "leased_by": worker_id,
                "expired": True,
                "last_error": None,
                "retry_count": 0,
            }
        return doc_id

    def reclaim_expired(self) -> int:
        reclaimed = 0
        with self._lock:
            self.reclaim_calls += 1
            for entry in self.items.values():
                if entry["status"] == "LEASED" and entry["expired"]:
                    entry["status"] = "PENDING"
                    entry["leased_by"] = None
                    entry["expired"] = False
                    entry["retry_count"] += 1
                    reclaimed += 1
        return reclaimed

    def lease_batch(
        self,
        worker_id: str,
        *,
        batch_size: int = 100,
        lease_seconds: int = 600,
        max_pages_per_subdomain: int = 500,
        prefer_distinct_subdomains: bool = True,
    ) -> list[FrontierItem]:
        del lease_seconds, max_pages_per_subdomain
        with self._lock:
            active_leased_subs = {
                entry["item"].subdomain
                for entry in self.items.values()
                if entry["status"] == "LEASED"
            }
            pending = [
                entry for entry in self.items.values() if entry["status"] == "PENDING"
            ]
            if not pending:
                return []

            chosen: list[FrontierItem] = []
            if prefer_distinct_subdomains:
                free_subs: list[str] = []
                for entry in pending:
                    sub = entry["item"].subdomain
                    if sub not in active_leased_subs and sub not in free_subs:
                        free_subs.append(sub)
                ordered_subs = free_subs + [
                    s
                    for s in dict.fromkeys(e["item"].subdomain for e in pending)
                    if s not in free_subs
                ]
                for target_sub in ordered_subs:
                    for entry in pending:
                        if len(chosen) >= batch_size:
                            break
                        if entry["status"] == "PENDING" and entry["item"].subdomain == target_sub:
                            entry["status"] = "LEASED"
                            entry["leased_by"] = worker_id
                            chosen.append(entry["item"])
                    if len(chosen) >= batch_size:
                        break
                return chosen

            for entry in pending[:batch_size]:
                entry["status"] = "LEASED"
                entry["leased_by"] = worker_id
                chosen.append(entry["item"])
            return chosen

    def mark_done(self, doc_ids: Sequence[str], *, worker_id: str | None = None) -> int:
        updated = 0
        with self._lock:
            for doc_id in doc_ids:
                if doc_id in self.items:
                    self.items[doc_id]["status"] = "DONE"
                    self.items[doc_id]["leased_by"] = None
                    updated += 1
            self.mark_done_calls.append((list(doc_ids), worker_id))
        return updated

    def mark_failed(
        self,
        doc_ids: Sequence[str],
        *,
        error: str | None = None,
        max_retries: int = 3,
    ) -> int:
        del max_retries
        updated = 0
        with self._lock:
            for doc_id in doc_ids:
                if doc_id in self.items:
                    self.items[doc_id]["status"] = "FAILED"
                    self.items[doc_id]["leased_by"] = None
                    self.items[doc_id]["last_error"] = error
                    self.items[doc_id]["retry_count"] += 1
                    updated += 1
            self.mark_failed_calls.append((list(doc_ids), error))
        return updated

    def mark_skipped(self, doc_ids: Sequence[str], *, reason: str | None = None) -> int:
        updated = 0
        with self._lock:
            for doc_id in doc_ids:
                if doc_id in self.items:
                    self.items[doc_id]["status"] = "SKIPPED"
                    self.items[doc_id]["leased_by"] = None
                    self.items[doc_id]["last_error"] = reason
                    updated += 1
            self.mark_skipped_calls.append((list(doc_ids), reason))
        return updated

    def release_leases(self, worker_id: str) -> int:
        released = 0
        with self._lock:
            self.release_calls.append(worker_id)
            for entry in self.items.values():
                if entry["status"] == "LEASED" and entry["leased_by"] == worker_id:
                    entry["status"] = "PENDING"
                    entry["leased_by"] = None
                    released += 1
        return released


def _write_stream_result(
    output_dir: Path,
    entries: Sequence[dict[str, Any]],
    *,
    pages_crawled: int,
) -> SpiderStreamResult:
    output_dir.mkdir(parents=True, exist_ok=True)
    spool_dir = output_dir / "spool"
    spool_dir.mkdir(parents=True, exist_ok=True)
    jsonl_path = output_dir / "items.jsonl"
    with jsonl_path.open("w", encoding="utf-8") as fh:
        for entry in entries:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return SpiderStreamResult(
        jsonl_path=jsonl_path,
        spool_dir=spool_dir,
        pages_crawled=pages_crawled,
        items_count=len(entries),
    )


def _make_html_page(
    url: str,
    *,
    title: str,
    content: str,
    outlinks: Sequence[DocumentLinkPayload] = (),
    crawled_at: datetime | None = None,
) -> CrawledPagePayload:
    canon = canonicalize_url(url)
    return CrawledPagePayload(
        doc_id=compute_doc_id(canon),
        canonical_url=canon,
        subdomain=extract_subdomain(canon),
        doc_type="html",
        title_raw=title,
        content_raw=content,
        content_hash=hashlib.sha256(f"{title}\n{content}".encode("utf-8")).hexdigest(),
        http_status=200,
        crawled_at=crawled_at or datetime(2026, 12, 9, 2, 0, tzinfo=timezone.utc),
        sapo="Tóm tắt ngắn bài viết HUST.",
        outlinks=tuple(outlinks),
    )


def _fetch_doc(conn: ThreadSafeCheckingFakePostgresConnection, doc_id: str) -> dict[str, Any] | None:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT doc_id, canonical_url, subdomain, doc_type, title_raw,
                   content_raw, sync_status, http_status, consecutive_failures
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
        "sync_status",
        "http_status",
        "consecutive_failures",
    )
    return dict(zip(keys, row))


def _fetch_crawl_run(conn: ThreadSafeCheckingFakePostgresConnection, run_id: str) -> dict[str, Any]:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT run_id, status, pages_crawled, docs_upserted, docs_deleted, errors_count
            FROM crawl_runs
            WHERE run_id = %s
            """,
            (run_id,),
        )
        row = cur.fetchone()
    assert row is not None
    return {
        "run_id": row[0],
        "status": row[1],
        "pages_crawled": row[2],
        "docs_upserted": row[3],
        "docs_deleted": row[4],
        "errors_count": row[5],
    }


def _build_mock_search_client(recorded_batches: list[dict[str, Any]]) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        recorded_batches.append({"method": request.method, "path": request.url.path, "body": body})
        if request.method == "POST":
            docs = body.get("documents", [])
            return httpx.Response(200, json={"upserted": len(docs), "failed": 0})
        if request.method == "DELETE":
            doc_ids = body.get("doc_ids", [])
            return httpx.Response(200, json={"deleted": len(doc_ids), "failed": 0})
        return httpx.Response(404)

    return httpx.Client(transport=httpx.MockTransport(handler))


def test_parallel_workers_run_concurrently_with_subdomain_isolation() -> None:
    fake_db = ThreadSafeCheckingFakePostgresConnection()
    frontier = InMemoryFrontier(
        [
            "https://hust.edu.vn/tin-tuc/1",
            "https://hust.edu.vn/tin-tuc/1b",
            "https://soict.hust.edu.vn/dao-tao/2",
            "https://soict.hust.edu.vn/dao-tao/2b",
            "https://ts.hust.edu.vn/tuyen-sinh/3",
            "https://ts.hust.edu.vn/tuyen-sinh/3b",
        ]
    )

    barrier = threading.Barrier(3, timeout=3.0)
    worker_lock = threading.Lock()
    worker_batches: list[tuple[str, list[str], int, Path]] = []

    def fake_stream_runner(
        worker_settings: CrawlerSettings,
        *,
        output_dir: Path,
        seeds: Sequence[str],
        **_: Any,
    ) -> SpiderStreamResult:
        # Proves all 3 workers execute simultaneously in separate temp dirs.
        barrier.wait()
        subdomains = [extract_subdomain(s) for s in seeds]
        with worker_lock:
            worker_batches.append(
                (threading.current_thread().name, subdomains, worker_settings.max_pages, output_dir)
            )
        entries = [
            serialize_crawl_item(
                _make_html_page(
                    seed,
                    title=f"Tiêu đề {extract_subdomain(seed)}",
                    content=f"Nội dung đào tạo sinh viên Đại học Bách khoa Hà Nội tại {seed}.",
                )
            )
            for seed in seeds
        ]
        return _write_stream_result(output_dir, entries, pages_crawled=len(seeds))

    settings = CrawlerSettings(max_pages=5000)
    summary = run_parallel_crawl(
        settings,
        workers=3,
        waves=1,
        wave_size=6,
        sync=False,
        conn=fake_db,
        spider_stream_runner=fake_stream_runner,
        lease_fn=frontier.lease_batch,
        mark_done_fn=frontier.mark_done,
        mark_failed_fn=frontier.mark_failed,
        mark_skipped_fn=frontier.mark_skipped,
        reclaim_fn=frontier.reclaim_expired,
        release_fn=frontier.release_leases,
        seed_urls_fn=frontier.seed,
    )

    assert isinstance(summary, ParallelCrawlSummary)
    assert summary.status == "COMPLETED"
    assert summary.waves_completed == 1
    assert summary.workers == 3
    assert summary.pages_crawled == 6
    assert summary.items_seen == 6
    assert summary.html_upserted == 6
    assert summary.errors_count == 0
    assert summary.doc_type_counts == {"html": 6}

    assert len(worker_batches) == 3
    observed_subdomains = {tuple(subs) for _, subs, _, _ in worker_batches}
    assert observed_subdomains == {
        ("hust.edu.vn", "hust.edu.vn"),
        ("soict.hust.edu.vn", "soict.hust.edu.vn"),
        ("ts.hust.edu.vn", "ts.hust.edu.vn"),
    }
    for _, subs, max_pages, out_dir in worker_batches:
        assert max_pages == len(subs) * 4
        assert not out_dir.exists()

    assert all(entry["status"] == "DONE" for entry in frontier.items.values())
    assert frontier.reclaim_calls == 1
    run_row = _fetch_crawl_run(fake_db, summary.run_id)
    assert run_row["status"] == "COMPLETED"
    assert run_row["pages_crawled"] == 6


def test_parallel_tika_pool_extracts_concurrently_and_deletes_spool_files() -> None:
    fake_db = ThreadSafeCheckingFakePostgresConnection()
    urls = [
        "https://hust.edu.vn/files/thong_bao_1.pdf",
        "https://soict.hust.edu.vn/files/ke_hoach_2.pdf",
        "https://ts.hust.edu.vn/files/de_an_3.docx",
        "https://ctt.hust.edu.vn/files/huong_dan_4.pdf",
    ]
    broken_url = canonicalize_url("https://ctt.hust.edu.vn/files/huong_dan_4.pdf")
    frontier = InMemoryFrontier(urls)

    spool_paths_seen: list[Path] = []
    spool_lock = threading.Lock()
    tika_barrier = threading.Barrier(4, timeout=3.0)
    tika_threads_seen: set[int] = set()
    tika_created_clients: list[TikaClient] = []

    def fake_stream_runner(
        worker_settings: CrawlerSettings,
        *,
        output_dir: Path,
        seeds: Sequence[str],
        **_: Any,
    ) -> SpiderStreamResult:
        del worker_settings
        spool_dir = output_dir / "spool"
        spool_dir.mkdir(parents=True, exist_ok=True)
        entries: list[dict[str, Any]] = []
        for seed in seeds:
            canon = canonicalize_url(seed)
            doc_id = compute_doc_id(canon)
            doc_type = "docx" if canon.endswith(".docx") else "pdf"
            spool_path = spool_dir / f"{doc_id}.{doc_type}"
            spool_path.write_bytes(f"RAW_BYTES_FOR_{canon}".encode("utf-8"))
            with spool_lock:
                spool_paths_seen.append(spool_path)
            entries.append(
                {
                    "kind": "attachment_spool",
                    "doc_id": doc_id,
                    "canonical_url": canon,
                    "subdomain": extract_subdomain(canon),
                    "doc_type": doc_type,
                    "filename": spool_path.name,
                    "anchor_text": f"Tài liệu {doc_id[:6]}",
                    "spool_path": str(spool_path),
                    "http_status": 200,
                }
            )
        return _write_stream_result(output_dir, entries, pages_crawled=len(seeds))

    def tika_transport(request: httpx.Request) -> httpx.Response:
        # Proves all 4 attachments enter Tika concurrently when tika_concurrency=4.
        with spool_lock:
            tika_threads_seen.add(threading.get_ident())
        tika_barrier.wait()
        body_text = request.content.decode("utf-8", errors="replace")
        if broken_url in body_text:
            return httpx.Response(500, text="Tika server failure")
        return httpx.Response(
            200,
            json=[
                {
                    "dc:title": "Quyết định tuyển sinh Bách khoa",
                    "X-TIKA:content": (
                        "Nội dung văn bản tuyển sinh Đại học Bách khoa Hà Nội "
                        "với đầy đủ quy định và hướng dẫn cho thí sinh năm học mới."
                    ),
                    "xmpTPg:NPages": "2",
                }
            ],
        )

    def tika_factory() -> TikaClient:
        client = TikaClient(
            base_url="http://tika:9998",
            client=httpx.Client(transport=httpx.MockTransport(tika_transport)),
        )
        with spool_lock:
            tika_created_clients.append(client)
        return client

    summary = run_parallel_crawl(
        CrawlerSettings(max_pages=50),
        workers=2,
        waves=1,
        wave_size=4,
        tika_concurrency=4,
        sync=False,
        conn=fake_db,
        tika_client_factory=tika_factory,
        spider_stream_runner=fake_stream_runner,
        lease_fn=frontier.lease_batch,
        mark_done_fn=frontier.mark_done,
        mark_failed_fn=frontier.mark_failed,
        mark_skipped_fn=frontier.mark_skipped,
        reclaim_fn=frontier.reclaim_expired,
        release_fn=frontier.release_leases,
        seed_urls_fn=frontier.seed,
    )

    assert summary.status == "COMPLETED"
    assert summary.attachment_upserted == 3
    assert summary.errors_count == 1
    assert summary.doc_type_counts == {"pdf": 2, "docx": 1}
    assert len(tika_threads_seen) >= 2
    assert len(tika_created_clients) == 4
    assert len(spool_paths_seen) == 4
    # All spool files (including the failed one) must be deleted in finally.
    assert all(not p.exists() for p in spool_paths_seen)

    broken_id = compute_doc_id(broken_url)
    assert frontier.items[broken_id]["status"] == "FAILED"
    for ok_url in urls[:3]:
        ok_id = compute_doc_id(canonicalize_url(ok_url))
        assert frontier.items[ok_id]["status"] == "DONE"
        doc_row = _fetch_doc(fake_db, ok_id)
        assert doc_row is not None
        assert doc_row["sync_status"] == "PENDING_UPSERT"


def test_continuous_waves_seed_outlinks_filter_traps_and_sync_per_wave(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_db = ThreadSafeCheckingFakePostgresConnection()
    seed_url = "https://hust.edu.vn/vi/news/wave1-seed"
    child_url = "https://soict.hust.edu.vn/vi/news/wave2-child"
    trap_url = "https://hust.edu.vn/calendar/2099/12"
    external_url = "https://external.example.com/ignored"
    media_url = "https://hust.edu.vn/assets/banner.png"

    monkeypatch.setattr(
        parallel_crawler,
        "is_crawler_trap",
        lambda url: "/calendar/" in url,
    )

    frontier = InMemoryFrontier([seed_url])
    search_batches: list[dict[str, Any]] = []
    search_client = _build_mock_search_client(search_batches)
    sync_wave_snapshots: list[int] = []
    orig_sync = parallel_crawler.sync_all_pending

    def tracking_sync(**kwargs: Any) -> dict[str, int]:
        res = orig_sync(**kwargs)
        sync_wave_snapshots.append(res["upserted"])
        return res

    def fake_stream_runner(
        worker_settings: CrawlerSettings,
        *,
        output_dir: Path,
        seeds: Sequence[str],
        **_: Any,
    ) -> SpiderStreamResult:
        del worker_settings
        entries: list[dict[str, Any]] = []
        for s in seeds:
            canon = canonicalize_url(s)
            if canon == canonicalize_url(seed_url):
                outlinks = [
                    DocumentLinkPayload(
                        target_url=canonicalize_url(child_url),
                        target_doc_id=compute_doc_id(canonicalize_url(child_url)),
                        anchor_text="Thông báo tiếp theo",
                    ),
                    DocumentLinkPayload(
                        target_url=canonicalize_url(trap_url),
                        target_doc_id=compute_doc_id(canonicalize_url(trap_url)),
                        anchor_text="Bẫy lịch",
                    ),
                    DocumentLinkPayload(
                        target_url=external_url,
                        target_doc_id=compute_doc_id(external_url),
                        anchor_text="Ngoài HUST",
                    ),
                    DocumentLinkPayload(
                        target_url=media_url,
                        target_doc_id=compute_doc_id(media_url),
                        anchor_text="Ảnh banner",
                    ),
                ]
                entries.append(
                    serialize_crawl_item(
                        _make_html_page(
                            canon,
                            title="Trang hạt giống đợt 1",
                            content="Bài viết đợt một chứa liên kết tới bài viết đợt hai.",
                            outlinks=outlinks,
                        )
                    )
                )
            else:
                entries.append(
                    serialize_crawl_item(
                        _make_html_page(
                            canon,
                            title="Trang con đợt 2",
                            content="Bài viết đợt hai được thu thập tự động từ outlink.",
                        )
                    )
                )
        return _write_stream_result(output_dir, entries, pages_crawled=len(seeds))

    try:
        summary = run_parallel_crawl(
            CrawlerSettings(max_pages=50),
            workers=2,
            waves=1,  # Ignored when continuous=True; stops when frontier drains
            wave_size=2,
            continuous=True,
            sync=True,
            conn=fake_db,
            search_client=search_client,
            spider_stream_runner=fake_stream_runner,
            lease_fn=frontier.lease_batch,
            mark_done_fn=frontier.mark_done,
            mark_failed_fn=frontier.mark_failed,
            mark_skipped_fn=frontier.mark_skipped,
            reclaim_fn=frontier.reclaim_expired,
            release_fn=frontier.release_leases,
            seed_urls_fn=frontier.seed,
            sync_fn=tracking_sync,
        )
    finally:
        search_client.close()

    assert summary.status == "COMPLETED"
    assert summary.waves_completed == 2
    assert summary.html_upserted == 2
    assert summary.new_urls_seeded == 1
    assert summary.docs_upserted == 2
    assert sync_wave_snapshots == [1, 1]
    assert len(search_batches) == 2

    child_id = compute_doc_id(canonicalize_url(child_url))
    trap_id = compute_doc_id(canonicalize_url(trap_url))
    assert child_id in frontier.items
    assert frontier.items[child_id]["status"] == "DONE"
    assert trap_id not in frontier.items
    assert _fetch_doc(fake_db, child_id)["sync_status"] == "SYNCED"


def test_frontier_status_events_and_expired_reclaim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_db = ThreadSafeCheckingFakePostgresConnection()

    # Seed pre-existing SYNCED docs for 304 and 404 updates.
    url_304 = canonicalize_url("https://hust.edu.vn/vi/existing-304")
    id_304 = compute_doc_id(url_304)
    upsert_crawled_document(
        doc_id=id_304,
        canonical_url=url_304,
        subdomain="hust.edu.vn",
        doc_type="html",
        title_raw="Ổn định 304",
        content_raw="Nội dung không thay đổi trên máy chủ HUST.",
        content_hash=hashlib.sha256(b"304").hexdigest(),
        etag='"v1"',
        conn=fake_db,
    )
    url_404 = canonicalize_url("https://hust.edu.vn/vi/removed-404")
    id_404 = compute_doc_id(url_404)
    upsert_crawled_document(
        doc_id=id_404,
        canonical_url=url_404,
        subdomain="hust.edu.vn",
        doc_type="html",
        title_raw="Trang bị xóa",
        content_raw="Trang này sẽ trả về 404 trong đợt crawl mới.",
        content_hash=hashlib.sha256(b"404").hexdigest(),
        conn=fake_db,
    )
    with fake_db.cursor() as cur:
        cur.execute("UPDATE crawled_documents SET sync_status = 'SYNCED'")

    url_503 = canonicalize_url("https://hust.edu.vn/vi/flaky-503")
    id_503 = compute_doc_id(url_503)
    url_missing = canonicalize_url("https://hust.edu.vn/vi/dropped-by-spider")
    id_missing = compute_doc_id(url_missing)
    url_trap = canonicalize_url("https://hust.edu.vn/trap-in-frontier")
    id_trap = compute_doc_id(url_trap)
    url_reclaimed = canonicalize_url("https://ts.hust.edu.vn/reclaimed-after-expiry")

    monkeypatch.setattr(
        parallel_crawler,
        "is_crawler_trap",
        lambda u: "trap-in-frontier" in u,
    )

    frontier = InMemoryFrontier([url_304, url_404, url_503, url_missing, url_trap])
    id_reclaimed = frontier.add_expired_lease(url_reclaimed, worker_id="crashed-old-worker")

    def fake_stream_runner(
        worker_settings: CrawlerSettings,
        *,
        output_dir: Path,
        seeds: Sequence[str],
        **_: Any,
    ) -> SpiderStreamResult:
        del worker_settings
        canon_seeds = {canonicalize_url(s) for s in seeds}
        entries: list[dict[str, Any]] = []
        if url_304 in canon_seeds:
            entries.append(
                serialize_crawl_item(
                    CrawlStatusEvent(
                        doc_id=id_304,
                        canonical_url=url_304,
                        http_status=304,
                        etag='"v2"',
                        event_type="not_modified",
                    )
                )
            )
        if url_404 in canon_seeds:
            entries.append(
                serialize_crawl_item(
                    CrawlStatusEvent(
                        doc_id=id_404,
                        canonical_url=url_404,
                        http_status=404,
                        event_type="gone",
                    )
                )
            )
        if url_503 in canon_seeds:
            entries.append(
                serialize_crawl_item(
                    CrawlStatusEvent(
                        doc_id=id_503,
                        canonical_url=url_503,
                        http_status=503,
                        event_type="transient_failure",
                    )
                )
            )
        if canonicalize_url(url_reclaimed) in canon_seeds:
            entries.append(
                serialize_crawl_item(
                    _make_html_page(
                        url_reclaimed,
                        title="Trang được thu hồi lease",
                        content="Đã thu hồi từ worker chết trước đó và crawl thành công.",
                    )
                )
            )
        # url_missing is intentionally omitted from spider output -> marked FAILED.
        return _write_stream_result(output_dir, entries, pages_crawled=len(entries))

    search_batches: list[dict[str, Any]] = []
    search_client = _build_mock_search_client(search_batches)
    try:
        summary = run_parallel_crawl(
            CrawlerSettings(max_pages=100),
            workers=2,
            waves=1,
            wave_size=12,
            sync=True,
            conn=fake_db,
            search_client=search_client,
            spider_stream_runner=fake_stream_runner,
            lease_fn=frontier.lease_batch,
            mark_done_fn=frontier.mark_done,
            mark_failed_fn=frontier.mark_failed,
            mark_skipped_fn=frontier.mark_skipped,
            reclaim_fn=frontier.reclaim_expired,
            release_fn=frontier.release_leases,
            seed_urls_fn=frontier.seed,
        )
    finally:
        search_client.close()

    assert summary.status == "COMPLETED"
    assert summary.unchanged_skipped == 1
    assert summary.gone_marked == 1
    assert summary.transient_failures == 1
    assert summary.html_upserted == 1
    assert summary.docs_deleted == 1
    assert summary.docs_upserted == 1
    assert summary.errors_count == 1

    assert frontier.items[id_304]["status"] == "DONE"
    assert frontier.items[id_404]["status"] == "DONE"
    assert frontier.items[id_reclaimed]["status"] == "DONE"
    assert frontier.items[id_503]["status"] == "FAILED"
    assert frontier.items[id_missing]["status"] == "FAILED"
    assert frontier.items[id_missing]["last_error"] == "not_collected_by_spider"
    assert frontier.items[id_trap]["status"] == "SKIPPED"
    assert _fetch_doc(fake_db, id_404)["sync_status"] == "DELETED"


def test_worker_crash_releases_leases_and_preserves_healthy_workers() -> None:
    fake_db = ThreadSafeCheckingFakePostgresConnection()
    healthy_urls = [
        "https://hust.edu.vn/vi/healthy-1",
        "https://hust.edu.vn/vi/healthy-2",
    ]
    crash_urls = [
        "https://soict.hust.edu.vn/vi/crash-1",
        "https://soict.hust.edu.vn/vi/crash-2",
    ]
    frontier = InMemoryFrontier(healthy_urls + crash_urls)

    def fake_stream_runner(
        worker_settings: CrawlerSettings,
        *,
        output_dir: Path,
        seeds: Sequence[str],
        **_: Any,
    ) -> SpiderStreamResult:
        del worker_settings
        if any("soict.hust.edu.vn" in s for s in seeds):
            raise RuntimeError("Simulated spider worker crash")
        entries = [
            serialize_crawl_item(
                _make_html_page(
                    s,
                    title=f"Trang khỏe mạnh {s}",
                    content=f"Nội dung hợp lệ từ worker khỏe mạnh cho {s}.",
                )
            )
            for s in seeds
        ]
        return _write_stream_result(output_dir, entries, pages_crawled=len(seeds))

    summary = run_parallel_crawl(
        CrawlerSettings(max_pages=100),
        workers=2,
        waves=1,
        wave_size=4,
        sync=False,
        conn=fake_db,
        spider_stream_runner=fake_stream_runner,
        lease_fn=frontier.lease_batch,
        mark_done_fn=frontier.mark_done,
        mark_failed_fn=frontier.mark_failed,
        mark_skipped_fn=frontier.mark_skipped,
        reclaim_fn=frontier.reclaim_expired,
        release_fn=frontier.release_leases,
        seed_urls_fn=frontier.seed,
    )

    assert summary.status == "COMPLETED"
    assert summary.html_upserted == 2
    assert summary.errors_count == 1
    assert len(frontier.release_calls) == 1

    for url in healthy_urls:
        doc_id = compute_doc_id(canonicalize_url(url))
        assert frontier.items[doc_id]["status"] == "DONE"
        assert _fetch_doc(fake_db, doc_id) is not None

    for url in crash_urls:
        doc_id = compute_doc_id(canonicalize_url(url))
        assert frontier.items[doc_id]["status"] == "PENDING"
        assert frontier.items[doc_id]["leased_by"] is None


def test_collect_runner_fallback_max_pages_cap_and_fatal_failure_marks_failed() -> None:
    fake_db = ThreadSafeCheckingFakePostgresConnection()
    frontier = InMemoryFrontier(
        [
            "https://hust.edu.vn/page-a",
            "https://soict.hust.edu.vn/page-b",
            "https://ts.hust.edu.vn/page-c",
        ]
    )

    def collect_runner(
        worker_settings: CrawlerSettings,
        *,
        seeds: Sequence[str],
        **_: Any,
    ) -> tuple[list[Any], int]:
        assert worker_settings.max_pages >= 1
        items = [
            _make_html_page(
                s,
                title=f"Collect {s}",
                content=f"Nội dung thu thập qua chế độ fallback run_spider_collect cho {s}.",
            )
            for s in seeds
        ]
        return items, len(items)

    # Global max_pages=1 stops after wave 1 even with continuous=True and wave_size=1.
    summary = run_parallel_crawl(
        CrawlerSettings(max_pages=1),
        workers=1,
        wave_size=1,
        continuous=True,
        sync=False,
        max_pages_per_worker=2,
        conn=fake_db,
        spider_runner=collect_runner,
        lease_fn=frontier.lease_batch,
        mark_done_fn=frontier.mark_done,
        mark_failed_fn=frontier.mark_failed,
        mark_skipped_fn=frontier.mark_skipped,
        reclaim_fn=frontier.reclaim_expired,
        release_fn=frontier.release_leases,
        seed_urls_fn=frontier.seed,
    )
    assert summary.status == "COMPLETED"
    assert summary.waves_completed == 1
    assert summary.pages_crawled == 1

    # Fatal failure during sync marks crawl_runs.status = 'FAILED' and re-raises.
    def broken_sync(**_: Any) -> dict[str, int]:
        raise RuntimeError("search-service unreachable")

    with pytest.raises(RuntimeError, match="search-service unreachable"):
        run_parallel_crawl(
            CrawlerSettings(max_pages=10),
            workers=1,
            waves=1,
            wave_size=1,
            sync=True,
            conn=fake_db,
            spider_runner=collect_runner,
            lease_fn=frontier.lease_batch,
            mark_done_fn=frontier.mark_done,
            mark_failed_fn=frontier.mark_failed,
            sync_fn=broken_sync,
        )

    with fake_db.cursor() as cur:
        cur.execute("SELECT status FROM crawl_runs ORDER BY started_at DESC LIMIT 1")
        row = cur.fetchone()
    assert row is not None
    assert row[0] == "FAILED"


def test_run_parallel_crawl_empty_frontier_and_validation_errors() -> None:
    fake_db = ThreadSafeCheckingFakePostgresConnection()
    empty_frontier = InMemoryFrontier()

    summary = run_parallel_crawl(
        CrawlerSettings(),
        workers=2,
        continuous=True,
        sync=True,
        conn=fake_db,
        lease_fn=empty_frontier.lease_batch,
        reclaim_fn=empty_frontier.reclaim_expired,
    )
    assert summary.status == "COMPLETED"
    assert summary.waves_completed == 0
    assert summary.pages_crawled == 0

    with pytest.raises(ValueError, match="workers"):
        run_parallel_crawl(CrawlerSettings(), workers=0, conn=fake_db, lease_fn=empty_frontier.lease_batch)
    with pytest.raises(ValueError, match="tika_concurrency"):
        run_parallel_crawl(
            CrawlerSettings(), tika_concurrency=0, conn=fake_db, lease_fn=empty_frontier.lease_batch
        )
    with pytest.raises(ValueError, match="wave_size"):
        run_parallel_crawl(
            CrawlerSettings(), wave_size=0, conn=fake_db, lease_fn=empty_frontier.lease_batch
        )
    with pytest.raises(ValueError, match="waves"):
        run_parallel_crawl(
            CrawlerSettings(), waves=0, continuous=False, conn=fake_db, lease_fn=empty_frontier.lease_batch
        )


def test_settings_scale_attrs_conn_factory_and_borrowed_tika_client(tmp_path: Path) -> None:
    db_file = tmp_path / "parallel_test.sqlite"
    seed_conn = sqlite3.connect(str(db_file), timeout=30.0)
    seed_conn.executescript(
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
    seed_conn.commit()
    seed_conn.close()

    class _FileBackedFakeConn:
        def __init__(self, path: Path) -> None:
            self._sqlite = sqlite3.connect(str(path), timeout=30.0, check_same_thread=False)
            self._clock = datetime(2026, 12, 9, 4, 0, 0, tzinfo=timezone.utc)

        def _next_now_iso(self) -> str:
            self._clock += timedelta(microseconds=1)
            return self._clock.isoformat()

        def __enter__(self) -> _FileBackedFakeConn:
            return self

        def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
            self._sqlite.close()

        def cursor(self) -> _StrictFakePostgresCursor:
            return _StrictFakePostgresCursor(self)  # type: ignore[arg-type]

        def commit(self) -> None:
            self._sqlite.commit()

        def _enter_access(self) -> None:
            return None

        def _exit_access(self) -> None:
            return None

    opened_conns = 0

    def conn_factory() -> _FileBackedFakeConn:
        nonlocal opened_conns
        opened_conns += 1
        return _FileBackedFakeConn(db_file)

    from dataclasses import dataclass

    @dataclass(frozen=True, slots=True)
    class _ExtendedCrawlerSettings(CrawlerSettings):
        crawl_workers: int = 2
        tika_concurrency: int = 3
        wave_size: int = 120
        max_pages_per_subdomain: int = 250

    seen_lease_kwargs: list[dict[str, Any]] = []
    frontier = InMemoryFrontier(["https://hust.edu.vn/files/thong_bao_scale.pdf"])

    def recording_lease(
        worker_id: str,
        *,
        batch_size: int = 100,
        lease_seconds: int = 600,
        max_pages_per_subdomain: int = 500,
        prefer_distinct_subdomains: bool = True,
    ) -> list[FrontierItem]:
        seen_lease_kwargs.append(
            {
                "batch_size": batch_size,
                "lease_seconds": lease_seconds,
                "max_pages_per_subdomain": max_pages_per_subdomain,
                "prefer_distinct_subdomains": prefer_distinct_subdomains,
            }
        )
        return frontier.lease_batch(
            worker_id,
            batch_size=batch_size,
            lease_seconds=lease_seconds,
            max_pages_per_subdomain=max_pages_per_subdomain,
            prefer_distinct_subdomains=prefer_distinct_subdomains,
        )

    spool_file = tmp_path / "borrowed_spool.pdf"
    spool_file.write_bytes(b"%PDF-1.4 test")

    def fake_stream_runner(
        worker_settings: Any,
        *,
        output_dir: Path,
        seeds: Sequence[str],
        **_: Any,
    ) -> SpiderStreamResult:
        del worker_settings
        entries = []
        for s in seeds:
            canon = canonicalize_url(s)
            entries.append(
                {
                    "kind": "attachment_spool",
                    "doc_id": compute_doc_id(canon),
                    "canonical_url": canon,
                    "subdomain": extract_subdomain(canon),
                    "doc_type": "pdf",
                    "filename": "thong_bao_scale.pdf",
                    "anchor_text": "Thông báo scale",
                    "spool_path": str(spool_file),
                    "http_status": 200,
                }
            )
        return _write_stream_result(output_dir, entries, pages_crawled=len(entries))

    borrowed_http = httpx.Client(
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(
                200,
                json=[
                    {
                        "dc:title": "Thông báo scale",
                        "X-TIKA:content": "Nội dung văn bản thử nghiệm với kết nối conn_factory độc lập.",
                        "xmpTPg:NPages": "1",
                    }
                ],
            )
        )
    )
    borrowed_tika = TikaClient(base_url="http://tika:9998", client=borrowed_http)

    try:
        extended_settings = _ExtendedCrawlerSettings(max_pages=50)
        summary = run_parallel_crawl(
            extended_settings,
            sync=False,
            conn_factory=conn_factory,
            tika_client=borrowed_tika,
            spider_stream_runner=fake_stream_runner,
            lease_fn=recording_lease,
            mark_done_fn=frontier.mark_done,
            mark_failed_fn=frontier.mark_failed,
            reclaim_fn=frontier.reclaim_expired,
        )
        assert summary.status == "COMPLETED"
        assert summary.workers == 2
        assert summary.attachment_upserted == 1
        assert opened_conns >= 4
        assert not spool_file.exists()
        assert any(kw.get("max_pages_per_subdomain") == 250 for kw in seen_lease_kwargs)
        assert not borrowed_http.is_closed
    finally:
        borrowed_http.close()


def test_worker_settings_max_depth_zero_and_exact_batch_cap() -> None:
    base = CrawlerSettings(max_depth=3, max_pages=50)
    batch = [
        "https://hust.edu.vn/a",
        "https://hust.edu.vn/b",
        "https://hust.edu.vn/c",
    ]
    worker = parallel_crawler._build_worker_settings(
        base,
        batch_urls=batch,
        max_pages_per_worker=None,
        pages_crawled_so_far=0,
    )
    assert worker.max_depth == 0
    assert worker.max_pages == 12
    assert worker.seed_urls == tuple(batch)

    # When remaining global budget < len(batch_urls), clamp to remaining budget.
    clamped = parallel_crawler._build_worker_settings(
        base,
        batch_urls=batch,
        max_pages_per_worker=None,
        pages_crawled_so_far=48,
    )
    assert clamped.max_depth == 0
    assert clamped.max_pages == 2


def test_redirect_origin_url_matches_leased_doc_id_and_marks_done() -> None:
    fake_db = ThreadSafeCheckingFakePostgresConnection()
    origin_url = "https://hust.edu.vn/old-path"
    target_url = "https://hust.edu.vn/new-path"
    origin_canon = canonicalize_url(origin_url)
    origin_id = compute_doc_id(origin_canon)
    target_canon = canonicalize_url(target_url)
    frontier = InMemoryFrontier([origin_url])

    class _RedirectedPage(CrawledPagePayload):
        origin_url: str = ""

        def __init__(self, *, origin_url: str, **kwargs: Any) -> None:
            super().__init__(**kwargs)
            object.__setattr__(self, "origin_url", origin_url)

    def collect_runner(
        worker_settings: CrawlerSettings,
        *,
        seeds: Sequence[str],
        **_: Any,
    ) -> tuple[list[Any], int]:
        assert worker_settings.max_depth == 0
        assert worker_settings.max_pages == len(seeds) * 4
        page = _RedirectedPage(
            origin_url=origin_url,
            doc_id=compute_doc_id(target_canon),
            canonical_url=target_canon,
            subdomain=extract_subdomain(target_canon),
            doc_type="html",
            title_raw="Trang đã redirect",
            content_raw="Nội dung sau chuyển hướng 301 từ URL cũ sang URL mới.",
            content_hash=hashlib.sha256(b"redirected").hexdigest(),
            http_status=200,
            crawled_at=datetime(2026, 12, 9, 2, 0, tzinfo=timezone.utc),
            sapo="Tóm tắt trang redirect.",
        )
        return [page], 1

    summary = run_parallel_crawl(
        CrawlerSettings(max_pages=10, max_depth=3),
        workers=1,
        waves=1,
        wave_size=2,
        sync=False,
        conn=fake_db,
        spider_runner=collect_runner,
        lease_fn=frontier.lease_batch,
        mark_done_fn=frontier.mark_done,
        mark_failed_fn=frontier.mark_failed,
        mark_skipped_fn=frontier.mark_skipped,
        reclaim_fn=frontier.reclaim_expired,
        release_fn=frontier.release_leases,
        seed_urls_fn=frontier.seed,
    )

    assert summary.status == "COMPLETED"
    assert summary.html_upserted == 1
    assert summary.errors_count == 0
    assert frontier.items[origin_id]["status"] == "DONE"
    assert frontier.items[origin_id]["last_error"] is None


def test_discovered_attachment_marked_done_and_outlinks_seeded_with_skip_already_crawled(
    tmp_path: Path,
) -> None:
    fake_db = ThreadSafeCheckingFakePostgresConnection()
    html_url = "https://hust.edu.vn/vi/news/has-pdf"
    pdf_url = "https://sme.hust.edu.vn/files/discovered.pdf"
    outlink_url = "https://soict.hust.edu.vn/vi/news/next"
    non_2xx_url = "https://hust.edu.vn/vi/news/bad-429"
    pdf_id = compute_doc_id(canonicalize_url(pdf_url))
    non_2xx_id = compute_doc_id(canonicalize_url(non_2xx_url))

    frontier = InMemoryFrontier([html_url, non_2xx_url])
    # Pre-seed discovered PDF on another subdomain as PENDING (not leased in wave 1).
    frontier.seed([pdf_url], discovery_source="outlink")

    seed_kwargs_seen: list[dict[str, Any]] = []

    def recording_seed(
        urls: Sequence[str],
        *,
        discovery_source: str = "seed",
        skip_already_crawled: bool = False,
    ) -> int:
        seed_kwargs_seen.append(
            {
                "urls": list(urls),
                "discovery_source": discovery_source,
                "skip_already_crawled": skip_already_crawled,
            }
        )
        return frontier.seed(urls, discovery_source=discovery_source)

    spool_file = tmp_path / "discovered.pdf"
    spool_file.write_bytes(b"%PDF-1.4 discovered")

    def fake_stream_runner(
        worker_settings: CrawlerSettings,
        *,
        output_dir: Path,
        seeds: Sequence[str],
        **_: Any,
    ) -> SpiderStreamResult:
        assert worker_settings.max_depth == 0
        assert worker_settings.max_pages == len(seeds) * 4
        entries: list[dict[str, Any]] = []
        canon_seeds = {canonicalize_url(s) for s in seeds}
        if canonicalize_url(html_url) in canon_seeds:
            entries.append(
                serialize_crawl_item(
                    _make_html_page(
                        html_url,
                        title="Trang chứa PDF",
                        content="Trang HTML phát hiện đính kèm PDF bên trong.",
                        outlinks=[
                            DocumentLinkPayload(
                                target_url=canonicalize_url(outlink_url),
                                target_doc_id=compute_doc_id(canonicalize_url(outlink_url)),
                                anchor_text="Trang tiếp theo",
                            )
                        ],
                    )
                )
            )
            entries.append(
                {
                    "kind": "attachment_spool",
                    "doc_id": pdf_id,
                    "canonical_url": canonicalize_url(pdf_url),
                    "subdomain": "sme.hust.edu.vn",
                    "doc_type": "pdf",
                    "filename": "discovered.pdf",
                    "anchor_text": "Tài liệu PDF",
                    "spool_path": str(spool_file),
                    "http_status": 200,
                }
            )
        if canonicalize_url(non_2xx_url) in canon_seeds:
            bad_page = _make_html_page(
                non_2xx_url,
                title="Rate limited",
                content="429 Too Many Requests",
            )
            bad_dict = serialize_crawl_item(bad_page)
            bad_dict["http_status"] = 429
            entries.append(bad_dict)
        return _write_stream_result(output_dir, entries, pages_crawled=len(seeds))

    tika_http = httpx.Client(
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(
                200,
                json=[
                    {
                        "dc:title": "Tài liệu PDF",
                        "X-TIKA:content": "Nội dung PDF được trích xuất tự động.",
                        "xmpTPg:NPages": "1",
                    }
                ],
            )
        )
    )
    tika_client = TikaClient(base_url="http://tika:9998", client=tika_http)
    try:
        summary = run_parallel_crawl(
            CrawlerSettings(max_pages=20),
            workers=1,
            waves=1,
            wave_size=2,
            sync=False,
            conn=fake_db,
            tika_client=tika_client,
            spider_stream_runner=fake_stream_runner,
            lease_fn=frontier.lease_batch,
            mark_done_fn=frontier.mark_done,
            mark_failed_fn=frontier.mark_failed,
            mark_skipped_fn=frontier.mark_skipped,
            reclaim_fn=frontier.reclaim_expired,
            release_fn=frontier.release_leases,
            seed_urls_fn=recording_seed,
        )
    finally:
        tika_http.close()

    assert summary.status == "COMPLETED"
    assert summary.html_upserted == 1
    assert summary.attachment_upserted == 1
    assert summary.errors_count == 1
    # Discovered PDF (not leased) must be marked DONE without worker_id filter.
    assert frontier.items[pdf_id]["status"] == "DONE"
    assert any(doc_ids == [pdf_id] and wid is None for doc_ids, wid in frontier.mark_done_calls)
    # Non-2xx page must NOT be marked DONE and must NOT be stored in crawled_documents.
    assert frontier.items[non_2xx_id]["status"] == "FAILED"
    assert _fetch_doc(fake_db, non_2xx_id) is None
    # seed_urls_fn must be called with skip_already_crawled=True.
    assert len(seed_kwargs_seen) == 1
    assert seed_kwargs_seen[0]["discovery_source"] == "outlink"
    assert seed_kwargs_seen[0]["skip_already_crawled"] is True


def test_skipped_status_event_marks_frontier_skipped_not_failed() -> None:
    fake_db = ThreadSafeCheckingFakePostgresConnection()
    robots_url = "https://hust.edu.vn/blocked-by-robots"
    thin_url = "https://soict.hust.edu.vn/too-thin"
    robots_id = compute_doc_id(canonicalize_url(robots_url))
    thin_id = compute_doc_id(canonicalize_url(thin_url))
    frontier = InMemoryFrontier([robots_url, thin_url])

    def fake_runner(
        worker_settings: CrawlerSettings,
        *,
        seeds: Sequence[str],
        **_: Any,
    ) -> tuple[list[Any], int]:
        assert worker_settings.max_depth == 0
        items: list[Any] = []
        for s in seeds:
            canon = canonicalize_url(s)
            reason = "robots_txt" if "robots" in canon else "thin_content"
            items.append(
                CrawlStatusEvent(
                    doc_id=compute_doc_id(canon),
                    canonical_url=canon,
                    event_type="skipped",
                    origin_url=canon,
                    skip_reason=reason,
                )
            )
        return items, len(seeds)

    summary = run_parallel_crawl(
        CrawlerSettings(max_pages=20),
        workers=1,
        waves=1,
        wave_size=2,
        sync=False,
        conn=fake_db,
        spider_runner=fake_runner,
        lease_fn=frontier.lease_batch,
        mark_done_fn=frontier.mark_done,
        mark_failed_fn=frontier.mark_failed,
        mark_skipped_fn=frontier.mark_skipped,
        reclaim_fn=frontier.reclaim_expired,
        release_fn=frontier.release_leases,
        seed_urls_fn=frontier.seed,
    )

    assert summary.status == "COMPLETED"
    assert summary.errors_count == 0
    assert frontier.items[robots_id]["status"] == "SKIPPED"
    assert frontier.items[robots_id]["last_error"] == "robots_txt"
    assert frontier.items[thin_id]["status"] == "SKIPPED"
    assert frontier.items[thin_id]["last_error"] == "thin_content"
