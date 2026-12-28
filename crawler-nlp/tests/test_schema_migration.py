from __future__ import annotations

import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

import pytest

import crawler_nlp.db as db_module
from crawler_nlp.db import (
    FRONTIER_SCHEMA_STATEMENTS,
    SCHEMA_MIGRATION_STATEMENTS,
    _MIGRATED_CONNECTIONS,
    ensure_frontier_schema,
    ensure_schema,
    ensure_schema_once,
)

_ALTER_ADD_COL_RE = re.compile(
    r"^\s*ALTER\s+TABLE\s+([A-Za-z_][A-Za-z0-9_]*)\s+ADD\s+COLUMN\s+IF\s+NOT\s+EXISTS\s+([A-Za-z_][A-Za-z0-9_]*)\s+(.+?)\s*;?\s*$",
    re.IGNORECASE,
)


class _SQLitePostgresCursor:
    """SQLite-backed cursor emulating FakePostgresConnection DDL execution."""

    def __init__(self, conn: _SQLitePostgresConnection) -> None:
        self._conn = conn
        self._cursor = conn._sqlite.cursor()

    def __enter__(self) -> _SQLitePostgresCursor:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self._cursor.close()

    def _translate_sql(self, sql: str) -> str:
        alter_match = _ALTER_ADD_COL_RE.match(sql)
        if alter_match:
            table_name, col_name, col_def = alter_match.groups()
            existing_cols = {
                row[1]
                for row in self._conn._sqlite.execute(f"PRAGMA table_info({table_name})").fetchall()
            }
            if col_name in existing_cols:
                return "SELECT 1"
            return f"ALTER TABLE {table_name} ADD COLUMN {col_name} {col_def}"

        translated = sql.replace("DEFAULT NOW()", "DEFAULT CURRENT_TIMESTAMP")
        translated = translated.replace("BIGSERIAL PRIMARY KEY", "INTEGER PRIMARY KEY AUTOINCREMENT")
        translated = translated.replace("NOW()", f"'{self._conn._next_now_iso()}'")
        return translated

    def execute(self, sql: str, params: Any = None) -> _SQLitePostgresCursor:
        translated_sql = self._translate_sql(sql)
        if params is None:
            self._cursor.execute(translated_sql)
        else:
            converted = tuple(v.isoformat() if isinstance(v, datetime) else v for v in params)
            self._cursor.execute(translated_sql.replace("%s", "?"), converted)
        return self

    def fetchone(self) -> tuple[Any, ...] | None:
        return self._cursor.fetchone()

    def fetchall(self) -> list[tuple[Any, ...]]:
        return self._cursor.fetchall()


class _SQLitePostgresConnection:
    def __init__(self, init_sql: str = "") -> None:
        self._sqlite = sqlite3.connect(":memory:")
        self._clock = datetime(2026, 12, 9, 0, 0, 0, tzinfo=timezone.utc)
        self.commit_count = 0
        self.closed = False
        if init_sql:
            self._sqlite.executescript(init_sql)
            self._sqlite.commit()

    def _next_now_iso(self) -> str:
        self._clock += timedelta(microseconds=1)
        return self._clock.isoformat()

    def cursor(self) -> _SQLitePostgresCursor:
        return _SQLitePostgresCursor(self)

    def commit(self) -> None:
        self.commit_count += 1
        self._sqlite.commit()

    def close(self) -> None:
        self.closed = True


def _table_names(conn: _SQLitePostgresConnection) -> set[str]:
    return {
        row[0]
        for row in conn._sqlite.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }


def _index_names(conn: _SQLitePostgresConnection) -> set[str]:
    return {
        row[0]
        for row in conn._sqlite.execute(
            "SELECT name FROM sqlite_master WHERE type='index'"
        ).fetchall()
    }


def _column_names(conn: _SQLitePostgresConnection, table_name: str) -> set[str]:
    return {
        row[1]
        for row in conn._sqlite.execute(f"PRAGMA table_info({table_name})").fetchall()
    }


