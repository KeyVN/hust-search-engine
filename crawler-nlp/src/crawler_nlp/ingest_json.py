from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Sequence

import httpx

from crawler_nlp.db import connect_db
from crawler_nlp.nlp import normalize_and_tokenize, strip_vietnamese_diacritics
from crawler_nlp.url_utils import canonicalize_url, compute_doc_id, extract_subdomain

MAX_BATCH_SIZE = 100


@dataclass(frozen=True, slots=True)
class PreparedDocument:
    doc_id: str
    canonical_url: str
    subdomain: str
    doc_type: str
    title_raw: str
    title_segmented: str
    title_ascii: str
    content_raw: str
    content_segmented: str
    content_ascii: str
    content_hash: str
    is_scanned: bool
    published_at: datetime | None
    crawled_at: datetime

    def to_batch_payload(self) -> dict[str, Any]:
        published_ms = (
            int(self.published_at.timestamp() * 1000)
            if self.published_at is not None
            else None
        )
        crawled_ms = int(self.crawled_at.timestamp() * 1000)
        return {
            "doc_id": self.doc_id,
            "url": self.canonical_url,
            "subdomain": self.subdomain,
            "doc_type": self.doc_type,
            "title_raw": self.title_raw,
            "title_segmented": self.title_segmented,
            "title_ascii": self.title_ascii,
            "content_raw": self.content_raw,
            "content_segmented": self.content_segmented,
            "content_ascii": self.content_ascii,
            "is_scanned": self.is_scanned,
            "published_at": published_ms,
            "crawled_at": crawled_ms,
        }


def prepare_document(
    raw_item: dict[str, Any],
    *,
    crawled_at: datetime | None = None,
) -> PreparedDocument | None:
    """Transform a raw extracted JSON record into a PreparedDocument."""
    raw_url = str(raw_item.get("url") or "").strip()
    if not raw_url:
        return None

    canonical_url = canonicalize_url(raw_url)
    doc_id = compute_doc_id(canonical_url)
    subdomain = extract_subdomain(canonical_url)
    if not subdomain:
        return None

    title_raw = str(raw_item.get("title") or "").strip()
    content_raw = str(raw_item.get("content") or "").strip()

    title_tok = normalize_and_tokenize(title_raw)
    content_tok = normalize_and_tokenize(content_raw)
    content_hash = hashlib.sha256(
        f"{title_raw}\n{content_raw}".encode("utf-8")
    ).hexdigest()

    ts = crawled_at or datetime.now(timezone.utc)
    return PreparedDocument(
        doc_id=doc_id,
        canonical_url=canonical_url,
        subdomain=subdomain,
        doc_type="html",
        title_raw=title_raw,
        title_segmented=title_tok.segmented,
        title_ascii=title_tok.ascii,
        content_raw=content_raw,
        content_segmented=content_tok.segmented,
        content_ascii=content_tok.ascii,
        content_hash=content_hash,
        is_scanned=False,
        published_at=None,
        crawled_at=ts,
    )


def load_and_prepare_json(
    input_path: Path,
    *,
    limit: int | None = None,
    crawled_at: datetime | None = None,
) -> list[PreparedDocument]:
    """Load extracted JSON records, deduplicate by doc_id, and tokenize with PyVi."""
    with input_path.open("r", encoding="utf-8") as fp:
        raw_items = json.load(fp)

    if not isinstance(raw_items, list):
        raise ValueError(f"Expected JSON array in {input_path}")

    if limit is not None:
        raw_items = raw_items[:limit]

    ts = crawled_at or datetime.now(timezone.utc)
    by_doc_id: dict[str, PreparedDocument] = {}
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        doc = prepare_document(item, crawled_at=ts)
        if doc is None:
            continue
        existing = by_doc_id.get(doc.doc_id)
        if existing is None or len(doc.content_raw) >= len(existing.content_raw):
            by_doc_id[doc.doc_id] = doc

    return list(by_doc_id.values())


def chunk_batches(
    docs: Sequence[PreparedDocument],
    batch_size: int = MAX_BATCH_SIZE,
) -> list[list[dict[str, Any]]]:
    """Split PreparedDocuments into JSON-serializable batches of at most MAX_BATCH_SIZE."""
    if not (1 <= batch_size <= MAX_BATCH_SIZE):
        raise ValueError(f"batch_size must be between 1 and {MAX_BATCH_SIZE}, got {batch_size}")
    return [
        [doc.to_batch_payload() for doc in docs[i : i + batch_size]]
        for i in range(0, len(docs), batch_size)
    ]


