from __future__ import annotations

import os
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Callable, Iterator, Sequence

import httpx

import crawler_nlp.db as _db_module
import crawler_nlp.ingest_json as _ingest_json
from crawler_nlp.content_moderator import moderate_document
from crawler_nlp.ingest_json import (
    MAX_BATCH_SIZE,
    load_pending_documents_from_db,
    sync_documents_to_search_service,
)
from crawler_nlp.link_processing import (
    DEFAULT_BOILERPLATE_MAX_DOC_FREQ_RATIO,
    DEFAULT_BOILERPLATE_MIN_SOURCE_DOCS,
    DocumentLinkRecord,
    aggregate_inlink_texts,
    build_three_part_document_fields,
    extract_clean_links_from_source,
    filter_boilerplate_links,
    normalize_inline_text,
    recover_sapo_from_intro,
)
from crawler_nlp.nlp import normalize_and_tokenize

connect_db = _db_module.connect_db
_ORIG_CONNECT_DB = _db_module.connect_db
_ORIG_LOAD_PENDING_DOCS = load_pending_documents_from_db
_ORIG_SYNC_DOCUMENTS = sync_documents_to_search_service

ALLOWED_DOC_TYPES: frozenset[str] = frozenset(
    {"html", "pdf", "docx", "doc", "xlsx", "pptx", "txt"}
)
TERMINAL_CRAWL_RUN_STATUSES: frozenset[str] = frozenset({"COMPLETED", "FAILED"})
DEFAULT_FAILURE_THRESHOLD = 3
DEFAULT_SEARCH_SERVICE_URL = "http://localhost:8080"
DEFAULT_INTERNAL_API_KEY = "changeme_internal_api_key"


class _BorrowedConnectionProxy:
    """Expose cursor() of a caller-owned connection while ignoring commit/close."""

    def __init__(self, conn: Any) -> None:
        self._conn = conn

    def cursor(self, *args: Any, **kwargs: Any) -> Any:
        return self._conn.cursor(*args, **kwargs)

    def commit(self) -> None:
        return None

    def close(self) -> None:
        return None

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)


@contextmanager
def _use_db(
    *,
    dsn: str | None = None,
    conn: Any | None = None,
    conn_factory: Callable[[], Any] | None = None,
) -> Iterator[Any]:
    """Yield a DB connection via shared db.use_db while honoring crawl_sync.connect_db patches."""
    connector = connect_db if connect_db is not _ORIG_CONNECT_DB else None
    with _db_module.use_db(
        dsn=dsn,
        conn=conn,
        conn_factory=conn_factory,
        ensure_schema=True,
        commit=True,
        connect_fn=connector,
    ) as managed_conn:
        yield managed_conn


@contextmanager
def _bridge_ingest_db(
    *,
    conn: Any | None = None,
    conn_factory: Callable[[], Any] | None = None,
) -> Iterator[None]:
    """Temporarily route ingest_json DB helpers through caller connection/overrides."""
    prev_ingest_connect = _ingest_json.connect_db
    override: Callable[[str | None], Any] | None = None

    if conn is not None:
        @contextmanager
        def _borrowed_connect(_dsn: str | None = None) -> Iterator[Any]:
            yield _BorrowedConnectionProxy(conn)

        override = _borrowed_connect
    elif conn_factory is not None:
        @contextmanager
        def _factory_connect(_dsn: str | None = None) -> Iterator[Any]:
            with _db_module.open_from_factory(conn_factory) as managed_conn:
                yield managed_conn

        override = _factory_connect
    elif connect_db is not _ORIG_CONNECT_DB:
        override = connect_db
    elif (
        _db_module.connect_db is not _ORIG_CONNECT_DB
        and _ingest_json.connect_db is _ORIG_CONNECT_DB
    ):
        override = _db_module.connect_db

    if override is None:
        yield
        return

    _ingest_json.connect_db = override
    try:
        yield
    finally:
        _ingest_json.connect_db = prev_ingest_connect


def _strip_optional(value: str | None) -> str | None:
    return value.strip() if isinstance(value, str) else value


def _validate_batch_size(batch_size: int) -> None:
    if not (1 <= batch_size <= MAX_BATCH_SIZE):
        raise ValueError(
            f"batch_size must be between 1 and {MAX_BATCH_SIZE}, got {batch_size}"
        )


