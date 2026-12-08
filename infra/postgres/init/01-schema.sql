-- Khởi tạo schema PostgreSQL cho HUST Search Engine (Ticket 01 / ADR-0002)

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
);

CREATE INDEX IF NOT EXISTS idx_crawled_documents_sync_status
    ON crawled_documents (sync_status);

CREATE INDEX IF NOT EXISTS idx_crawled_documents_subdomain
    ON crawled_documents (subdomain);

CREATE INDEX IF NOT EXISTS idx_crawled_documents_doc_type
    ON crawled_documents (doc_type);

CREATE TABLE IF NOT EXISTS crawl_runs (
    run_id UUID PRIMARY KEY,
    started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    finished_at TIMESTAMPTZ,
    status VARCHAR(16) NOT NULL CHECK (status IN ('RUNNING', 'COMPLETED', 'FAILED')),
    pages_crawled INT NOT NULL DEFAULT 0 CHECK (pages_crawled >= 0),
    docs_upserted INT NOT NULL DEFAULT 0 CHECK (docs_upserted >= 0),
    docs_deleted INT NOT NULL DEFAULT 0 CHECK (docs_deleted >= 0),
    errors_count INT NOT NULL DEFAULT 0 CHECK (errors_count >= 0)
);

CREATE TABLE IF NOT EXISTS document_links (
    id BIGSERIAL PRIMARY KEY,
    source_doc_id CHAR(64) NOT NULL,
    target_doc_id CHAR(64),
    target_url TEXT NOT NULL,
    anchor_text TEXT,
    extended_text TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_document_links_source_doc_id
    ON document_links (source_doc_id);

CREATE INDEX IF NOT EXISTS idx_document_links_target_doc_id
    ON document_links (target_doc_id);

CREATE INDEX IF NOT EXISTS idx_document_links_target_url
    ON document_links (target_url);