_UPSERT_SQL = """
INSERT INTO crawled_documents (
    doc_id,
    canonical_url,
    subdomain,
    doc_type,
    title_raw,
    content_raw,
    content_segmented,
    content_hash,
    http_status,
    is_scanned,
    consecutive_failures,
    sync_status,
    published_at,
    crawled_at,
    updated_at
) VALUES (
    %(doc_id)s,
    %(canonical_url)s,
    %(subdomain)s,
    %(doc_type)s,
    %(title_raw)s,
    %(content_raw)s,
    %(content_segmented)s,
    %(content_hash)s,
    200,
    %(is_scanned)s,
    0,
    'PENDING_UPSERT',
    %(published_at)s,
    %(crawled_at)s,
    NOW()
)
ON CONFLICT (doc_id) DO UPDATE SET
    canonical_url = EXCLUDED.canonical_url,
    subdomain = EXCLUDED.subdomain,
    doc_type = EXCLUDED.doc_type,
    title_raw = EXCLUDED.title_raw,
    content_raw = EXCLUDED.content_raw,
    content_segmented = EXCLUDED.content_segmented,
    content_hash = EXCLUDED.content_hash,
    http_status = EXCLUDED.http_status,
    is_scanned = EXCLUDED.is_scanned,
    consecutive_failures = 0,
    sync_status = 'PENDING_UPSERT',
    published_at = EXCLUDED.published_at,
    crawled_at = EXCLUDED.crawled_at,
    updated_at = NOW();
"""


def upsert_documents_to_db(docs: Sequence[PreparedDocument], dsn: str | None = None) -> int:
    """Upsert prepared documents into PostgreSQL crawled_documents as PENDING_UPSERT."""
    if not docs:
        return 0
    rows = [
        {
            "doc_id": d.doc_id,
            "canonical_url": d.canonical_url,
            "subdomain": d.subdomain,
            "doc_type": d.doc_type,
            "title_raw": d.title_raw,
            "content_raw": d.content_raw,
            "content_segmented": d.content_segmented,
            "content_hash": d.content_hash,
            "is_scanned": d.is_scanned,
            "published_at": d.published_at,
            "crawled_at": d.crawled_at,
        }
        for d in docs
    ]
    with connect_db(dsn) as conn:
        with conn.cursor() as cur:
            cur.executemany(_UPSERT_SQL, rows)
        conn.commit()
    return len(rows)


def load_pending_documents_from_db(dsn: str | None = None) -> list[PreparedDocument]:
    """Load PENDING_UPSERT / FAILED documents from PostgreSQL for syncing."""
    query = """
        SELECT doc_id, canonical_url, subdomain, doc_type,
               title_raw, content_raw, content_segmented, content_hash,
               is_scanned, published_at, crawled_at
        FROM crawled_documents
        WHERE sync_status IN ('PENDING_UPSERT', 'FAILED')
        ORDER BY updated_at ASC
    """
    docs: list[PreparedDocument] = []
    with connect_db(dsn) as conn:
        with conn.cursor() as cur:
            cur.execute(query)
            for row in cur.fetchall():
                (
                    doc_id,
                    canonical_url,
                    subdomain,
                    doc_type,
                    title_raw,
                    content_raw,
                    content_segmented,
                    content_hash,
                    is_scanned,
                    published_at,
                    crawled_at,
                ) = row
                title_text = title_raw or ""
                content_text = content_raw or ""
                title_tok = normalize_and_tokenize(title_text)
                if content_segmented:
                    seg_content = content_segmented
                    ascii_content = strip_vietnamese_diacritics(seg_content)
                else:
                    content_tok = normalize_and_tokenize(content_text)
                    seg_content = content_tok.segmented
                    ascii_content = content_tok.ascii

                docs.append(
                    PreparedDocument(
                        doc_id=doc_id.strip(),
                        canonical_url=canonical_url,
                        subdomain=subdomain,
                        doc_type=doc_type,
                        title_raw=title_text,
                        title_segmented=title_tok.segmented,
                        title_ascii=title_tok.ascii,
                        content_raw=content_text,
                        content_segmented=seg_content,
                        content_ascii=ascii_content,
                        content_hash=(content_hash or "").strip(),
                        is_scanned=bool(is_scanned),
                        published_at=published_at,
                        crawled_at=crawled_at or datetime.now(timezone.utc),
                    )
                )
    return docs


def update_sync_statuses(
    synced_ids: Iterable[str],
    failed_ids: Iterable[str],
    dsn: str | None = None,
) -> None:
    """Update sync_status in PostgreSQL to SYNCED or FAILED."""
    synced_list = list(synced_ids)
    failed_list = list(failed_ids)
    if not synced_list and not failed_list:
        return

    with connect_db(dsn) as conn:
        with conn.cursor() as cur:
            if synced_list:
                cur.execute(
                    """
                    UPDATE crawled_documents
                    SET sync_status = 'SYNCED', updated_at = NOW()
                    WHERE doc_id = ANY(%s)
                    """,
                    (synced_list,),
                )
            if failed_list:
                cur.execute(
                    """
                    UPDATE crawled_documents
                    SET sync_status = 'FAILED', updated_at = NOW()
                    WHERE doc_id = ANY(%s)
                    """,
                    (failed_list,),
                )
        conn.commit()