def create_crawl_run(
    *,
    dsn: str | None = None,
    conn: Any | None = None,
    conn_factory: Callable[[], Any] | None = None,
) -> str:
    """Create a new crawl_runs record with status='RUNNING' and return its UUID string."""
    run_id = str(uuid.uuid4())
    with _use_db(dsn=dsn, conn=conn, conn_factory=conn_factory) as db_conn:
        with db_conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO crawl_runs (
                    run_id,
                    started_at,
                    status,
                    pages_crawled,
                    docs_upserted,
                    docs_deleted,
                    errors_count
                ) VALUES (%s, NOW(), 'RUNNING', 0, 0, 0, 0)
                """,
                (run_id,),
            )
    return run_id


def finish_crawl_run(
    run_id: str,
    *,
    status: str,
    pages_crawled: int,
    docs_upserted: int,
    docs_deleted: int,
    errors_count: int,
    dsn: str | None = None,
    conn: Any | None = None,
    conn_factory: Callable[[], Any] | None = None,
) -> None:
    """Finalize a crawl_runs record with completion status and execution counters."""
    clean_run_id = str(run_id).strip()
    if not clean_run_id:
        raise ValueError("run_id must not be blank")
    if status not in TERMINAL_CRAWL_RUN_STATUSES:
        raise ValueError(
            f"status must be one of {sorted(TERMINAL_CRAWL_RUN_STATUSES)}, got {status!r}"
        )
    for field_name, value in (
        ("pages_crawled", pages_crawled),
        ("docs_upserted", docs_upserted),
        ("docs_deleted", docs_deleted),
        ("errors_count", errors_count),
    ):
        if value < 0:
            raise ValueError(f"{field_name} must be >= 0, got {value}")

    with _use_db(dsn=dsn, conn=conn, conn_factory=conn_factory) as db_conn:
        with db_conn.cursor() as cur:
            cur.execute(
                """
                UPDATE crawl_runs
                SET finished_at = NOW(),
                    status = %s,
                    pages_crawled = %s,
                    docs_upserted = %s,
                    docs_deleted = %s,
                    errors_count = %s
                WHERE run_id = %s
                """,
                (
                    status,
                    pages_crawled,
                    docs_upserted,
                    docs_deleted,
                    errors_count,
                    clean_run_id,
                ),
            )


def load_known_url_states(
    *,
    dsn: str | None = None,
    conn: Any | None = None,
    conn_factory: Callable[[], Any] | None = None,
) -> dict[str, dict[str, Any]]:
    """Load persisted crawled_documents metadata keyed by canonical_url."""
    states: dict[str, dict[str, Any]] = {}
    with _use_db(dsn=dsn, conn=conn, conn_factory=conn_factory) as db_conn:
        with db_conn.cursor() as cur:
            cur.execute(
                """
                SELECT canonical_url,
                       doc_id,
                       etag,
                       last_modified,
                       content_hash,
                       consecutive_failures,
                       sync_status
                FROM crawled_documents
                """
            )
            for row in cur.fetchall():
                (
                    canonical_url,
                    doc_id,
                    etag,
                    last_modified,
                    content_hash,
                    consecutive_failures,
                    sync_status,
                ) = row
                states[canonical_url] = {
                    "doc_id": str(doc_id).strip(),
                    "etag": etag,
                    "last_modified": last_modified,
                    "content_hash": _strip_optional(content_hash),
                    "consecutive_failures": int(consecutive_failures or 0),
                    "sync_status": sync_status,
                }
    return states


_UPSERT_CRAWLED_DOC_SQL = """
INSERT INTO crawled_documents (
    doc_id,
    canonical_url,
    subdomain,
    doc_type,
    title_raw,
    intro_raw,
    intro_segmented,
    inlink_text_raw,
    structured_search_text,
    content_raw,
    content_segmented,
    etag,
    last_modified,
    content_hash,
    http_status,
    is_scanned,
    consecutive_failures,
    sync_status,
    moderation_status,
    moderation_score,
    moderation_reason,
    published_at,
    crawled_at,
    updated_at
) VALUES (
    %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 0, 'PENDING_UPSERT', 'APPROVED', %s, NULL, %s, %s, NOW()
)
ON CONFLICT (doc_id) DO UPDATE SET
    canonical_url = EXCLUDED.canonical_url,
    subdomain = EXCLUDED.subdomain,
    doc_type = EXCLUDED.doc_type,
    title_raw = EXCLUDED.title_raw,
    intro_raw = EXCLUDED.intro_raw,
    intro_segmented = EXCLUDED.intro_segmented,
    inlink_text_raw = EXCLUDED.inlink_text_raw,
    structured_search_text = EXCLUDED.structured_search_text,
    content_raw = EXCLUDED.content_raw,
    content_segmented = EXCLUDED.content_segmented,
    etag = EXCLUDED.etag,
    last_modified = EXCLUDED.last_modified,
    content_hash = EXCLUDED.content_hash,
    http_status = EXCLUDED.http_status,
    is_scanned = EXCLUDED.is_scanned,
    consecutive_failures = 0,
    sync_status = 'PENDING_UPSERT',
    moderation_status = 'APPROVED',
    moderation_score = EXCLUDED.moderation_score,
    moderation_reason = NULL,
    published_at = EXCLUDED.published_at,
    crawled_at = EXCLUDED.crawled_at,
    updated_at = NOW()
