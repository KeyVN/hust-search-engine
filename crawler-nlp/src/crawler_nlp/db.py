from __future__ import annotations

import os
import weakref
from contextlib import contextmanager
from typing import Any, Iterator

import psycopg

SCHEMA_MIGRATION_STATEMENTS: tuple[str, ...] = (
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

_MIGRATED_CONNECTIONS: weakref.WeakSet[Any] = weakref.WeakSet()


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


def _apply_migrations(conn: Any) -> None:
    with conn.cursor() as cur:
        for stmt in SCHEMA_MIGRATION_STATEMENTS:
            cur.execute(stmt)
    raw_conn = _unwrap_connection(conn)
    try:
        _MIGRATED_CONNECTIONS.add(raw_conn)
    except TypeError:
        pass


def ensure_schema(conn: Any | None = None, *, dsn: str | None = None) -> None:
    """Idempotently apply PostgreSQL schema additions for links and 3-part search fields."""
    if conn is not None:
        _apply_migrations(conn)
        return

    with connect_db(dsn) as managed_conn:
        _apply_migrations(managed_conn)
        managed_conn.commit()


def ensure_schema_once(conn: Any) -> None:
    """Run ensure_schema at most once per live connection object."""
    raw_conn = _unwrap_connection(conn)
    try:
        if raw_conn in _MIGRATED_CONNECTIONS:
            return
    except TypeError:
        ensure_schema(conn)
        return
    ensure_schema(conn)
