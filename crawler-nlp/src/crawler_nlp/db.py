from __future__ import annotations

import os
import threading
import weakref
from contextlib import contextmanager
from typing import Any, Iterator

import psycopg

FRONTIER_SCHEMA_STATEMENTS: tuple[str, ...] = (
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
    "ALTER TABLE discovered_subdomains ADD COLUMN IF NOT EXISTS base_url TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE discovered_subdomains ADD COLUMN IF NOT EXISTS discovery_source VARCHAR(64) NOT NULL DEFAULT 'seed'",
    "ALTER TABLE discovered_subdomains ADD COLUMN IF NOT EXISTS is_alive BOOLEAN NOT NULL DEFAULT TRUE",
    "ALTER TABLE discovered_subdomains ADD COLUMN IF NOT EXISTS http_status INT",
    "ALTER TABLE discovered_subdomains ADD COLUMN IF NOT EXISTS requires_insecure_ssl BOOLEAN NOT NULL DEFAULT FALSE",
    "ALTER TABLE discovered_subdomains ADD COLUMN IF NOT EXISTS is_spa BOOLEAN NOT NULL DEFAULT FALSE",
    "ALTER TABLE discovered_subdomains ADD COLUMN IF NOT EXISTS has_sitemap BOOLEAN NOT NULL DEFAULT FALSE",
    "ALTER TABLE discovered_subdomains ADD COLUMN IF NOT EXISTS last_probed_at TIMESTAMPTZ",
    "ALTER TABLE discovered_subdomains ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ",
    "ALTER TABLE discovered_subdomains ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ",
    "CREATE INDEX IF NOT EXISTS idx_discovered_subdomains_alive ON discovered_subdomains (is_alive)",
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
    "ALTER TABLE crawl_frontier ADD COLUMN IF NOT EXISTS canonical_url TEXT",
    "ALTER TABLE crawl_frontier ADD COLUMN IF NOT EXISTS subdomain VARCHAR(255) NOT NULL DEFAULT ''",
    "ALTER TABLE crawl_frontier ADD COLUMN IF NOT EXISTS depth INT NOT NULL DEFAULT 0 CHECK (depth >= 0)",
    "ALTER TABLE crawl_frontier ADD COLUMN IF NOT EXISTS priority INT NOT NULL DEFAULT 0",
    "ALTER TABLE crawl_frontier ADD COLUMN IF NOT EXISTS discovery_source VARCHAR(32) NOT NULL DEFAULT 'seed'",
    "ALTER TABLE crawl_frontier ADD COLUMN IF NOT EXISTS status VARCHAR(16) NOT NULL DEFAULT 'PENDING' CHECK (status IN ('PENDING', 'LEASED', 'DONE', 'FAILED', 'SKIPPED'))",
    "ALTER TABLE crawl_frontier ADD COLUMN IF NOT EXISTS leased_by VARCHAR(128)",
    "ALTER TABLE crawl_frontier ADD COLUMN IF NOT EXISTS lease_expires_at TIMESTAMPTZ",
    "ALTER TABLE crawl_frontier ADD COLUMN IF NOT EXISTS retry_count INT NOT NULL DEFAULT 0 CHECK (retry_count >= 0)",
    "ALTER TABLE crawl_frontier ADD COLUMN IF NOT EXISTS last_error TEXT",
    "ALTER TABLE crawl_frontier ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ",
    "ALTER TABLE crawl_frontier ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ",
    "CREATE INDEX IF NOT EXISTS idx_crawl_frontier_status_subdomain_priority ON crawl_frontier (status, subdomain, priority DESC, depth ASC, created_at ASC)",
    "CREATE INDEX IF NOT EXISTS idx_crawl_frontier_pending_pick ON crawl_frontier (subdomain, priority DESC, depth ASC, created_at ASC) WHERE status = 'PENDING'",
    "CREATE INDEX IF NOT EXISTS idx_crawl_frontier_lease_expires ON crawl_frontier (status, lease_expires_at)",
    "CREATE INDEX IF NOT EXISTS idx_crawl_frontier_subdomain_status ON crawl_frontier (subdomain, status)",
)