def test_schema_sql_matches_discovered_subdomains_and_crawl_frontier_contract() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    schema_sql = (repo_root / "infra" / "postgres" / "init" / "01-schema.sql").read_text(
        encoding="utf-8"
    )

    assert "CREATE TABLE IF NOT EXISTS discovered_subdomains" in schema_sql
    for col in (
        "subdomain VARCHAR(255) PRIMARY KEY",
        "base_url TEXT NOT NULL",
        "discovery_source VARCHAR(64) NOT NULL",
        "is_alive BOOLEAN NOT NULL DEFAULT TRUE",
        "http_status INT",
        "requires_insecure_ssl BOOLEAN NOT NULL DEFAULT FALSE",
        "is_spa BOOLEAN NOT NULL DEFAULT FALSE",
        "has_sitemap BOOLEAN NOT NULL DEFAULT FALSE",
        "last_probed_at TIMESTAMPTZ",
        "created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()",
        "updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()",
    ):
        assert col in schema_sql
    assert "idx_discovered_subdomains_alive" in schema_sql

    assert "CREATE TABLE IF NOT EXISTS crawl_frontier" in schema_sql
    for col in (
        "doc_id CHAR(64) PRIMARY KEY",
        "canonical_url TEXT UNIQUE NOT NULL",
        "subdomain VARCHAR(255) NOT NULL",
        "depth INT NOT NULL DEFAULT 0 CHECK (depth >= 0)",
        "priority INT NOT NULL DEFAULT 0",
        "discovery_source VARCHAR(32) NOT NULL DEFAULT 'seed'",
        "status VARCHAR(16) NOT NULL DEFAULT 'PENDING' CHECK (status IN ('PENDING', 'LEASED', 'DONE', 'FAILED', 'SKIPPED'))",
        "leased_by VARCHAR(128)",
        "lease_expires_at TIMESTAMPTZ",
        "retry_count INT NOT NULL DEFAULT 0 CHECK (retry_count >= 0)",
        "last_error TEXT",
        "created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()",
        "updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()",
    ):
        assert col in schema_sql

    for index_name in (
        "idx_crawl_frontier_status_subdomain_priority",
        "idx_crawl_frontier_pending_pick",
        "idx_crawl_frontier_lease_expires",
        "idx_crawl_frontier_subdomain_status",
    ):
        assert index_name in schema_sql
    assert "WHERE status = 'PENDING'" in schema_sql

    forbidden_tokens = (
        "USING btree",
        "INCLUDE",
        "JSONB",
        "TEXT[]",
        "DO $$",
        "ALTER COLUMN",
        "COMMENT ON",
        "TRUNCATE",
        "DROP TABLE",
    )
    for stmt in SCHEMA_MIGRATION_STATEMENTS:
        upper_stmt = stmt.upper()
        for token in forbidden_tokens:
            assert token.upper() not in upper_stmt, f"Forbidden token {token!r} in DDL: {stmt}"

    for token in forbidden_tokens:
        assert token.upper() not in schema_sql.upper()

    # Verify the full 01-schema.sql executes cleanly in SQLite 3.53 (after standard fake-PG replacements).
    sqlite_script = (
        schema_sql.replace("DEFAULT NOW()", "DEFAULT CURRENT_TIMESTAMP")
        .replace("BIGSERIAL PRIMARY KEY", "INTEGER PRIMARY KEY AUTOINCREMENT")
    )
    conn = sqlite3.connect(":memory:")
    conn.executescript(sqlite_script)
    tables = {
        row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }
    assert {
        "crawled_documents",
        "crawl_runs",
        "document_links",
        "discovered_subdomains",
        "crawl_frontier",
    } <= tables
    indexes = {
        row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
    }
    assert {
        "idx_discovered_subdomains_alive",
        "idx_crawl_frontier_status_subdomain_priority",
        "idx_crawl_frontier_pending_pick",
        "idx_crawl_frontier_lease_expires",
        "idx_crawl_frontier_subdomain_status",
    } <= indexes


