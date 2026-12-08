from __future__ import annotations

import os
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Callable, Iterator, Sequence

import httpx

import crawler_nlp.db as _db_module
import crawler_nlp.ingest_json as _ingest_json
from crawler_nlp.ingest_json import (
    MAX_BATCH_SIZE,
    load_pending_documents_from_db,
    sync_documents_to_search_service,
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
def _open_from_factory(conn_factory: Callable[[], Any]) -> Iterator[Any]:
    """Open a connection via a user-supplied factory and commit on clean exit."""
    resource = conn_factory()
    if hasattr(resource, "__enter__") and hasattr(resource, "__exit__"):
        with resource as managed_conn:
            yield managed_conn
            managed_conn.commit()
        return

    yield resource
    commit_fn = getattr(resource, "commit", None)
    if callable(commit_fn):
        commit_fn()


@contextmanager
def _use_db(
    *,
    dsn: str | None = None,
    conn: Any | None = None,
    conn_factory: Callable[[], Any] | None = None,
) -> Iterator[Any]:
    """Yield a DB connection; commit and close only when this helper opened it."""
    if conn is not None:
        yield conn
        return

    if conn_factory is not None:
        with _open_from_factory(conn_factory) as managed_conn:
            yield managed_conn
        return

    connector = connect_db if connect_db is not _ORIG_CONNECT_DB else _db_module.connect_db
    with connector(dsn) as managed_conn:
        yield managed_conn
        managed_conn.commit()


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
            with _open_from_factory(conn_factory) as managed_conn:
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
    content_raw,
    content_segmented,
    etag,
    last_modified,
    content_hash,
    http_status,
    is_scanned,
    consecutive_failures,
    sync_status,
    published_at,
    crawled_at,
    updated_at
) VALUES (
    %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 0, 'PENDING_UPSERT', %s, %s, NOW()
)
ON CONFLICT (doc_id) DO UPDATE SET
    canonical_url = EXCLUDED.canonical_url,
    subdomain = EXCLUDED.subdomain,
    doc_type = EXCLUDED.doc_type,
    title_raw = EXCLUDED.title_raw,
    content_raw = EXCLUDED.content_raw,
    content_segmented = EXCLUDED.content_segmented,
    etag = EXCLUDED.etag,
    last_modified = EXCLUDED.last_modified,
    content_hash = EXCLUDED.content_hash,
    http_status = EXCLUDED.http_status,
    is_scanned = EXCLUDED.is_scanned,
    consecutive_failures = 0,
    sync_status = 'PENDING_UPSERT',
    published_at = EXCLUDED.published_at,
    crawled_at = EXCLUDED.crawled_at,
    updated_at = NOW()
"""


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
    dsn: str | None = None,
    conn: Any | None = None,
    conn_factory: Callable[[], Any] | None = None,
) -> str:
    """Persist a crawled document, skipping re-tokenization/sync if already SYNCED and unchanged.

    Returns 'UNCHANGED' if an existing SYNCED row matches content_hash; otherwise
    tokenizes content_raw with PyVi, upserts as PENDING_UPSERT, and returns 'UPSERTED'.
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

    effective_crawled_at = crawled_at or datetime.now(timezone.utc)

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
                            updated_at = NOW()
                        WHERE doc_id = %s
                        """,
                        (
                            effective_crawled_at,
                            http_status,
                            etag,
                            last_modified,
                            clean_doc_id,
                        ),
                    )
                    return "UNCHANGED"

            tokenized = normalize_and_tokenize(content_raw or "")
            cur.execute(
                _UPSERT_CRAWLED_DOC_SQL,
                (
                    clean_doc_id,
                    clean_url,
                    clean_subdomain,
                    clean_doc_type,
                    title_raw,
                    content_raw,
                    tokenized.segmented,
                    etag,
                    last_modified,
                    clean_hash,
                    http_status,
                    bool(is_scanned),
                    published_at,
                    effective_crawled_at,
                ),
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