_CORE_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS crawled_documents (
        doc_id CHAR(64) PRIMARY KEY,
        canonical_url TEXT UNIQUE NOT NULL,
        subdomain VARCHAR(255) NOT NULL,
        doc_type VARCHAR(16) NOT NULL CHECK (doc_type IN ('html', 'pdf', 'docx', 'doc', 'xlsx', 'pptx', 'txt')),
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
    "CREATE INDEX IF NOT EXISTS idx_crawled_documents_sync_status ON crawled_documents (sync_status)",
    "CREATE INDEX IF NOT EXISTS idx_crawled_documents_subdomain ON crawled_documents (subdomain)",
    "CREATE INDEX IF NOT EXISTS idx_crawled_documents_doc_type ON crawled_documents (doc_type)",
    """
    CREATE TABLE IF NOT EXISTS crawl_runs (
        run_id UUID PRIMARY KEY,
        started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        finished_at TIMESTAMPTZ,
        status VARCHAR(16) NOT NULL CHECK (status IN ('RUNNING', 'COMPLETED', 'FAILED')),
        pages_crawled INT NOT NULL DEFAULT 0 CHECK (pages_crawled >= 0),
        docs_upserted INT NOT NULL DEFAULT 0 CHECK (docs_upserted >= 0),
        docs_deleted INT NOT NULL DEFAULT 0 CHECK (docs_deleted >= 0),
        errors_count INT NOT NULL DEFAULT 0 CHECK (errors_count >= 0)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS document_links (
        id BIGSERIAL PRIMARY KEY,
        source_doc_id CHAR(64) NOT NULL,
        target_doc_id CHAR(64),
        target_url TEXT NOT NULL,
        anchor_text TEXT,
        extended_text TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_document_links_source_doc_id ON document_links (source_doc_id)",
    "CREATE INDEX IF NOT EXISTS idx_document_links_target_doc_id ON document_links (target_doc_id)",
    "CREATE INDEX IF NOT EXISTS idx_document_links_target_url ON document_links (target_url)",
    "ALTER TABLE crawled_documents ADD COLUMN IF NOT EXISTS intro_raw TEXT",
    "ALTER TABLE crawled_documents ADD COLUMN IF NOT EXISTS intro_segmented TEXT",
    "ALTER TABLE crawled_documents ADD COLUMN IF NOT EXISTS inlink_text_raw TEXT",
    "ALTER TABLE crawled_documents ADD COLUMN IF NOT EXISTS structured_search_text TEXT",
)

SCHEMA_MIGRATION_STATEMENTS: tuple[str, ...] = (
    *_CORE_SCHEMA_STATEMENTS,
    *FRONTIER_SCHEMA_STATEMENTS,
)

_MIGRATED_CONNECTIONS: weakref.WeakSet[Any] = weakref.WeakSet()
_MIGRATED_PG_DSNS: set[str] = set()
_SCHEMA_LOCK = threading.RLock()


def _pg_dsn_key(raw_conn: Any) -> str | None:
    """Return a DSN key for real psycopg.Connection instances, or None for test fakes."""
    if not isinstance(raw_conn, psycopg.Connection):
        return None
    try:
        info = raw_conn.info
        dsn_val = getattr(info, "dsn", None)
        return str(dsn_val) if dsn_val else "__psycopg_default__"
    except Exception:
        return None


def get_database_dsn() -> str:
    """Build PostgreSQL connection string from environment variables."""
    if os.getenv("DATABASE_URL"):
        return os.environ["DATABASE_URL"]
    host = os.getenv("POSTGRES_HOST", "localhost")
    port = os.getenv("POSTGRES_PORT", "5432")
    dbname = os.getenv("POSTGRES_DB", "hust_search")
    user = os.getenv("POSTGRES_USER", "hust_search")
    password = os.getenv("POSTGRES_PASSWORD", "changeme_local_dev_only")
    return f"postgresql://{user}:{password}@{host}:{port}/{dbname}"


@contextmanager
def connect_db(dsn: str | None = None) -> Iterator[psycopg.Connection]:
    """Open a PostgreSQL connection with autocommit disabled."""
    conn = psycopg.connect(dsn or get_database_dsn())
    try:
        yield conn
    finally:
        conn.close()


def _unwrap_connection(conn: Any) -> Any:
    conn_dict = getattr(conn, "__dict__", None)
    if (
        isinstance(conn_dict, dict)
        and "_conn" in conn_dict
        and type(conn).__name__ == "_BorrowedConnectionProxy"
    ):
        return conn_dict["_conn"]
    return conn


def _execute_statements(
    conn: Any,
    statements: tuple[str, ...],
    *,
    mark_migrated: bool = False,
) -> None:
    with conn.cursor() as cur:
        for stmt in statements:
            cur.execute(stmt)
    if mark_migrated:
        raw_conn = _unwrap_connection(conn)
        try:
            _MIGRATED_CONNECTIONS.add(raw_conn)
        except TypeError:
            pass


def _apply_migrations(conn: Any) -> None:
    _execute_statements(conn, SCHEMA_MIGRATION_STATEMENTS, mark_migrated=True)


def _run_schema_statements(
    statements: tuple[str, ...],
    conn: Any | None = None,
    *,
    dsn: str | None = None,
    mark_migrated: bool = False,
) -> None:
    with _SCHEMA_LOCK:
        if conn is not None:
            _execute_statements(conn, statements, mark_migrated=mark_migrated)
            return

        with connect_db(dsn) as managed_conn:
            _execute_statements(managed_conn, statements, mark_migrated=mark_migrated)
            managed_conn.commit()


def ensure_schema(conn: Any | None = None, *, dsn: str | None = None) -> None:
    """Idempotently apply PostgreSQL schema for documents, links, and crawl frontier."""
    _run_schema_statements(SCHEMA_MIGRATION_STATEMENTS, conn, dsn=dsn, mark_migrated=True)


def ensure_frontier_schema(conn: Any | None = None, *, dsn: str | None = None) -> None:
    """Idempotently create and migrate discovered_subdomains and crawl_frontier schema."""
    _run_schema_statements(FRONTIER_SCHEMA_STATEMENTS, conn, dsn=dsn, mark_migrated=False)


def ensure_schema_once(conn: Any) -> None:
    """Run ensure_schema at most once per live connection object (and per real PG DSN)."""
    raw_conn = _unwrap_connection(conn)
    pg_dsn = _pg_dsn_key(raw_conn)
    with _SCHEMA_LOCK:
        if pg_dsn is not None and pg_dsn in _MIGRATED_PG_DSNS:
            try:
                _MIGRATED_CONNECTIONS.add(raw_conn)
            except TypeError:
                pass
            return
        try:
            if raw_conn in _MIGRATED_CONNECTIONS:
                return
        except TypeError:
            ensure_schema(conn)
            return

        was_idle = (
            pg_dsn is not None
            and getattr(getattr(raw_conn, "info", None), "transaction_status", None)
            == psycopg.pq.TransactionStatus.IDLE
        )
        ensure_schema(conn)
        if pg_dsn is not None:
            if was_idle:
                # Release AccessExclusiveLock DDL locks immediately before worker queries run.
                raw_conn.commit()
            _MIGRATED_PG_DSNS.add(pg_dsn)