def test_ensure_frontier_schema_and_ensure_schema_once_idempotency() -> None:
    assert len(FRONTIER_SCHEMA_STATEMENTS) >= 7
    for stmt in FRONTIER_SCHEMA_STATEMENTS:
        assert stmt in SCHEMA_MIGRATION_STATEMENTS

    # 1. Calling ensure_frontier_schema twice on an empty DB is idempotent and does not mark full migration done.
    conn = _SQLitePostgresConnection()
    ensure_frontier_schema(conn)
    ensure_frontier_schema(conn)
    assert conn.commit_count == 0
    assert {"discovered_subdomains", "crawl_frontier"} <= _table_names(conn)
    assert {
        "idx_discovered_subdomains_alive",
        "idx_crawl_frontier_status_subdomain_priority",
        "idx_crawl_frontier_pending_pick",
        "idx_crawl_frontier_lease_expires",
        "idx_crawl_frontier_subdomain_status",
    } <= _index_names(conn)
    assert conn not in _MIGRATED_CONNECTIONS

    # 2. ensure_schema_once still runs core migrations afterwards and caches the connection.
    ensure_schema_once(conn)
    assert conn in _MIGRATED_CONNECTIONS
    assert {"crawled_documents", "crawl_runs", "document_links", "discovered_subdomains", "crawl_frontier"} <= _table_names(conn)
    ensure_schema_once(conn)

    # 3. On a fresh connection, ensure_schema_once auto-migrates frontier tables too.
    fresh = _SQLitePostgresConnection()
    ensure_schema_once(fresh)
    assert {"discovered_subdomains", "crawl_frontier"} <= _table_names(fresh)
    assert {
        "idx_discovered_subdomains_alive",
        "idx_crawl_frontier_status_subdomain_priority",
        "idx_crawl_frontier_pending_pick",
        "idx_crawl_frontier_lease_expires",
        "idx_crawl_frontier_subdomain_status",
    } <= _index_names(fresh)


