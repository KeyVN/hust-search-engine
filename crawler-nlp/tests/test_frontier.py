from __future__ import annotations

import re
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

import crawler_nlp.db as db_module
import crawler_nlp.frontier as frontier
from crawler_nlp.frontier import (
    FrontierItem,
    SubdomainCoverageStats,
    get_frontier_stats,
    lease_frontier_batch,
    mark_frontier_done,
    mark_frontier_failed,
    mark_frontier_skipped,
    reclaim_expired_leases,
    release_worker_leases,
    seed_frontier_from_discovered_subdomains,
    seed_frontier_from_document_links,
    seed_frontier_urls,
)
from crawler_nlp.url_utils import compute_doc_id

_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS crawled_documents (
        doc_id TEXT PRIMARY KEY,
        canonical_url TEXT UNIQUE NOT NULL,
        subdomain TEXT NOT NULL,
        doc_type TEXT NOT NULL CHECK (doc_type IN ('html', 'pdf', 'docx', 'doc', 'xlsx', 'pptx', 'txt')),
        title_raw TEXT,
        intro_raw TEXT,
        intro_segmented TEXT,
        inlink_text_raw TEXT,
        structured_search_text TEXT,
        content_raw TEXT,
        content_segmented TEXT,
        etag VARCHAR(255),
        last_modified VARCHAR(255),
        content_hash CHAR(64),
        http_status INT,
        is_scanned BOOLEAN NOT NULL DEFAULT FALSE,
        consecutive_failures INT NOT NULL DEFAULT 0 CHECK (consecutive_failures >= 0),
        sync_status VARCHAR(20) NOT NULL CHECK (sync_status IN ('PENDING_UPSERT', 'SYNCED', 'PENDING_DELETE', 'DELETED', 'FAILED')),
        published_at TIMESTAMPTZ,
        crawled_at TIMESTAMPTZ,
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS document_links (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        source_doc_id CHAR(64) NOT NULL,
        target_doc_id CHAR(64),
        target_url TEXT NOT NULL,
        anchor_text TEXT,
        extended_text TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS discovered_subdomains (
        subdomain VARCHAR(255) PRIMARY KEY,
        base_url TEXT NOT NULL,
        discovery_source VARCHAR(64) NOT NULL,
        is_alive BOOLEAN NOT NULL DEFAULT TRUE,
        http_status INT,
        requires_insecure_ssl BOOLEAN NOT NULL DEFAULT FALSE,
        is_spa BOOLEAN NOT NULL DEFAULT FALSE,
        has_sitemap BOOLEAN NOT NULL DEFAULT FALSE,
        last_probed_at TIMESTAMPTZ,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS crawl_frontier (
        doc_id CHAR(64) PRIMARY KEY,
        canonical_url TEXT UNIQUE NOT NULL,
        subdomain VARCHAR(255) NOT NULL,
        depth INT NOT NULL DEFAULT 0 CHECK (depth >= 0),
        priority INT NOT NULL DEFAULT 0,
        discovery_source VARCHAR(32) NOT NULL DEFAULT 'seed',
        status VARCHAR(16) NOT NULL DEFAULT 'PENDING' CHECK (status IN ('PENDING', 'LEASED', 'DONE', 'FAILED', 'SKIPPED')),
        leased_by VARCHAR(128),
        lease_expires_at TIMESTAMPTZ,
        retry_count INT NOT NULL DEFAULT 0 CHECK (retry_count >= 0),
        last_error TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_crawl_frontier_status_subdomain_priority ON crawl_frontier (status, subdomain, priority DESC, depth ASC, created_at ASC)",
    "CREATE INDEX IF NOT EXISTS idx_crawl_frontier_pending_pick ON crawl_frontier (subdomain, priority DESC, depth ASC, created_at ASC) WHERE status = 'PENDING'",
    "CREATE INDEX IF NOT EXISTS idx_crawl_frontier_lease_expires ON crawl_frontier (status, lease_expires_at)",
    "CREATE INDEX IF NOT EXISTS idx_crawl_frontier_subdomain_status ON crawl_frontier (subdomain, status)",
)

_ALTER_ADD_COL_RE = re.compile(
    r"^\s*ALTER\s+TABLE\s+([A-Za-z_][A-Za-z0-9_]*)\s+ADD\s+COLUMN\s+IF\s+NOT\s+EXISTS\s+([A-Za-z_][A-Za-z0-9_]*)\s+(.+?)\s*;?\s*$",
    re.IGNORECASE,
)
_TOKEN_RE = re.compile(
    r"([A-Za-z_][A-Za-z0-9_]*)\s*=\s*ANY\(%s\)"
    r"|NOW\(\)\s*\+\s*\(CAST\(%s\s+AS\s+DOUBLE\s+PRECISION\)\s*\*\s*INTERVAL\s+'1 second'\)"
    r"|%s",
    re.IGNORECASE,
)
_FOR_UPDATE_SKIP_LOCKED_RE = re.compile(r"\bFOR\s+UPDATE\s+SKIP\s+LOCKED\b", re.IGNORECASE)
_FOR_UPDATE_RE = re.compile(r"\bFOR\s+UPDATE\b", re.IGNORECASE)


class FakePostgresCursor:
    """SQLite-backed cursor emulating PostgreSQL frontier queries, NOW()+INTERVAL, and SKIP LOCKED."""

    def __init__(self, conn: FakePostgresConnection) -> None:
        self._conn = conn
        self._cursor = conn._sqlite.cursor()
        self._rowcount = 0

    def __enter__(self) -> FakePostgresCursor:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self._cursor.close()

    @property
    def rowcount(self) -> int:
        return self._rowcount

    def _translate_sql(self, sql: str, params: Any = None) -> tuple[str, tuple[Any, ...], bool, bool]:
        alter_match = _ALTER_ADD_COL_RE.match(sql)
        if alter_match:
            table_name, col_name, col_def = alter_match.groups()
            existing_cols = {
                row[1]
                for row in self._conn._sqlite.execute(f"PRAGMA table_info({table_name})").fetchall()
            }
            if col_name in existing_cols:
                return "SELECT 1", (), False, False
            return f"ALTER TABLE {table_name} ADD COLUMN {col_name} {col_def}", (), False, False

        has_skip_locked = bool(_FOR_UPDATE_SKIP_LOCKED_RE.search(sql))
        has_for_update = bool(_FOR_UPDATE_RE.search(sql))

        translated = sql.replace("DEFAULT NOW()", "DEFAULT CURRENT_TIMESTAMP")
        translated = translated.replace("BIGSERIAL PRIMARY KEY", "INTEGER PRIMARY KEY AUTOINCREMENT")
        translated = _FOR_UPDATE_SKIP_LOCKED_RE.sub("", translated)
        translated = _FOR_UPDATE_RE.sub("", translated)

        now_dt = self._conn._cluster.next_now()
        now_iso = now_dt.isoformat()

        param_list = list(params) if params is not None else []
        final_params: list[Any] = []
        parts: list[str] = []
        idx = 0
        param_idx = 0

        for match in _TOKEN_RE.finditer(translated):
            parts.append(translated[idx : match.start()])
            if match.group(1) is not None:
                col_name = match.group(1)
                seq = list(param_list[param_idx])
                param_idx += 1
                if seq:
                    placeholders = ", ".join("?" for _ in seq)
                    parts.append(f"{col_name} IN ({placeholders})")
                    final_params.extend(seq)
                else:
                    parts.append("1 = 0")
            elif "INTERVAL" in match.group(0).upper():
                seconds = float(param_list[param_idx])
                param_idx += 1
                future_iso = (now_dt + timedelta(seconds=seconds)).isoformat()
                parts.append(f"'{future_iso}'")
            else:
                parts.append("?")
                val = param_list[param_idx]
                param_idx += 1
                if isinstance(val, datetime):
                    val = val.isoformat()
                final_params.append(val)
            idx = match.end()

        parts.append(translated[idx:])
        translated = "".join(parts)
        translated = translated.replace("NOW()", f"'{now_iso}'")

        if has_skip_locked:
            locked_by_others = self._conn._cluster.locked_ids_excluding(self._conn)
            if locked_by_others:
                quoted = ", ".join(f"'{doc_id}'" for doc_id in sorted(locked_by_others))
                translated = re.sub(
                    r"\bORDER\s+BY\b",
                    f"AND doc_id NOT IN ({quoted}) ORDER BY",
                    translated,
                    count=1,
                    flags=re.IGNORECASE,
                )

        return translated, tuple(final_params), has_skip_locked, has_for_update

    def execute(self, sql: str, params: Any = None) -> FakePostgresCursor:
        self._conn._cluster.record_sql(sql)
        translated_sql, converted_params, has_skip_locked, has_for_update = self._translate_sql(
            sql, params
        )
        is_write = any(
            kw in translated_sql.upper()
            for kw in ("INSERT", "UPDATE", "DELETE", "CREATE", "ALTER")
        )
        self._conn._ensure_tx(write=is_write)
        self._cursor.execute(translated_sql, converted_params)
        self._rowcount = self._cursor.rowcount

        if has_for_update and not has_skip_locked:
            # Emulate uncommitted row locks held by SELECT ... FOR UPDATE until commit/rollback.
            rows = self._cursor.fetchall()
            self._buffered_rows = rows
            doc_ids = [str(r[0]).strip() for r in rows if r and r[0]]
            self._conn._cluster.acquire_row_locks(self._conn, doc_ids)
        else:
            self._buffered_rows = None
        return self

    def fetchone(self) -> tuple[Any, ...] | None:
        if getattr(self, "_buffered_rows", None) is not None:
            return self._buffered_rows.pop(0) if self._buffered_rows else None
        return self._cursor.fetchone()

    def fetchall(self) -> list[tuple[Any, ...]]:
        if getattr(self, "_buffered_rows", None) is not None:
            rows = list(self._buffered_rows)
            self._buffered_rows = []
            return rows
        return list(self._cursor.fetchall())


class FakePostgresConnection:
    """Thread-safe SQLite connection wrapper imitating psycopg3 transaction semantics."""

    def __init__(self, cluster: FakePostgresCluster) -> None:
        self._cluster = cluster
        self._sqlite = sqlite3.connect(
            str(cluster.db_path),
            timeout=30.0,
            isolation_level=None,
            check_same_thread=False,
        )
        self._sqlite.execute("PRAGMA busy_timeout = 30000")
        self._in_tx = False
        self.closed = False

    def _ensure_tx(self, *, write: bool) -> None:
        if self._in_tx:
            return
        if write:
            self._sqlite.execute("BEGIN IMMEDIATE")
            self._in_tx = True

    def cursor(self) -> FakePostgresCursor:
        return FakePostgresCursor(self)

    def commit(self) -> None:
        if self._in_tx:
            self._sqlite.execute("COMMIT")
            self._in_tx = False
        self._cluster.release_row_locks(self)

    def rollback(self) -> None:
        if self._in_tx:
            self._sqlite.execute("ROLLBACK")
            self._in_tx = False
        self._cluster.release_row_locks(self)

    def close(self) -> None:
        try:
            self.rollback()
        finally:
            self._sqlite.close()
            self.closed = True


class FakePostgresCluster:
    """Shared WAL-mode SQLite cluster supporting concurrent worker connections and virtual clock."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self._lock = threading.Lock()
        self._clock = datetime(2026, 12, 9, 0, 0, 0, tzinfo=timezone.utc)
        self._row_locks: dict[str, int] = {}
        self.executed_sql: list[str] = []

        init_conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        init_conn.execute("PRAGMA journal_mode = WAL")
        for stmt in _SCHEMA_STATEMENTS:
            translated = stmt.replace("DEFAULT NOW()", "DEFAULT CURRENT_TIMESTAMP").replace(
                "BIGSERIAL PRIMARY KEY", "INTEGER PRIMARY KEY AUTOINCREMENT"
            )
            init_conn.execute(translated)
        init_conn.commit()
        init_conn.close()

    def connect(self) -> FakePostgresConnection:
        return FakePostgresConnection(self)

    def next_now(self) -> datetime:
        with self._lock:
            self._clock += timedelta(microseconds=1)
            return self._clock

    def advance_time(self, *, seconds: float) -> None:
        with self._lock:
            self._clock += timedelta(seconds=seconds)

    def record_sql(self, sql: str) -> None:
        with self._lock:
            self.executed_sql.append(sql)

    def acquire_row_locks(self, conn: FakePostgresConnection, doc_ids: list[str]) -> None:
        with self._lock:
            conn_id = id(conn)
            for doc_id in doc_ids:
                self._row_locks[doc_id] = conn_id

    def release_row_locks(self, conn: FakePostgresConnection) -> None:
        with self._lock:
            conn_id = id(conn)
            for doc_id in [k for k, owner in self._row_locks.items() if owner == conn_id]:
                del self._row_locks[doc_id]

    def locked_ids_excluding(self, conn: FakePostgresConnection) -> set[str]:
        with self._lock:
            conn_id = id(conn)
            return {doc_id for doc_id, owner in self._row_locks.items() if owner != conn_id}


@pytest.fixture
def db_cluster(tmp_path: Path) -> FakePostgresCluster:
    return FakePostgresCluster(tmp_path / "frontier_test.db")


@pytest.fixture
def fake_db(db_cluster: FakePostgresCluster) -> FakePostgresConnection:
    conn = db_cluster.connect()
    try:
        yield conn
    finally:
        conn.close()


def _insert_crawled_doc(
    conn: FakePostgresConnection,
    url: str,
    *,
    sync_status: str = "SYNCED",
    doc_type: str = "html",
) -> str:
    doc_id = compute_doc_id(url)
    sub = url.split("://", 1)[1].split("/", 1)[0].lower()
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO crawled_documents (
                doc_id, canonical_url, subdomain, doc_type, sync_status, updated_at
            ) VALUES (%s, %s, %s, %s, %s, NOW())
            """,
            (doc_id, url, sub, doc_type, sync_status),
        )
    conn.commit()
    return doc_id


def _fetch_frontier_row(conn: FakePostgresConnection, doc_id: str) -> dict[str, Any] | None:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT doc_id, canonical_url, subdomain, depth, priority,
                   discovery_source, status, leased_by, lease_expires_at,
                   retry_count, last_error
            FROM crawl_frontier
            WHERE doc_id = %s
            """,
            (doc_id,),
        )
        row = cur.fetchone()
    if row is None:
        return None
    return {
        "doc_id": row[0],
        "canonical_url": row[1],
        "subdomain": row[2],
        "depth": row[3],
        "priority": row[4],
        "discovery_source": row[5],
        "status": row[6],
        "leased_by": row[7],
        "lease_expires_at": row[8],
        "retry_count": row[9],
        "last_error": row[10],
    }


def test_seed_frontier_urls_filters_canonicalizes_dedups_and_upgrades_pending(
    fake_db: FakePostgresConnection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        frontier,
        "is_crawler_trap",
        lambda u: "/login" in u or "sort=" in u,
    )

    already_synced = "https://hust.edu.vn/da-dong-bo"
    failed_crawled = "https://hust.edu.vn/tung-loi"
    _insert_crawled_doc(fake_db, already_synced, sync_status="SYNCED")
    _insert_crawled_doc(fake_db, failed_crawled, sync_status="FAILED")

    inserted = seed_frontier_urls(
        [
            "https://HUST.EDU.VN/tin-tuc/?utm_source=fb#top",
            {"url": "https://hust.edu.vn/tin-tuc/", "priority": 8, "depth": 2},
            "https://soict.hust.edu.vn/tai-lieu/de_cuong.pdf",
            "https://google.com/outside",
            "https://hust.edu.vn/assets/logo.png",
            "https://hust.edu.vn/login",
            "https://hust.edu.vn/news?sort=asc",
            already_synced,
            failed_crawled,
            "",
        ],
        discovery_source="outlink",
        default_depth=1,
        default_priority=3,
        skip_already_crawled=True,
        conn=fake_db,
    )
    fake_db.commit()

    # Valid unique new URLs: /tin-tuc, /tai-lieu/de_cuong.pdf, /tung-loi
    assert inserted == 3

    tin_tuc_id = compute_doc_id("https://hust.edu.vn/tin-tuc")
    row = _fetch_frontier_row(fake_db, tin_tuc_id)
    assert row is not None
    assert row["canonical_url"] == "https://hust.edu.vn/tin-tuc"
    assert row["subdomain"] == "hust.edu.vn"
    assert row["priority"] == 8
    assert row["depth"] == 1
    assert row["discovery_source"] == "outlink"
    assert row["status"] == "PENDING"

    # Re-seeding with higher priority bumps PENDING priority without adding new rows.
    inserted_again = seed_frontier_urls(
        [
            {"url": "https://hust.edu.vn/tin-tuc", "priority": 15},
            {"url": "https://soict.hust.edu.vn/tai-lieu/de_cuong.pdf", "priority": 1},
        ],
        conn=fake_db,
    )
    fake_db.commit()
    assert inserted_again == 0

    assert _fetch_frontier_row(fake_db, tin_tuc_id)["priority"] == 15
    pdf_id = compute_doc_id("https://soict.hust.edu.vn/tai-lieu/de_cuong.pdf")
    assert _fetch_frontier_row(fake_db, pdf_id)["priority"] == 3  # not downgraded

    # Marking DONE prevents future priority bump or re-insertion.
    mark_frontier_done([tin_tuc_id], conn=fake_db)
    fake_db.commit()
    seed_frontier_urls([{"url": "https://hust.edu.vn/tin-tuc", "priority": 99}], conn=fake_db)
    assert _fetch_frontier_row(fake_db, tin_tuc_id)["status"] == "DONE"
    assert _fetch_frontier_row(fake_db, tin_tuc_id)["priority"] == 15


def test_seed_frontier_from_document_links_and_discovered_subdomains(
    fake_db: FakePostgresConnection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(frontier, "is_crawler_trap", lambda u: "/calendar/" in u)

    synced_url = "https://hust.edu.vn/synced-page"
    existing_frontier_url = "https://soict.hust.edu.vn/in-frontier"
    _insert_crawled_doc(fake_db, synced_url, sync_status="SYNCED")
    seed_frontier_urls([existing_frontier_url], conn=fake_db)

    with fake_db.cursor() as cur:
        cur.execute(
            """
            INSERT INTO document_links (source_doc_id, target_doc_id, target_url)
            VALUES
                (%s, %s, %s),
                (%s, %s, %s),
                (%s, NULL, %s),
                (%s, NULL, %s),
                (%s, NULL, %s),
                (%s, NULL, %s),
                (%s, NULL, %s),
                (%s, NULL, %s),
                (%s, NULL, %s)
            """,
            (
                "a" * 64,
                compute_doc_id(synced_url),
                synced_url,
                "a" * 64,
                compute_doc_id(existing_frontier_url),
                existing_frontier_url,
                "a" * 64,
                "https://external.org/skip",
                "a" * 64,
                "https://hust.edu.vn/banner.jpg",
                "a" * 64,
                "https://hust.edu.vn/calendar/2026",
                "a" * 64,
                "https://sme.hust.edu.vn/tin-1?utm_medium=email",
                "a" * 64,
                "https://sme.hust.edu.vn/tin-1",  # canonical duplicate of above
                "a" * 64,
                "https://seee.hust.edu.vn/tin-2",
                "a" * 64,
                "https://fami.hust.edu.vn/tin-3",
            ),
        )
    fake_db.commit()

    # limit=2 should still collect 2 valid URLs despite traps/external/media appearing before them.
    seeded_limited = seed_frontier_from_document_links(
        limit=2,
        default_priority=4,
        skip_crawled=True,
        conn=fake_db,
    )
    fake_db.commit()
    assert seeded_limited == 2

    # Seeding the remaining unseeded valid link.
    seeded_rest = seed_frontier_from_document_links(
        default_priority=4,
        skip_crawled=True,
        conn=fake_db,
    )
    fake_db.commit()
    assert seeded_rest == 1

    # With skip_crawled=False, synced_url (not in crawl_frontier) can now be seeded.
    seeded_with_crawled = seed_frontier_from_document_links(
        skip_crawled=False,
        conn=fake_db,
    )
    fake_db.commit()
    assert seeded_with_crawled == 1
    assert (
        _fetch_frontier_row(fake_db, compute_doc_id(synced_url))["discovery_source"]
        == "document_links"
    )

    # Seed from discovered_subdomains (only is_alive=TRUE).
    with fake_db.cursor() as cur:
        cur.execute(
            """
            INSERT INTO discovered_subdomains (subdomain, base_url, discovery_source, is_alive)
            VALUES
                ('soict.hust.edu.vn', 'https://soict.hust.edu.vn/', 'crtsh', TRUE),
                ('dead.hust.edu.vn', 'https://dead.hust.edu.vn/', 'crtsh', FALSE),
                ('library.hust.edu.vn', 'https://library.hust.edu.vn', 'seed', TRUE)
            """
        )
    fake_db.commit()

    sub_seeded = seed_frontier_from_discovered_subdomains(default_priority=5, conn=fake_db)
    fake_db.commit()
    assert sub_seeded == 2
    lib_row = _fetch_frontier_row(fake_db, compute_doc_id("https://library.hust.edu.vn/"))
    assert lib_row is not None
    assert lib_row["discovery_source"] == "subdomain_discovery"
    assert lib_row["priority"] == 5
    assert _fetch_frontier_row(fake_db, compute_doc_id("https://dead.hust.edu.vn/")) is None


def test_seed_frontier_from_document_links_keyset_pagination_large(
    fake_db: FakePostgresConnection,
) -> None:
    # > _DOCUMENT_LINKS_PAGE_SIZE (500) links to ensure keyset cursor does not skip pages.
    with fake_db.cursor() as cur:
        for i in range(620):
            url = f"https://hust.edu.vn/page-{i:04d}"
            cur.execute(
                "INSERT INTO document_links (source_doc_id, target_doc_id, target_url) VALUES (%s, %s, %s)",
                ("s" * 64, compute_doc_id(url), url),
            )
    fake_db.commit()

    seeded = seed_frontier_from_document_links(conn=fake_db)
    fake_db.commit()
    assert seeded == 620


def test_lease_frontier_batch_emits_for_update_skip_locked_sql(
    db_cluster: FakePostgresCluster,
    fake_db: FakePostgresConnection,
) -> None:
    seed_frontier_urls(
        [
            {"url": "https://soict.hust.edu.vn/a", "priority": 1, "depth": 1},
            {"url": "https://soict.hust.edu.vn/b", "priority": 10, "depth": 0},
            {"url": "https://soict.hust.edu.vn/c", "priority": 10, "depth": 2},
        ],
        conn=fake_db,
    )
    fake_db.commit()
    db_cluster.executed_sql.clear()

    items = lease_frontier_batch("worker-sql", batch_size=2, lease_seconds=120, conn=fake_db)
    fake_db.commit()

    assert len(items) == 2
    assert isinstance(items[0], FrontierItem)
    assert [it.canonical_url for it in items] == [
        "https://soict.hust.edu.vn/b",
        "https://soict.hust.edu.vn/c",
    ]
    assert any("FOR UPDATE SKIP LOCKED" in sql for sql in db_cluster.executed_sql)
    assert any("UPDATE crawl_frontier" in sql and "LEASED" in sql for sql in db_cluster.executed_sql)

    row_b = _fetch_frontier_row(fake_db, items[0].doc_id)
    assert row_b is not None
    assert row_b["status"] == "LEASED"
    assert row_b["leased_by"] == "worker-sql"
    assert row_b["lease_expires_at"] is not None


def test_domain_fair_round_robin_prioritizes_least_completed_subdomains(
    fake_db: FakePostgresConnection,
) -> None:
    # hust.edu.vn has 20 pre-existing crawled_documents; sme has 2 DONE in frontier; soict has 0.
    for i in range(20):
        _insert_crawled_doc(fake_db, f"https://hust.edu.vn/old-{i}")

    seed_frontier_urls(
        [
            {"url": "https://sme.hust.edu.vn/done-1"},
            {"url": "https://sme.hust.edu.vn/done-2"},
        ],
        conn=fake_db,
    )
    mark_frontier_done(
        [
            compute_doc_id("https://sme.hust.edu.vn/done-1"),
            compute_doc_id("https://sme.hust.edu.vn/done-2"),
        ],
        conn=fake_db,
    )

    seed_frontier_urls(
        [
            {"url": "https://hust.edu.vn/new-1", "priority": 100},
            {"url": "https://hust.edu.vn/new-2", "priority": 100},
            {"url": "https://sme.hust.edu.vn/p-1", "priority": 5},
            {"url": "https://sme.hust.edu.vn/p-2", "priority": 5},
            {"url": "https://soict.hust.edu.vn/p-1", "priority": 1},
            {"url": "https://soict.hust.edu.vn/p-2", "priority": 1},
        ],
        conn=fake_db,
    )
    fake_db.commit()

    # batch_size=2 picks 1 from soict (0 completed) and 1 from sme (2 completed), skipping hust (20).
    batch_1 = lease_frontier_batch("w1", batch_size=2, conn=fake_db)
    fake_db.commit()
    assert [item.subdomain for item in batch_1] == [
        "soict.hust.edu.vn",
        "sme.hust.edu.vn",
    ]

    # batch_size=3 round-robins across remaining: soict (1), sme (3), hust (20) -> 1 from each.
    batch_2 = lease_frontier_batch(
        "w2",
        batch_size=3,
        prefer_distinct_subdomains=False,
        conn=fake_db,
    )
    fake_db.commit()
    assert [item.subdomain for item in batch_2] == [
        "soict.hust.edu.vn",
        "sme.hust.edu.vn",
        "hust.edu.vn",
    ]


def test_prefer_distinct_subdomains_and_fallback(
    fake_db: FakePostgresConnection,
) -> None:
    seed_frontier_urls(
        [
            "https://soict.hust.edu.vn/1",
            "https://soict.hust.edu.vn/2",
            "https://soict.hust.edu.vn/3",
            "https://sme.hust.edu.vn/1",
            "https://sme.hust.edu.vn/2",
        ],
        conn=fake_db,
    )
    fake_db.commit()

    # Worker-1 leases 1 item on soict (exclude sme for worker-1).
    b1 = lease_frontier_batch(
        "worker-1",
        batch_size=1,
        exclude_subdomains=["sme.hust.edu.vn"],
        conn=fake_db,
    )
    fake_db.commit()
    assert len(b1) == 1
    assert b1[0].subdomain == "soict.hust.edu.vn"

    # Worker-2 asks for 3 items with prefer_distinct_subdomains=True:
    # gets both idle items from sme first, then falls back to 1 from soict!
    b2 = lease_frontier_batch(
        "worker-2",
        batch_size=3,
        prefer_distinct_subdomains=True,
        conn=fake_db,
    )
    fake_db.commit()
    assert len(b2) == 3
    assert [it.subdomain for it in b2] == [
        "sme.hust.edu.vn",
        "sme.hust.edu.vn",
        "soict.hust.edu.vn",
    ]


def test_max_pages_per_subdomain_limit_and_unlimited_zero(
    fake_db: FakePostgresConnection,
) -> None:
    urls = [f"https://fami.hust.edu.vn/p-{i}" for i in range(6)]
    seed_frontier_urls(urls, conn=fake_db)
    mark_frontier_done([compute_doc_id(urls[0]), compute_doc_id(urls[1])], conn=fake_db)
    fake_db.commit()

    # Cap = 3; already 2 DONE -> at most 1 more can be leased.
    capped = lease_frontier_batch(
        "w-cap",
        batch_size=5,
        max_pages_per_subdomain=3,
        conn=fake_db,
    )
    fake_db.commit()
    assert len(capped) == 1

    # Cap reached (2 DONE + 1 LEASED == 3) -> returns empty.
    assert (
        lease_frontier_batch("w-cap-2", batch_size=5, max_pages_per_subdomain=3, conn=fake_db)
        == []
    )

    # max_pages_per_subdomain=0 means unlimited -> leases all remaining 3 PENDING items.
    unlimited = lease_frontier_batch(
        "w-unlim",
        batch_size=10,
        max_pages_per_subdomain=0,
        conn=fake_db,
    )
    fake_db.commit()
    assert len(unlimited) == 3


def test_skip_locked_skips_locked_rows_and_concurrent_threads_never_collide(
    db_cluster: FakePostgresCluster,
) -> None:
    setup_conn = db_cluster.connect()
    seed_frontier_urls(
        [
            {"url": "https://soict.hust.edu.vn/p1", "priority": 10},
            {"url": "https://soict.hust.edu.vn/p2", "priority": 5},
        ],
        conn=setup_conn,
    )
    setup_conn.commit()
    setup_conn.close()

    # Part A: conn_a holds an uncommitted FOR UPDATE lock on p1; conn_b skips p1 and gets p2.
    conn_a = db_cluster.connect()
    conn_b = db_cluster.connect()
    with conn_a.cursor() as cur_a:
        cur_a.execute(
            """
            SELECT doc_id
            FROM crawl_frontier
            WHERE status = 'PENDING' AND subdomain = %s
            ORDER BY priority DESC
            LIMIT 1
            FOR UPDATE
            """,
            ("soict.hust.edu.vn",),
        )
        locked_row = cur_a.fetchone()
    assert locked_row is not None
    assert locked_row[0] == compute_doc_id("https://soict.hust.edu.vn/p1")

    leased_b = lease_frontier_batch("worker-b", batch_size=1, conn=conn_b)
    conn_b.commit()
    assert len(leased_b) == 1
    assert leased_b[0].canonical_url == "https://soict.hust.edu.vn/p2"

    conn_a.rollback()
    conn_a.close()
    conn_b.close()

    # Now p1 is unlocked and can be leased.
    conn_c = db_cluster.connect()
    leased_c = lease_frontier_batch("worker-c", batch_size=1, conn=conn_c)
    conn_c.commit()
    conn_c.close()
    assert [it.canonical_url for it in leased_c] == ["https://soict.hust.edu.vn/p1"]

    # Part B: 6 concurrent worker threads racing for 60 items across 6 subdomains.
    seed_conn = db_cluster.connect()
    bulk_urls = [
        f"https://sub{s}.hust.edu.vn/item-{i}"
        for s in range(6)
        for i in range(10)
    ]
    assert seed_frontier_urls(bulk_urls, conn=seed_conn) == 60
    seed_conn.commit()
    seed_conn.close()

    worker_count = 6
    barrier = threading.Barrier(worker_count)
    all_results: list[list[FrontierItem]] = [[] for _ in range(worker_count)]
    errors: list[BaseException] = []

    def _worker(idx: int) -> None:
        try:
            barrier.wait(timeout=10.0)
            worker_id = f"thread-worker-{idx}"
            while True:
                batch = lease_frontier_batch(
                    worker_id,
                    batch_size=3,
                    prefer_distinct_subdomains=True,
                    conn_factory=db_cluster.connect,
                )
                if not batch:
                    break
                all_results[idx].extend(batch)
        except BaseException as exc:  # pragma: no cover - surfaced in assertion
            errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(worker_count)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=20.0)

    assert not errors
    flat_items = [item for sub_list in all_results for item in sub_list]
    assert len(flat_items) == 60
    assert len({item.doc_id for item in flat_items}) == 60


def test_reclaim_expired_leases_and_retry_to_failed(
    db_cluster: FakePostgresCluster,
    fake_db: FakePostgresConnection,
) -> None:
    url = "https://hust.edu.vn/flaky-lease"
    doc_id = compute_doc_id(url)
    seed_frontier_urls([url], conn=fake_db)
    fake_db.commit()

    # Lease 1 with 30s TTL; advancing 10s must not expire it.
    leased = lease_frontier_batch("w1", batch_size=1, lease_seconds=30, conn=fake_db)
    fake_db.commit()
    assert len(leased) == 1

    db_cluster.advance_time(seconds=10)
    assert reclaim_expired_leases(max_retries=2, conn=fake_db) == 0

    # Advancing another 25s expires the lease -> retry_count=1 < max_retries=2 -> PENDING.
    db_cluster.advance_time(seconds=25)
    assert reclaim_expired_leases(max_retries=2, conn=fake_db) == 1
    fake_db.commit()

    row_after_1 = _fetch_frontier_row(fake_db, doc_id)
    assert row_after_1["status"] == "PENDING"
    assert row_after_1["retry_count"] == 1
    assert row_after_1["leased_by"] is None
    assert row_after_1["lease_expires_at"] is None

    # Lease 2 expires inside lease_frontier_batch(reclaim_expired=True) -> retry_count=2 -> FAILED.
    leased_2 = lease_frontier_batch("w2", batch_size=1, lease_seconds=20, conn=fake_db)
    fake_db.commit()
    assert len(leased_2) == 1
    assert leased_2[0].retry_count == 1

    db_cluster.advance_time(seconds=25)
    next_batch = lease_frontier_batch(
        "w3",
        batch_size=1,
        reclaim_expired=True,
        max_retries=2,
        conn=fake_db,
    )
    fake_db.commit()
    assert next_batch == []

    row_after_2 = _fetch_frontier_row(fake_db, doc_id)
    assert row_after_2["status"] == "FAILED"
    assert row_after_2["retry_count"] == 2
    assert row_after_2["last_error"] == "lease_expired"


def test_mark_done_failed_skipped_and_release_worker_leases(
    fake_db: FakePostgresConnection,
) -> None:
    u_done = "https://hust.edu.vn/done"
    u_fail = "https://hust.edu.vn/fail"
    u_skip = "https://hust.edu.vn/skip"
    u_rel = "https://hust.edu.vn/release"
    seed_frontier_urls([u_done, u_fail, u_skip, u_rel], conn=fake_db)
    fake_db.commit()

    batch = lease_frontier_batch("worker-a", batch_size=4, conn=fake_db)
    fake_db.commit()
    assert len(batch) == 4

    id_done = compute_doc_id(u_done)
    id_fail = compute_doc_id(u_fail)
    id_skip = compute_doc_id(u_skip)
    id_rel = compute_doc_id(u_rel)

    # Wrong worker_id must not mark done.
    assert mark_frontier_done([id_done], worker_id="other-worker", conn=fake_db) == 0
    assert mark_frontier_done([id_done], worker_id="worker-a", conn=fake_db) == 1
    fake_db.commit()
    assert _fetch_frontier_row(fake_db, id_done)["status"] == "DONE"

    # mark_frontier_failed transitions PENDING -> PENDING until retry_count + 1 >= max_retries (3).
    assert mark_frontier_failed([id_fail], error="503", max_retries=3, conn=fake_db) == 1
    assert _fetch_frontier_row(fake_db, id_fail)["status"] == "PENDING"
    assert _fetch_frontier_row(fake_db, id_fail)["retry_count"] == 1

    assert mark_frontier_failed([id_fail], error="504", max_retries=3, conn=fake_db) == 1
    assert _fetch_frontier_row(fake_db, id_fail)["status"] == "PENDING"
    assert _fetch_frontier_row(fake_db, id_fail)["retry_count"] == 2

    assert mark_frontier_failed([id_fail], error="timeout", max_retries=3, conn=fake_db) == 1
    fake_db.commit()
    row_fail = _fetch_frontier_row(fake_db, id_fail)
    assert row_fail["status"] == "FAILED"
    assert row_fail["retry_count"] == 3
    assert row_fail["last_error"] == "timeout"

    # mark_frontier_skipped
    assert mark_frontier_skipped([id_skip], reason="trap_detected", conn=fake_db) == 1
    fake_db.commit()
    row_skip = _fetch_frontier_row(fake_db, id_skip)
    assert row_skip["status"] == "SKIPPED"
    assert row_skip["last_error"] == "trap_detected"

    # release_worker_leases releases only remaining LEASED item (u_rel) without incrementing retry_count.
    assert release_worker_leases("worker-a", conn=fake_db) == 1
    fake_db.commit()
    row_rel = _fetch_frontier_row(fake_db, id_rel)
    assert row_rel["status"] == "PENDING"
    assert row_rel["leased_by"] is None
    assert row_rel["retry_count"] == 0


def test_get_frontier_stats_coverage(fake_db: FakePostgresConnection) -> None:
    _insert_crawled_doc(fake_db, "https://hust.edu.vn/c1", sync_status="SYNCED")
    _insert_crawled_doc(fake_db, "https://hust.edu.vn/c2", sync_status="PENDING_UPSERT")
    _insert_crawled_doc(fake_db, "https://hust.edu.vn/c-del", sync_status="DELETED")
    _insert_crawled_doc(fake_db, "https://library.hust.edu.vn/c1", sync_status="SYNCED")

    seed_frontier_urls(
        [
            "https://hust.edu.vn/p1",
            "https://hust.edu.vn/l1",
            "https://soict.hust.edu.vn/d1",
            "https://soict.hust.edu.vn/f1",
            "https://soict.hust.edu.vn/s1",
        ],
        conn=fake_db,
    )
    # Force deterministic statuses for stats verification.
    lease_frontier_batch(
        "w-stats",
        batch_size=1,
        exclude_subdomains=["soict.hust.edu.vn"],
        conn=fake_db,
    )
    mark_frontier_done([compute_doc_id("https://soict.hust.edu.vn/d1")], conn=fake_db)
    mark_frontier_failed(
        [compute_doc_id("https://soict.hust.edu.vn/f1")],
        error="boom",
        max_retries=1,
        conn=fake_db,
    )
    mark_frontier_skipped([compute_doc_id("https://soict.hust.edu.vn/s1")], conn=fake_db)
    fake_db.commit()

    stats = get_frontier_stats(conn=fake_db)
    assert stats["pending"] == 1
    assert stats["leased"] == 1
    assert stats["done"] == 1
    assert stats["failed"] == 1
    assert stats["skipped"] == 1
    assert stats["total"] == 5
    assert stats["crawled_docs"] == 3

    subs = stats["subdomains"]
    assert isinstance(subs["hust.edu.vn"], SubdomainCoverageStats)
    assert subs["hust.edu.vn"] == SubdomainCoverageStats(
        subdomain="hust.edu.vn",
        pending=1,
        leased=1,
        done=0,
        failed=0,
        skipped=0,
        crawled_docs=2,
        total_frontier=2,
    )
    assert subs["soict.hust.edu.vn"] == SubdomainCoverageStats(
        subdomain="soict.hust.edu.vn",
        pending=0,
        leased=0,
        done=1,
        failed=1,
        skipped=1,
        crawled_docs=0,
        total_frontier=3,
    )
    assert subs["library.hust.edu.vn"] == SubdomainCoverageStats(
        subdomain="library.hust.edu.vn",
        crawled_docs=1,
        total_frontier=0,
    )


def test_ensure_frontier_schema_hook_invoked_when_present(
    fake_db: FakePostgresConnection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[Any] = []

    def fake_ensure_frontier_schema(conn: Any = None, *, dsn: str | None = None) -> None:
        calls.append(conn)

    monkeypatch.setattr(db_module, "ensure_frontier_schema", fake_ensure_frontier_schema, raising=False)

    seed_frontier_urls(["https://hust.edu.vn/hook-test"], conn=fake_db)
    seed_frontier_urls(["https://hust.edu.vn/hook-test-2"], conn=fake_db)
    fake_db.commit()

    # Invoked once per connection (cached after first migration on the same connection).
    assert len(calls) == 1
    assert calls[0] is fake_db


def test_skip_locked_topup_fills_batch_from_other_subdomains(
    db_cluster: FakePostgresCluster,
) -> None:
    setup = db_cluster.connect()
    seed_frontier_urls(
        [
            "https://sub-a.hust.edu.vn/1",
            "https://sub-a.hust.edu.vn/2",
            "https://sub-a.hust.edu.vn/3",
            "https://sub-b.hust.edu.vn/1",
            "https://sub-b.hust.edu.vn/2",
            "https://sub-b.hust.edu.vn/3",
        ],
        conn=setup,
    )
    setup.commit()
    setup.close()

    # Hold uncommitted FOR UPDATE locks on 2 rows of sub-a.
    holder = db_cluster.connect()
    with holder.cursor() as cur:
        cur.execute(
            """
            SELECT doc_id FROM crawl_frontier
            WHERE status = 'PENDING' AND subdomain = %s
            ORDER BY doc_id ASC
            LIMIT 2
            FOR UPDATE
            """,
            ("sub-a.hust.edu.vn",),
        )
        assert len(cur.fetchall()) == 2

    # Worker requests 4 items (round-robin initial quota: 2 sub-a, 2 sub-b).
    # sub-a yields only 1 unlocked item; top-up pass grabs the 3rd item from sub-b -> 4 total!
    leased = lease_frontier_batch(
        "worker-topup",
        batch_size=4,
        conn_factory=db_cluster.connect,
    )
    holder.rollback()
    holder.close()

    assert len(leased) == 4
    assert sum(1 for it in leased if it.subdomain == "sub-a.hust.edu.vn") == 1
    assert sum(1 for it in leased if it.subdomain == "sub-b.hust.edu.vn") == 3


def test_harvested_url_duck_typing_connect_db_patch_and_validations(
    db_cluster: FakePostgresCluster,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import contextmanager
    from dataclasses import dataclass

    @dataclass
    class FakeHarvestedUrl:
        canonical_url: str
        priority: int = 10
        discovery_source: str = "sitemap"

    @contextmanager
    def fake_connect(_dsn: str | None = None):
        conn = db_cluster.connect()
        try:
            yield conn
        finally:
            conn.close()

    monkeypatch.setattr(frontier, "connect_db", fake_connect)

    inserted = seed_frontier_urls(
        [FakeHarvestedUrl("https://soict.hust.edu.vn/qd.pdf")],
        dsn="postgresql://ignored",
    )
    assert inserted == 1

    leased = lease_frontier_batch("w-ok", batch_size=1)
    assert len(leased) == 1
    assert leased[0].discovery_source == "sitemap"
    assert leased[0].priority == 10

    assert lease_frontier_batch("w-zero", batch_size=0) == []

    with pytest.raises(TypeError):
        seed_frontier_urls("https://hust.edu.vn/")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        lease_frontier_batch("   ")
    with pytest.raises(ValueError):
        lease_frontier_batch("w", batch_size=-1)
    with pytest.raises(ValueError):
        lease_frontier_batch("w", lease_seconds=0)
    with pytest.raises(ValueError):
        lease_frontier_batch("w", max_pages_per_subdomain=-1)
    with pytest.raises(ValueError):
        reclaim_expired_leases(max_retries=0)
    with pytest.raises(ValueError):
        mark_frontier_failed(["abc"], max_retries=0)
    with pytest.raises(ValueError):
        release_worker_leases("   ")
    with pytest.raises(ValueError):
        seed_frontier_from_document_links(limit=-1)


def test_seed_frontier_urls_outlink_skips_crawled_and_terminal_frontier(
    fake_db: FakePostgresConnection,
) -> None:
    synced_pdf = "https://hust.edu.vn/files/synced.pdf"
    pending_upsert_pdf = "https://hust.edu.vn/files/pending-upsert.pdf"
    done_url = "https://hust.edu.vn/vi/already-done"
    skipped_url = "https://hust.edu.vn/vi/already-skipped"
    failed_doc_url = "https://hust.edu.vn/vi/failed-doc"
    fresh_url = "https://soict.hust.edu.vn/vi/fresh-outlink"

    _insert_crawled_doc(fake_db, synced_pdf, sync_status="SYNCED", doc_type="pdf")
    _insert_crawled_doc(fake_db, pending_upsert_pdf, sync_status="PENDING_UPSERT", doc_type="pdf")
    _insert_crawled_doc(fake_db, failed_doc_url, sync_status="FAILED", doc_type="html")

    seed_frontier_urls([done_url, skipped_url], discovery_source="seed", conn=fake_db)
    mark_frontier_done([compute_doc_id(done_url)], conn=fake_db)
    mark_frontier_skipped([compute_doc_id(skipped_url)], reason="trap", conn=fake_db)
    fake_db.commit()

    # discovery_source='outlink' automatically skips SYNCED/PENDING_UPSERT in crawled_documents
    # and DONE/SKIPPED rows in crawl_frontier without explicitly passing skip_already_crawled.
    inserted = seed_frontier_urls(
        [synced_pdf, pending_upsert_pdf, done_url, skipped_url, failed_doc_url, fresh_url],
        discovery_source="outlink",
        conn=fake_db,
    )
    fake_db.commit()

    assert inserted == 2
    assert _fetch_frontier_row(fake_db, compute_doc_id(synced_pdf)) is None
    assert _fetch_frontier_row(fake_db, compute_doc_id(pending_upsert_pdf)) is None
    assert _fetch_frontier_row(fake_db, compute_doc_id(done_url))["status"] == "DONE"
    assert _fetch_frontier_row(fake_db, compute_doc_id(skipped_url))["status"] == "SKIPPED"
    assert _fetch_frontier_row(fake_db, compute_doc_id(failed_doc_url))["status"] == "PENDING"
    assert _fetch_frontier_row(fake_db, compute_doc_id(fresh_url))["status"] == "PENDING"

    # Explicit discovery_source='seed' preserves default behavior (does not auto-skip crawled_documents).
    seed_inserted = seed_frontier_urls([synced_pdf], discovery_source="seed", conn=fake_db)
    fake_db.commit()
    assert seed_inserted == 1
    assert _fetch_frontier_row(fake_db, compute_doc_id(synced_pdf))["status"] == "PENDING"