def sync_documents_to_search_service(
    docs: Sequence[PreparedDocument],
    *,
    search_service_base_url: str,
    internal_api_key: str,
    batch_size: int = MAX_BATCH_SIZE,
    timeout_seconds: float = 30.0,
    update_db: bool = True,
    dsn: str | None = None,
    client: httpx.Client | None = None,
) -> dict[str, int]:
    """Push prepared documents in batches of <=100 to search-service."""
    batches = chunk_batches(docs, batch_size=batch_size)
    endpoint = f"{search_service_base_url.rstrip('/')}/internal/documents/batch"
    headers = {
        "X-Internal-Api-Key": internal_api_key,
        "Content-Type": "application/json",
    }

    total_synced = 0
    total_failed = 0
    owns_client = client is None
    http_client = client or httpx.Client(timeout=timeout_seconds)

    try:
        for batch in batches:
            batch_ids = [item["doc_id"] for item in batch]
            try:
                response = http_client.post(
                    endpoint,
                    headers=headers,
                    json={"documents": batch},
                )
                response.raise_for_status()
                body = response.json()
                failed_entries = body.get("failed") or []
                failed_id_set = {
                    str(entry.get("doc_id", "")).strip()
                    for entry in failed_entries
                    if isinstance(entry, dict) and entry.get("doc_id")
                }
                synced_ids = [doc_id for doc_id in batch_ids if doc_id not in failed_id_set]
                failed_ids = [doc_id for doc_id in batch_ids if doc_id in failed_id_set]
            except (httpx.HTTPError, ValueError):
                synced_ids = []
                failed_ids = batch_ids

            total_synced += len(synced_ids)
            total_failed += len(failed_ids)
            if update_db:
                update_sync_statuses(synced_ids, failed_ids, dsn=dsn)
    finally:
        if owns_client:
            http_client.close()

    return {"synced": total_synced, "failed": total_failed, "batches": len(batches)}


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Ingest extracted HUST JSON documents into PostgreSQL and sync to search-service."
    )
    parser.add_argument(
        "--input",
        type=Path,
        default=None,
        help="Path to all_extracted_results.json (required unless --sync-only).",
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--db-only",
        action="store_true",
        help="Only upsert documents into PostgreSQL without syncing to search-service.",
    )
    mode_group.add_argument(
        "--sync-only",
        action="store_true",
        help="Only sync PENDING_UPSERT/FAILED documents from PostgreSQL to search-service.",
    )
    mode_group.add_argument(
        "--sync",
        action="store_true",
        help="Upsert into PostgreSQL and sync batches to search-service (default when --input is given).",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=MAX_BATCH_SIZE,
        help=f"Documents per batch request (1..{MAX_BATCH_SIZE}, default {MAX_BATCH_SIZE}).",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Optional limit on number of JSON records to ingest.",
    )
    parser.add_argument(
        "--search-url",
        type=str,
        default=os.getenv("SEARCH_SERVICE_BASE_URL", "http://localhost:8080"),
        help="Base URL of search-service.",
    )
    parser.add_argument(
        "--api-key",
        type=str,
        default=os.getenv("INTERNAL_API_KEY", "changeme_internal_api_key"),
        help="Internal API key sent via X-Internal-Api-Key header.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    if args.sync_only:
        docs = load_pending_documents_from_db()
        print(f"Loaded {len(docs)} pending/failed documents from PostgreSQL.")
        stats = sync_documents_to_search_service(
            docs,
            search_service_base_url=args.search_url,
            internal_api_key=args.api_key,
            batch_size=args.batch_size,
            update_db=True,
        )
        print(
            f"Sync completed: synced={stats['synced']}, failed={stats['failed']}, batches={stats['batches']}."
        )
        return 0 if stats["failed"] == 0 else 1

    if args.input is None:
        parser.error("--input is required unless --sync-only is specified.")

    docs = load_and_prepare_json(args.input, limit=args.limit)
    upserted = upsert_documents_to_db(docs)
    print(f"Upserted {upserted} documents into PostgreSQL (PENDING_UPSERT).")

    if args.db_only:
        return 0

    stats = sync_documents_to_search_service(
        docs,
        search_service_base_url=args.search_url,
        internal_api_key=args.api_key,
        batch_size=args.batch_size,
        update_db=True,
    )
    print(
        f"Sync completed: synced={stats['synced']}, failed={stats['failed']}, batches={stats['batches']}."
    )
    return 0 if stats["failed"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