def test_migration_preserves_existing_data_in_documents_links_and_partial_frontier_tables() -> None:
    conn = _SQLitePostgresConnection(
        """
        CREATE TABLE crawled_documents (
            doc_id CHAR(64) PRIMARY KEY,
            canonical_url TEXT UNIQUE NOT NULL,
            subdomain VARCHAR(255) NOT NULL,
            doc_type VARCHAR(16) NOT NULL,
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
            consecutive_failures INT NOT NULL DEFAULT 0,
            sync_status VARCHAR(20) NOT NULL,
            published_at TIMESTAMPTZ,
            crawled_at TIMESTAMPTZ,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE document_links (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_doc_id CHAR(64) NOT NULL,
            target_doc_id CHAR(64),
            target_url TEXT NOT NULL,
            anchor_text TEXT,
            extended_text TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE discovered_subdomains (
            subdomain VARCHAR(255) PRIMARY KEY,
            base_url TEXT NOT NULL,
            discovery_source VARCHAR(64) NOT NULL,
            is_alive BOOLEAN NOT NULL DEFAULT TRUE,
            http_status INT,
            requires_insecure_ssl BOOLEAN NOT NULL DEFAULT FALSE,
            is_spa BOOLEAN NOT NULL DEFAULT FALSE,
            has_sitemap BOOLEAN NOT NULL DEFAULT FALSE,
            last_probed_at TIMESTAMPTZ,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE crawl_frontier (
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
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        """
    )

    doc_id_1 = "1" * 64
    doc_id_2 = "2" * 64
    frontier_id = "3" * 64

    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO crawled_documents (doc_id, canonical_url, subdomain, doc_type, title_raw, sync_status)
            VALUES (%s, %s, %s, %s, %s, %s)
            """,
            (doc_id_1, "https://hust.edu.vn/vi/news/1.html", "hust.edu.vn", "html", "Tin HUST", "SYNCED"),
        )
        cur.execute(
            """
            INSERT INTO document_links (source_doc_id, target_doc_id, target_url, anchor_text, extended_text)
            VALUES (%s, %s, %s, %s, %s)
            """,
            (doc_id_1, doc_id_2, "https://soict.hust.edu.vn/tuyen-sinh.html", "Tuyen sinh", "Tuyen sinh SOICT"),
        )
        cur.execute(
            """
            INSERT INTO discovered_subdomains (subdomain, base_url, discovery_source, is_alive)
            VALUES (%s, %s, %s, %s)
            """,
            ("soict.hust.edu.vn", "https://soict.hust.edu.vn", "seed", 1),
        )
        cur.execute(
            """
            INSERT INTO crawl_frontier (doc_id, canonical_url, subdomain, status)
            VALUES (%s, %s, %s, %s)
            """,
            (frontier_id, "https://soict.hust.edu.vn/dao-tao.html", "soict.hust.edu.vn", "LEASED"),
        )
    conn.commit()

    # Run both frontier-only and full schema migrations multiple times.
    ensure_frontier_schema(conn)
    ensure_schema(conn)
    ensure_frontier_schema(conn)

    assert {
        "subdomain",
        "base_url",
        "discovery_source",
        "is_alive",
        "http_status",
        "requires_insecure_ssl",
        "is_spa",
        "has_sitemap",
        "last_probed_at",
        "created_at",
        "updated_at",
    } <= _column_names(conn, "discovered_subdomains")
    assert {
        "doc_id",
        "canonical_url",
        "subdomain",
        "depth",
        "priority",
        "discovery_source",
        "status",
        "leased_by",
        "lease_expires_at",
        "retry_count",
        "last_error",
        "created_at",
        "updated_at",
    } <= _column_names(conn, "crawl_frontier")

    with conn.cursor() as cur:
        cur.execute("SELECT doc_id, title_raw, sync_status FROM crawled_documents")
        assert cur.fetchall() == [(doc_id_1, "Tin HUST", "SYNCED")]

        cur.execute("SELECT source_doc_id, target_doc_id, target_url, anchor_text FROM document_links")
        assert cur.fetchall() == [
            (doc_id_1, doc_id_2, "https://soict.hust.edu.vn/tuyen-sinh.html", "Tuyen sinh")
        ]

        cur.execute(
            "SELECT subdomain, base_url, discovery_source, is_alive, requires_insecure_ssl, is_spa, has_sitemap FROM discovered_subdomains"
        )
        assert cur.fetchall() == [
            ("soict.hust.edu.vn", "https://soict.hust.edu.vn", "seed", 1, 0, 0, 0)
        ]

        cur.execute(
            "SELECT doc_id, canonical_url, subdomain, depth, priority, discovery_source, status, retry_count FROM crawl_frontier"
        )
        assert cur.fetchall() == [
            (frontier_id, "https://soict.hust.edu.vn/dao-tao.html", "soict.hust.edu.vn", 0, 0, "seed", "LEASED", 0)
        ]


def test_crawl_frontier_and_discovered_subdomains_constraints_and_defaults() -> None:
    conn = _SQLitePostgresConnection()
    ensure_frontier_schema(conn)

    # All 5 valid statuses are accepted and defaults are populated.
    valid_statuses = ("PENDING", "LEASED", "DONE", "FAILED", "SKIPPED")
    with conn.cursor() as cur:
        for idx, status in enumerate(valid_statuses):
            doc_id = f"{idx:064x}"
            cur.execute(
                """
                INSERT INTO crawl_frontier (doc_id, canonical_url, subdomain, status)
                VALUES (%s, %s, %s, %s)
                """,
                (doc_id, f"https://hust.edu.vn/item-{idx}.html", "hust.edu.vn", status),
            )

        cur.execute(
            """
            INSERT INTO crawl_frontier (doc_id, canonical_url, subdomain)
            VALUES (%s, %s, %s)
            """,
            ("f" * 64, "https://hust.edu.vn/default-row.html", "hust.edu.vn"),
        )
        cur.execute(
            """
            SELECT depth, priority, discovery_source, status, retry_count, created_at, updated_at
            FROM crawl_frontier
            WHERE doc_id = %s
            """,
            ("f" * 64,),
        )
        row = cur.fetchone()
        assert row is not None
        assert row[:5] == (0, 0, "seed", "PENDING", 0)
        assert row[5] is not None and row[6] is not None

        cur.execute(
            """
            INSERT INTO discovered_subdomains (subdomain, base_url, discovery_source)
            VALUES (%s, %s, %s)
            """,
            ("hust.edu.vn", "https://hust.edu.vn", "seed"),
        )
        cur.execute(
            """
            SELECT is_alive, requires_insecure_ssl, is_spa, has_sitemap, created_at, updated_at
            FROM discovered_subdomains
            WHERE subdomain = %s
            """,
            ("hust.edu.vn",),
        )
        sub_row = cur.fetchone()
        assert sub_row is not None
        assert sub_row[:4] == (1, 0, 0, 0)
        assert sub_row[4] is not None and sub_row[5] is not None

    # Invalid status, negative depth, negative retry_count, and duplicate URL fail CHECK/UNIQUE.
    with pytest.raises(sqlite3.IntegrityError):
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO crawl_frontier (doc_id, canonical_url, subdomain, status)
                VALUES (%s, %s, %s, %s)
                """,
                ("a" * 64, "https://hust.edu.vn/bad-status.html", "hust.edu.vn", "INVALID_STATE"),
            )

    with pytest.raises(sqlite3.IntegrityError):
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO crawl_frontier (doc_id, canonical_url, subdomain, depth)
                VALUES (%s, %s, %s, %s)
                """,
                ("b" * 64, "https://hust.edu.vn/neg-depth.html", "hust.edu.vn", -1),
            )

    with pytest.raises(sqlite3.IntegrityError):
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO crawl_frontier (doc_id, canonical_url, subdomain, retry_count)
                VALUES (%s, %s, %s, %s)
                """,
                ("c" * 64, "https://hust.edu.vn/neg-retry.html", "hust.edu.vn", -1),
            )

    with pytest.raises(sqlite3.IntegrityError):
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO crawl_frontier (doc_id, canonical_url, subdomain)
                VALUES (%s, %s, %s)
                """,
                ("d" * 64, "https://hust.edu.vn/default-row.html", "hust.edu.vn"),
            )


def test_ensure_frontier_schema_with_dsn_commits_and_closes_managed_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_conn = _SQLitePostgresConnection()
    seen_dsn: list[str | None] = []

    @contextmanager
    def _fake_connect_db(dsn: str | None = None) -> Iterator[_SQLitePostgresConnection]:
        seen_dsn.append(dsn)
        try:
            yield fake_conn
        finally:
            fake_conn.close()

    monkeypatch.setattr(db_module, "connect_db", _fake_connect_db)

    ensure_frontier_schema(dsn="postgresql://u:p@localhost:5432/hust_search")

    assert seen_dsn == ["postgresql://u:p@localhost:5432/hust_search"]
    assert fake_conn.commit_count == 1
    assert fake_conn.closed is True
    assert {"discovered_subdomains", "crawl_frontier"} <= _table_names(fake_conn)


def test_ensure_schema_once_serializes_concurrent_calls_and_caches_pg_dsn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading
    import time

    import psycopg

    class _FakePsycopgInfo:
        def __init__(self, dsn: str) -> None:
            self.dsn = dsn
            self.transaction_status = psycopg.pq.TransactionStatus.IDLE

    class _FakePsycopgConnection(psycopg.Connection):  # type: ignore[type-arg]
        def __init__(self, dsn: str) -> None:
            self._fake_info = _FakePsycopgInfo(dsn)
            self.commits = 0

        @property
        def info(self) -> Any:
            return self._fake_info

        def commit(self) -> None:
            self.commits += 1

    active_ddl = 0
    max_concurrent_ddl = 0
    ddl_calls: list[Any] = []
    state_lock = threading.Lock()

    def slow_ensure_schema(conn: Any = None, *, dsn: str | None = None) -> None:
        nonlocal active_ddl, max_concurrent_ddl
        with state_lock:
            active_ddl += 1
            max_concurrent_ddl = max(max_concurrent_ddl, active_ddl)
        time.sleep(0.02)
        with state_lock:
            active_ddl -= 1
            ddl_calls.append(conn)
        raw = db_module._unwrap_connection(conn)
        _MIGRATED_CONNECTIONS.add(raw)

    test_dsn = "dbname=test_concurrent_schema host=localhost"
    db_module._MIGRATED_PG_DSNS.discard(test_dsn)
    monkeypatch.setattr(db_module, "ensure_schema", slow_ensure_schema)

    conns = [_FakePsycopgConnection(test_dsn) for _ in range(4)]
    try:
        threads = [
            threading.Thread(target=ensure_schema_once, args=(c,))
            for c in conns
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5.0)
        assert not any(t.is_alive() for t in threads)

        assert max_concurrent_ddl == 1
        assert len(ddl_calls) == 1
        assert sum(c.commits for c in conns) == 1
        assert test_dsn in db_module._MIGRATED_PG_DSNS

        # A subsequent connection for the same DSN skips DDL completely
        extra_conn = _FakePsycopgConnection(test_dsn)
        ensure_schema_once(extra_conn)
        assert len(ddl_calls) == 1
        assert extra_conn.commits == 0
    finally:
        db_module._MIGRATED_PG_DSNS.discard(test_dsn)


def test_use_db_rolls_back_and_closes_non_cm_factory_connection_on_error() -> None:
    events: list[str] = []

    class _PlainConnection:
        def commit(self) -> None:
            events.append("commit")

        def rollback(self) -> None:
            events.append("rollback")

        def close(self) -> None:
            events.append("close")

    with pytest.raises(RuntimeError, match="boom"):
        with db_module.use_db(conn_factory=_PlainConnection, ensure_schema=False):
            raise RuntimeError("boom")

    assert events == ["rollback", "close"]


def test_moderation_columns_auto_migrate_preserve_existing_rows_and_enforce_check() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    schema_sql = (repo_root / "infra" / "postgres" / "init" / "01-schema.sql").read_text(
        encoding="utf-8"
    )
    assert "moderation_status VARCHAR(16) NOT NULL DEFAULT 'APPROVED'" in schema_sql
    assert "moderation_score REAL NOT NULL DEFAULT 0" in schema_sql
    assert "moderation_reason TEXT" in schema_sql
    assert "idx_crawled_documents_moderation_status" in schema_sql

    conn = _SQLitePostgresConnection(
        """
        CREATE TABLE crawled_documents (
            doc_id CHAR(64) PRIMARY KEY,
            canonical_url TEXT UNIQUE NOT NULL,
            subdomain VARCHAR(255) NOT NULL,
            doc_type VARCHAR(16) NOT NULL,
            title_raw TEXT,
            content_raw TEXT,
            content_segmented TEXT,
            etag VARCHAR(255),
            last_modified VARCHAR(255),
            content_hash CHAR(64),
            http_status INT,
            is_scanned BOOLEAN NOT NULL DEFAULT FALSE,
            consecutive_failures INT NOT NULL DEFAULT 0,
            sync_status VARCHAR(20) NOT NULL,
            published_at TIMESTAMPTZ,
            crawled_at TIMESTAMPTZ,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        """
    )
    legacy_id = "e" * 64
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO crawled_documents (doc_id, canonical_url, subdomain, doc_type, title_raw, sync_status)
            VALUES (%s, %s, %s, %s, %s, %s)
            """,
            (legacy_id, "https://hust.edu.vn/legacy.html", "hust.edu.vn", "html", "Legacy", "SYNCED"),
        )
    conn.commit()

    ensure_schema(conn)
    ensure_schema(conn)

    cols = _column_names(conn, "crawled_documents")
    assert {"moderation_status", "moderation_score", "moderation_reason"} <= cols
    assert "idx_crawled_documents_moderation_status" in _index_names(conn)

    with conn.cursor() as cur:
        cur.execute(
            "SELECT moderation_status, moderation_score, moderation_reason FROM crawled_documents WHERE doc_id = %s",
            (legacy_id,),
        )
        assert cur.fetchall() == [("APPROVED", 0.0, None)]

    with pytest.raises(sqlite3.IntegrityError):
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO crawled_documents (doc_id, canonical_url, subdomain, doc_type, sync_status, moderation_status)
                VALUES (%s, %s, %s, %s, %s, %s)
                """,
                ("9" * 64, "https://hust.edu.vn/bad-mod.html", "hust.edu.vn", "html", "SYNCED", "UNKNOWN"),
            )