"""

_UPSERT_MODERATED_DOC_SQL = """
INSERT INTO crawled_documents (
    doc_id,
    canonical_url,
    subdomain,
    doc_type,
    title_raw,
    content_hash,
    etag,
    last_modified,
    http_status,
    is_scanned,
    consecutive_failures,
    sync_status,
    moderation_status,
    moderation_score,
    moderation_reason,
    published_at,
    crawled_at,
    updated_at
) VALUES (
    %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 0, 'DELETED', %s, %s, %s, %s, %s, NOW()
)
ON CONFLICT (doc_id) DO UPDATE SET
    canonical_url = EXCLUDED.canonical_url,
    subdomain = EXCLUDED.subdomain,
    doc_type = EXCLUDED.doc_type,
    title_raw = EXCLUDED.title_raw,
    content_hash = EXCLUDED.content_hash,
    etag = EXCLUDED.etag,
    last_modified = EXCLUDED.last_modified,
    http_status = EXCLUDED.http_status,
    is_scanned = EXCLUDED.is_scanned,
    sync_status = CASE
        WHEN crawled_documents.sync_status = 'DELETED' THEN 'DELETED'
        ELSE 'PENDING_DELETE'
    END,
    moderation_status = EXCLUDED.moderation_status,
    moderation_score = EXCLUDED.moderation_score,
    moderation_reason = EXCLUDED.moderation_reason,
    published_at = EXCLUDED.published_at,
    crawled_at = EXCLUDED.crawled_at,
    updated_at = NOW()
"""

_INSERT_LINK_SQL = """
INSERT INTO document_links (
    source_doc_id,
    target_doc_id,
    target_url,
    anchor_text,
    extended_text
) VALUES (%s, %s, %s, %s, %s)
"""


def _load_clean_inlink_texts(
    cur: Any,
    target_doc_ids: Sequence[str] | None = None,
    *,
    max_doc_freq_ratio: float = DEFAULT_BOILERPLATE_MAX_DOC_FREQ_RATIO,
    min_source_docs: int = DEFAULT_BOILERPLATE_MIN_SOURCE_DOCS,
) -> dict[str, str]:
    clean_targets = (
        sorted({doc_id.strip() for doc_id in target_doc_ids if doc_id and doc_id.strip()})
        if target_doc_ids is not None
        else None
    )
    if clean_targets is not None and not clean_targets:
        return {}

    cur.execute(
        """
        SELECT COUNT(DISTINCT dl.source_doc_id)
        FROM document_links dl
        LEFT JOIN crawled_documents src ON src.doc_id = dl.source_doc_id
        WHERE (src.doc_id IS NULL OR COALESCE(src.moderation_status, 'APPROVED') = 'APPROVED')
        """
    )
    total_row = cur.fetchone()
    total_source_docs = int(total_row[0]) if total_row and total_row[0] is not None else 0
    if total_source_docs == 0:
        return {}

    if clean_targets is not None and total_source_docs < min_source_docs:
        cur.execute(
            """
            SELECT dl.source_doc_id, dl.target_doc_id, dl.target_url, dl.anchor_text, dl.extended_text
            FROM document_links dl
            LEFT JOIN crawled_documents src ON src.doc_id = dl.source_doc_id
            WHERE dl.target_doc_id = ANY(%s)
              AND (src.doc_id IS NULL OR COALESCE(src.moderation_status, 'APPROVED') = 'APPROVED')
            """,
            (clean_targets,),
        )
    else:
        cur.execute(
            """
            SELECT dl.source_doc_id, dl.target_doc_id, dl.target_url, dl.anchor_text, dl.extended_text
            FROM document_links dl
            LEFT JOIN crawled_documents src ON src.doc_id = dl.source_doc_id
            WHERE (src.doc_id IS NULL OR COALESCE(src.moderation_status, 'APPROVED') = 'APPROVED')
            """
        )

    all_links = [
        DocumentLinkRecord(
            source_doc_id=str(row[0]).strip(),
            target_doc_id=str(row[1]).strip() if row[1] else "",
            target_url=str(row[2]).strip(),
            anchor_text=str(row[3] or ""),
            extended_text=str(row[4] or ""),
        )
        for row in cur.fetchall()
        if row and row[0] and row[2]
    ]
    if not all_links:
        return {}

    filtered_links = filter_boilerplate_links(
        all_links,
        total_source_docs=total_source_docs,
        max_doc_freq_ratio=max_doc_freq_ratio,
        min_source_docs=min_source_docs,
        apply_junk_filter=True,
    )
    if clean_targets is not None:
        target_set = set(clean_targets)
        filtered_links = [link for link in filtered_links if link.target_doc_id in target_set]
    return aggregate_inlink_texts(filtered_links)


def _refresh_inlinks_in_conn(
    db_conn: Any,
    target_doc_ids: Sequence[str] | None = None,
    *,
    max_doc_freq_ratio: float = DEFAULT_BOILERPLATE_MAX_DOC_FREQ_RATIO,
    min_source_docs: int = DEFAULT_BOILERPLATE_MIN_SOURCE_DOCS,
) -> int:
    clean_targets: list[str] | None = None
    if target_doc_ids is not None:
        clean_targets = sorted({doc_id.strip() for doc_id in target_doc_ids if doc_id and doc_id.strip()})
        if not clean_targets:
            return 0

    with db_conn.cursor() as cur:
        if clean_targets is not None:
            cur.execute(
                """
                SELECT doc_id, title_raw, intro_raw, intro_segmented, inlink_text_raw,
                       structured_search_text, content_raw
                FROM crawled_documents
                WHERE doc_id = ANY(%s)
                  AND sync_status NOT IN ('PENDING_DELETE', 'DELETED')
                  AND COALESCE(moderation_status, 'APPROVED') = 'APPROVED'
                """,
                (clean_targets,),
            )
        else:
            cur.execute(
                """
                SELECT doc_id, title_raw, intro_raw, intro_segmented, inlink_text_raw,
                       structured_search_text, content_raw
                FROM crawled_documents
                WHERE sync_status NOT IN ('PENDING_DELETE', 'DELETED')
                  AND COALESCE(moderation_status, 'APPROVED') = 'APPROVED'
                  AND (
                    (inlink_text_raw IS NOT NULL AND inlink_text_raw <> '')
                    OR doc_id IN (
                        SELECT DISTINCT target_doc_id
                        FROM document_links
                        WHERE target_doc_id IS NOT NULL
                    )
                  )
                """
            )
        rows = cur.fetchall()
        if not rows:
            return 0

        row_doc_ids = [str(row[0]).strip() for row in rows if row and row[0]]
        new_inlinks = _load_clean_inlink_texts(
            cur,
            row_doc_ids,
            max_doc_freq_ratio=max_doc_freq_ratio,
            min_source_docs=min_source_docs,
        )

        updated_count = 0
        for row in rows:
            (
                raw_doc_id,
                title_raw,
                intro_raw,
                intro_segmented,
                old_inlink_raw,
                structured_search_text,
                content_raw,
            ) = row
            clean_id = str(raw_doc_id).strip()
            old_inlink = normalize_inline_text(old_inlink_raw or "")
            new_inlink = new_inlinks.get(clean_id, "")
            needs_backfill = bool(new_inlink) and (
                intro_segmented is None or structured_search_text is None
            )
            if new_inlink == old_inlink and not needs_backfill:
                continue

            sapo = recover_sapo_from_intro(intro_raw, old_inlink)
            existing_content = content_raw or ""
            body_raw = (
                ""
                if (old_inlink and normalize_inline_text(existing_content) == old_inlink)
                else existing_content
            )
            fields = build_three_part_document_fields(
                title_raw=title_raw or "",
                sapo=sapo,
                body_raw=body_raw,
                inlink_text_raw=new_inlink,
                tokenizer=normalize_and_tokenize,
            )
            effective_content_raw = body_raw if body_raw.strip() else fields.content_raw
            cur.execute(
                """
                UPDATE crawled_documents
                SET intro_raw = %s,
                    intro_segmented = %s,
                    inlink_text_raw = %s,
                    structured_search_text = %s,
                    content_raw = %s,
                    content_segmented = %s,
                    sync_status = 'PENDING_UPSERT',
                    updated_at = NOW()
                WHERE doc_id = %s
                """,
                (
                    fields.intro_raw,
                    fields.intro_segmented,
                    fields.inlink_text_raw,
                    fields.structured_search_text,
                    effective_content_raw,
                    fields.content_segmented,
                    clean_id,
                ),
            )
            updated_count += 1
        return updated_count


def _save_document_links_in_conn(
    db_conn: Any,
    source_doc_id: str,
    links: Sequence[Any],
    *,
    apply_noise_filter: bool = True,
    refresh_targets: bool = True,
    max_doc_freq_ratio: float = DEFAULT_BOILERPLATE_MAX_DOC_FREQ_RATIO,
    min_source_docs: int = DEFAULT_BOILERPLATE_MIN_SOURCE_DOCS,
) -> int:
    clean_source_id = source_doc_id.strip()
    if not clean_source_id:
        raise ValueError("source_doc_id must not be blank")

    clean_links = extract_clean_links_from_source(
        clean_source_id,
        links,
        apply_junk_filter=apply_noise_filter,
    )
    new_sig = {
        (link.target_doc_id, link.target_url, link.anchor_text, link.extended_text)
        for link in clean_links
    }

    with db_conn.cursor() as cur:
        cur.execute(
            """
            SELECT target_doc_id, target_url, anchor_text, extended_text
            FROM document_links
            WHERE source_doc_id = %s
            """,
            (clean_source_id,),
        )
        existing_rows = cur.fetchall()
        old_sig = {
            (
                str(r[0]).strip() if r[0] else "",
                str(r[1]).strip(),
                str(r[2] or ""),
                str(r[3] or ""),
            )
            for r in existing_rows
        }
        if old_sig == new_sig:
            return len(clean_links)

        old_targets = {entry[0] for entry in old_sig if entry[0]}
        cur.execute("DELETE FROM document_links WHERE source_doc_id = %s", (clean_source_id,))
        if clean_links:
            cur.executemany(
                _INSERT_LINK_SQL,
                [
                    (
                        link.source_doc_id,
                        link.target_doc_id,
                        link.target_url,
                        link.anchor_text,
                        link.extended_text,
                    )
                    for link in clean_links
                ],
            )

    if refresh_targets:
        affected_targets = sorted(old_targets | {link.target_doc_id for link in clean_links})
        if affected_targets:
            _refresh_inlinks_in_conn(
                db_conn,
                affected_targets,
                max_doc_freq_ratio=max_doc_freq_ratio,
                min_source_docs=min_source_docs,
            )

    return len(clean_links)


def save_document_links(
    source_doc_id: str,
    links: Sequence[Any],
    *,
    apply_noise_filter: bool = True,
    refresh_targets: bool = True,
    max_doc_freq_ratio: float = DEFAULT_BOILERPLATE_MAX_DOC_FREQ_RATIO,
    min_source_docs: int = DEFAULT_BOILERPLATE_MIN_SOURCE_DOCS,
    dsn: str | None = None,
    conn: Any | None = None,
    conn_factory: Callable[[], Any] | None = None,
) -> int:
    """Idempotently replace outgoing links for source_doc_id and enrich targets."""
    with _use_db(dsn=dsn, conn=conn, conn_factory=conn_factory) as db_conn:
        return _save_document_links_in_conn(
            db_conn,
            source_doc_id,
            links,
            apply_noise_filter=apply_noise_filter,
            refresh_targets=refresh_targets,
            max_doc_freq_ratio=max_doc_freq_ratio,
            min_source_docs=min_source_docs,
        )


def refresh_inlinks_for_documents(
    target_doc_ids: Sequence[str] | None = None,
    *,
    max_doc_freq_ratio: float = DEFAULT_BOILERPLATE_MAX_DOC_FREQ_RATIO,
    min_source_docs: int = DEFAULT_BOILERPLATE_MIN_SOURCE_DOCS,
    dsn: str | None = None,
    conn: Any | None = None,
    conn_factory: Callable[[], Any] | None = None,
) -> int:
    """Recompute filtered inlink_text_raw and 3-part fields for target documents."""
    with _use_db(dsn=dsn, conn=conn, conn_factory=conn_factory) as db_conn:
        return _refresh_inlinks_in_conn(
            db_conn,
            target_doc_ids,
            max_doc_freq_ratio=max_doc_freq_ratio,
            min_source_docs=min_source_docs,
        )


def _delete_bidirectional_links_in_conn(
    db_conn: Any,
    doc_id: str,
    *,
    max_doc_freq_ratio: float = DEFAULT_BOILERPLATE_MAX_DOC_FREQ_RATIO,
    min_source_docs: int = DEFAULT_BOILERPLATE_MIN_SOURCE_DOCS,
) -> None:
    """Remove all document_links referencing doc_id as source OR target and refresh affected targets."""
    clean_id = doc_id.strip()
    if not clean_id:
        return
    with db_conn.cursor() as cur:
        cur.execute(
            """
            SELECT DISTINCT target_doc_id
            FROM document_links
            WHERE source_doc_id = %s
              AND target_doc_id IS NOT NULL
            """,
            (clean_id,),
        )
        affected_targets = [
            str(row[0]).strip()
            for row in cur.fetchall()
            if row and row[0] and str(row[0]).strip() != clean_id
        ]
        cur.execute(
            "DELETE FROM document_links WHERE source_doc_id = %s OR target_doc_id = %s",
            (clean_id, clean_id),
        )
    if affected_targets:
        _refresh_inlinks_in_conn(
            db_conn,
            affected_targets,
            max_doc_freq_ratio=max_doc_freq_ratio,
            min_source_docs=min_source_docs,
        )


def upsert_crawled_document(
    doc_id: str,
    canonical_url: str,
    subdomain: str,
    doc_type: str,
    title_raw: str | None,
    content_raw: str | None,
    content_hash: str,
    etag: str | None = None,
    last_modified: str | None = None,
    http_status: int = 200,
    is_scanned: bool = False,
    published_at: datetime | None = None,
    crawled_at: datetime | None = None,
    *,
    sapo: str | None = None,
    outlinks: Sequence[Any] | None = None,
    external_outlinks: Sequence[str] | None = None,
    run_moderation: bool = True,
    max_doc_freq_ratio: float = DEFAULT_BOILERPLATE_MAX_DOC_FREQ_RATIO,
    min_source_docs: int = DEFAULT_BOILERPLATE_MIN_SOURCE_DOCS,
    dsn: str | None = None,
    conn: Any | None = None,
    conn_factory: Callable[[], Any] | None = None,
) -> str:
    """Persist a crawled document after content moderation, skipping re-tokenization if unchanged.

    Returns 'MODERATED_REJECTED' or 'MODERATED_QUARANTINED' when blocked by content moderation
    (never moves sync_status to PENDING_UPSERT and deletes bidirectional document_links);
    'UNCHANGED' if an existing SYNCED row matches content_hash; otherwise upserts as
    PENDING_UPSERT and returns 'UPSERTED'.
    """
    clean_doc_id = doc_id.strip()
    clean_url = canonical_url.strip()
    clean_subdomain = subdomain.strip().lower()
    clean_doc_type = doc_type.strip().lower()
    clean_hash = content_hash.strip()

    if not clean_doc_id:
        raise ValueError("doc_id must not be blank")
    if not clean_url:
        raise ValueError("canonical_url must not be blank")
    if not clean_subdomain:
        raise ValueError("subdomain must not be blank")
    if clean_doc_type not in ALLOWED_DOC_TYPES:
        raise ValueError(
            f"doc_type must be one of {sorted(ALLOWED_DOC_TYPES)}, got {doc_type!r}"
        )
    if not clean_hash:
        raise ValueError("content_hash must not be blank")
    if http_status is None or not (200 <= int(http_status) <= 299):
        return "SKIPPED_NON_2XX"

    effective_crawled_at = crawled_at or datetime.now(timezone.utc)
    effective_sapo = normalize_inline_text(sapo) if sapo is not None else ""
    raw_body = content_raw or ""
    moderation_score = 0.0

    if run_moderation:
        combined_outlinks: list[Any] = []
        if outlinks:
            combined_outlinks.extend(outlinks)
        if external_outlinks:
            combined_outlinks.extend(external_outlinks)
        mod_result = moderate_document(
            url=clean_url,
            title=title_raw or "",
            intro=effective_sapo,
            content=raw_body,
            outlinks=combined_outlinks,
        )
        moderation_score = mod_result.score
        if mod_result.is_blocked:
            reason_str = "; ".join(mod_result.reasons)[:1000] if mod_result.reasons else None
            with _use_db(dsn=dsn, conn=conn, conn_factory=conn_factory) as db_conn:
                with db_conn.cursor() as cur:
                    cur.execute(
                        _UPSERT_MODERATED_DOC_SQL,
                        (
                            clean_doc_id,
                            clean_url,
                            clean_subdomain,
                            clean_doc_type,
                            title_raw,
                            clean_hash,
                            etag,
                            last_modified,
                            http_status,
                            bool(is_scanned),
                            mod_result.status,
                            mod_result.score,
                            reason_str,
                            published_at,
                            effective_crawled_at,
                        ),
                    )
                _delete_bidirectional_links_in_conn(
                    db_conn,
                    clean_doc_id,
                    max_doc_freq_ratio=max_doc_freq_ratio,
                    min_source_docs=min_source_docs,
                )
            return f"MODERATED_{mod_result.status}"

    with _use_db(dsn=dsn, conn=conn, conn_factory=conn_factory) as db_conn:
        with db_conn.cursor() as cur:
            cur.execute(
                """
                SELECT content_hash, sync_status
                FROM crawled_documents
                WHERE doc_id = %s
                """,
                (clean_doc_id,),
            )
            existing = cur.fetchone()
            if existing is not None:
                existing_hash, existing_status = existing
                if (
                    _strip_optional(existing_hash) == clean_hash
                    and existing_status == "SYNCED"
                ):
                    cur.execute(
                        """
                        UPDATE crawled_documents
                        SET crawled_at = %s,
                            http_status = %s,
                            etag = %s,
                            last_modified = %s,
                            consecutive_failures = 0,
                            moderation_status = 'APPROVED',
                            moderation_score = %s,
                            moderation_reason = NULL,
                            updated_at = NOW()
                        WHERE doc_id = %s
                        """,
                        (
                            effective_crawled_at,
                            http_status,
                            etag,
                            last_modified,
                            moderation_score,
                            clean_doc_id,
                        ),
                    )
                    if outlinks is not None:
                        _save_document_links_in_conn(
                            db_conn,
                            clean_doc_id,
                            outlinks,
                            max_doc_freq_ratio=max_doc_freq_ratio,
                            min_source_docs=min_source_docs,
                        )
                    return "UNCHANGED"

            inlink_map = _load_clean_inlink_texts(
                cur,
                [clean_doc_id],
                max_doc_freq_ratio=max_doc_freq_ratio,
                min_source_docs=min_source_docs,
            )
            inlink_text_raw = inlink_map.get(clean_doc_id, "")
            fields = build_three_part_document_fields(
                title_raw=title_raw or "",
                sapo=effective_sapo,
                body_raw=raw_body,
                inlink_text_raw=inlink_text_raw,
                tokenizer=normalize_and_tokenize,
            )
            effective_content_raw = raw_body if raw_body.strip() else fields.content_raw
            cur.execute(
                _UPSERT_CRAWLED_DOC_SQL,
                (
                    clean_doc_id,
                    clean_url,
                    clean_subdomain,
                    clean_doc_type,
                    title_raw,
                    fields.intro_raw,
                    fields.intro_segmented,
                    fields.inlink_text_raw,
                    fields.structured_search_text,
                    effective_content_raw,
                    fields.content_segmented,
                    etag,
                    last_modified,
                    clean_hash,
                    http_status,
                    bool(is_scanned),
                    moderation_score,
                    published_at,
                    effective_crawled_at,
                ),
            )
        if outlinks is not None:
            _save_document_links_in_conn(
                db_conn,
                clean_doc_id,
                outlinks,
                max_doc_freq_ratio=max_doc_freq_ratio,
                min_source_docs=min_source_docs,
            )
        return "UPSERTED"


def record_not_modified(
    doc_id: str,
    *,
    etag: str | None = None,
    last_modified: str | None = None,
    crawled_at: datetime | None = None,
    dsn: str | None = None,
    conn: Any | None = None,
    conn_factory: Callable[[], Any] | None = None,
) -> None:
    """Record a 304 Not Modified response without altering sync_status."""
    clean_doc_id = doc_id.strip()
    if not clean_doc_id:
        raise ValueError("doc_id must not be blank")

    effective_crawled_at = crawled_at or datetime.now(timezone.utc)
    with _use_db(dsn=dsn, conn=conn, conn_factory=conn_factory) as db_conn:
        with db_conn.cursor() as cur:
            cur.execute(
                """
                UPDATE crawled_documents
                SET consecutive_failures = 0,
                    http_status = 304,
                    etag = COALESCE(%s, etag),
                    last_modified = COALESCE(%s, last_modified),
                    crawled_at = %s,
                    updated_at = NOW()
                WHERE doc_id = %s
                """,
                (etag, last_modified, effective_crawled_at, clean_doc_id),
            )


def record_gone(
    doc_id: str,
    *,
    http_status: int = 404,
    dsn: str | None = None,
    conn: Any | None = None,
    conn_factory: Callable[[], Any] | None = None,
) -> bool:
    """Mark an existing non-DELETED document as PENDING_DELETE on 404/410."""
    clean_doc_id = doc_id.strip()
    if not clean_doc_id:
        return False

    with _use_db(dsn=dsn, conn=conn, conn_factory=conn_factory) as db_conn:
        with db_conn.cursor() as cur:
            cur.execute(
                "SELECT sync_status FROM crawled_documents WHERE doc_id = %s",
                (clean_doc_id,),
            )
            row = cur.fetchone()
            if row is None or row[0] == "DELETED":
                return False

            cur.execute(
                """
                UPDATE crawled_documents
                SET sync_status = 'PENDING_DELETE',
                    http_status = %s,
                    updated_at = NOW()
                WHERE doc_id = %s
                  AND sync_status <> 'DELETED'
                """,
                (http_status, clean_doc_id),
            )
            return True


def record_transient_failure(
    doc_id: str,
    *,
    http_status: int | None = None,
    failure_threshold: int = DEFAULT_FAILURE_THRESHOLD,
    dsn: str | None = None,
    conn: Any | None = None,
    conn_factory: Callable[[], Any] | None = None,
) -> tuple[int, bool]:
    """Increment consecutive_failures; transition to PENDING_DELETE at threshold."""
    if failure_threshold < 1:
        raise ValueError(f"failure_threshold must be >= 1, got {failure_threshold}")

    clean_doc_id = doc_id.strip()
    if not clean_doc_id:
        return (0, False)

    with _use_db(dsn=dsn, conn=conn, conn_factory=conn_factory) as db_conn:
        with db_conn.cursor() as cur:
            cur.execute(
                """
                SELECT consecutive_failures, sync_status
                FROM crawled_documents
                WHERE doc_id = %s
                """,
                (clean_doc_id,),
            )
            row = cur.fetchone()
            if row is None:
                return (0, False)

            current_failures, current_status = row
            if current_status == "DELETED":
                return (int(current_failures or 0), False)

            new_failures = int(current_failures or 0) + 1
            marked_for_delete = new_failures >= failure_threshold
            if marked_for_delete:
                cur.execute(
                    """
                    UPDATE crawled_documents
                    SET consecutive_failures = %s,
                        sync_status = 'PENDING_DELETE',
                        http_status = COALESCE(%s, http_status),
                        updated_at = NOW()
                    WHERE doc_id = %s
                      AND sync_status <> 'DELETED'
                    """,
                    (new_failures, http_status, clean_doc_id),
                )
            else:
                cur.execute(
                    """
                    UPDATE crawled_documents
                    SET consecutive_failures = %s,
                        http_status = COALESCE(%s, http_status),
                        updated_at = NOW()
                    WHERE doc_id = %s
                      AND sync_status <> 'DELETED'
                    """,
                    (new_failures, http_status, clean_doc_id),
                )
            return (new_failures, marked_for_delete)


def load_pending_deletes_from_db(
    *,
    dsn: str | None = None,
    conn: Any | None = None,
    conn_factory: Callable[[], Any] | None = None,
) -> list[str]:
    """Load doc_ids marked PENDING_DELETE from PostgreSQL ordered oldest-first."""
    with _use_db(dsn=dsn, conn=conn, conn_factory=conn_factory) as db_conn:
        with db_conn.cursor() as cur:
            cur.execute(
                """
                SELECT doc_id
                FROM crawled_documents
                WHERE sync_status = 'PENDING_DELETE'
                ORDER BY updated_at ASC
                """
            )
            return [
                str(row[0]).strip()
                for row in cur.fetchall()
                if row and row[0] and str(row[0]).strip()
            ]


def _chunk_delete_batches(
    doc_ids: Sequence[str],
    batch_size: int = MAX_BATCH_SIZE,
) -> list[list[str]]:
    _validate_batch_size(batch_size)
    unique_ids = list(
        dict.fromkeys(
            doc_id.strip()
            for doc_id in doc_ids
            if isinstance(doc_id, str) and doc_id.strip()
        )
    )
    return [unique_ids[i : i + batch_size] for i in range(0, len(unique_ids), batch_size)]


def _mark_documents_deleted(
    doc_ids: Sequence[str],
    *,
    dsn: str | None = None,
    conn: Any | None = None,
    conn_factory: Callable[[], Any] | None = None,
) -> None:
    id_list = [doc_id.strip() for doc_id in doc_ids if doc_id and doc_id.strip()]
    if not id_list:
        return
    with _use_db(dsn=dsn, conn=conn, conn_factory=conn_factory) as db_conn:
        with db_conn.cursor() as cur:
            cur.execute(
                """
                UPDATE crawled_documents
                SET sync_status = 'DELETED',
                    updated_at = NOW()
                WHERE doc_id = ANY(%s)
                """,
                (id_list,),
            )


def sync_pending_deletes_to_search_service(
    doc_ids: Sequence[str],
    *,
    search_service_base_url: str,
    internal_api_key: str,
    batch_size: int = MAX_BATCH_SIZE,
    timeout_seconds: float = 30.0,
    update_db: bool = True,
    dsn: str | None = None,
    conn: Any | None = None,
    conn_factory: Callable[[], Any] | None = None,
    client: httpx.Client | None = None,
) -> dict[str, int]:
    """Push pending deletes in batches <= 100 via DELETE /internal/documents/batch.

    On 200 OK, marks deleted IDs as DELETED; on HTTP/JSON error, leaves sync_status
    as PENDING_DELETE so future cycles retry deletion (never FAILED/PENDING_UPSERT).
    """
    batches = _chunk_delete_batches(doc_ids, batch_size=batch_size)
    if not batches:
        return {"deleted": 0, "failed": 0, "batches": 0}

    endpoint = f"{search_service_base_url.rstrip('/')}/internal/documents/batch"
    headers = {
        "X-Internal-Api-Key": internal_api_key,
        "Content-Type": "application/json",
    }

    total_deleted = 0
    total_failed = 0
    owns_client = client is None
    http_client = client or httpx.Client(timeout=timeout_seconds)

    try:
        for batch in batches:
            try:
                response = http_client.request(
                    "DELETE",
                    endpoint,
                    headers=headers,
                    json={"doc_ids": batch},
                )
                response.raise_for_status()
                body = response.json()
                if not isinstance(body, dict):
                    raise ValueError("Invalid JSON object returned by batch delete endpoint")
                succeeded_ids = batch
                failed_ids: list[str] = []
            except (httpx.HTTPError, ValueError):
                succeeded_ids = []
                failed_ids = batch

            total_deleted += len(succeeded_ids)
            total_failed += len(failed_ids)
            if update_db and succeeded_ids:
                _mark_documents_deleted(
                    succeeded_ids,
                    dsn=dsn,
                    conn=conn,
                    conn_factory=conn_factory,
                )
    finally:
        if owns_client:
            http_client.close()

    return {
        "deleted": total_deleted,
        "failed": total_failed,
        "batches": len(batches),
    }


def sync_all_pending(
    search_service_base_url: str | None = None,
    internal_api_key: str | None = None,
    *,
    batch_size: int = MAX_BATCH_SIZE,
    timeout_seconds: float = 30.0,
    update_db: bool = True,
    dsn: str | None = None,
    conn: Any | None = None,
    conn_factory: Callable[[], Any] | None = None,
    client: httpx.Client | None = None,
) -> dict[str, int]:
    """Synchronize PENDING_UPSERT/FAILED and PENDING_DELETE records to search-service."""
    _validate_batch_size(batch_size)

    base_url = (
        search_service_base_url
        if search_service_base_url is not None
        else os.getenv("SEARCH_SERVICE_BASE_URL", DEFAULT_SEARCH_SERVICE_URL)
    )
    api_key = (
        internal_api_key
        if internal_api_key is not None
        else os.getenv("INTERNAL_API_KEY", DEFAULT_INTERNAL_API_KEY)
    )

    owns_client = client is None
    http_client = client or httpx.Client(timeout=timeout_seconds)

    load_pending_fn = (
        load_pending_documents_from_db
        if load_pending_documents_from_db is not _ORIG_LOAD_PENDING_DOCS
        else _ingest_json.load_pending_documents_from_db
    )
    sync_docs_fn = (
        sync_documents_to_search_service
        if sync_documents_to_search_service is not _ORIG_SYNC_DOCUMENTS
        else _ingest_json.sync_documents_to_search_service
    )

    try:
        refresh_inlinks_for_documents(
            None,
            dsn=dsn,
            conn=conn,
            conn_factory=conn_factory,
        )
        with _bridge_ingest_db(conn=conn, conn_factory=conn_factory):
            pending_docs = load_pending_fn(dsn=dsn)
            if pending_docs:
                upsert_stats = sync_docs_fn(
                    pending_docs,
                    search_service_base_url=base_url,
                    internal_api_key=api_key,
                    batch_size=batch_size,
                    timeout_seconds=timeout_seconds,
                    update_db=update_db,
                    dsn=dsn,
                    client=http_client,
                )
            else:
                upsert_stats = {"synced": 0, "failed": 0, "batches": 0}

        pending_delete_ids = load_pending_deletes_from_db(
            dsn=dsn,
            conn=conn,
            conn_factory=conn_factory,
        )
        if pending_delete_ids:
            delete_stats = sync_pending_deletes_to_search_service(
                pending_delete_ids,
                search_service_base_url=base_url,
                internal_api_key=api_key,
                batch_size=batch_size,
                timeout_seconds=timeout_seconds,
                update_db=update_db,
                dsn=dsn,
                conn=conn,
                conn_factory=conn_factory,
                client=http_client,
            )
        else:
            delete_stats = {"deleted": 0, "failed": 0, "batches": 0}
    finally:
        if owns_client:
            http_client.close()

    return {
        "upserted": upsert_stats["synced"],
        "upsert_failed": upsert_stats["failed"],
        "deleted": delete_stats["deleted"],
        "delete_failed": delete_stats["failed"],
    }
