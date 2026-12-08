from __future__ import annotations

import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import timezone
from typing import Any

import httpx
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.interval import IntervalTrigger

from crawler_nlp.config import CrawlerSettings
from crawler_nlp.crawl_models import (
    AttachmentDownloadPayload,
    CrawledPagePayload,
    CrawlStatusEvent,
)
from crawler_nlp.crawl_sync import (
    create_crawl_run,
    finish_crawl_run,
    load_known_url_states,
    record_gone,
    record_not_modified,
    record_transient_failure,
    sync_all_pending,
    upsert_crawled_document,
)
from crawler_nlp.spider import run_spider_collect
from crawler_nlp.tika_client import (
    TikaClient,
    TikaExtractionError,
    extract_attachment_document,
)

logger = logging.getLogger(__name__)

CRAWL_JOB_ID = "hust_incremental_crawl"
SYNC_BATCH_SIZE = 100


@dataclass(frozen=True, slots=True)
class CrawlCycleSummary:
    """Summary counters and status produced by one incremental crawl cycle."""

    run_id: str
    status: str
    pages_crawled: int = 0
    items_seen: int = 0
    html_upserted: int = 0
    attachment_upserted: int = 0
    unchanged_skipped: int = 0
    gone_marked: int = 0
    transient_failures: int = 0
    docs_upserted: int = 0
    docs_deleted: int = 0
    errors_count: int = 0
    doc_type_counts: dict[str, int] = field(default_factory=dict)


def _increment_doc_type(counts: dict[str, int], doc_type: str) -> None:
    counts[doc_type] = counts.get(doc_type, 0) + 1


def _extract_known_doc_ids(known_urls: Mapping[str, Mapping[str, Any]]) -> set[str]:
    doc_ids: set[str] = set()
    for state in known_urls.values():
        raw_id = state.get("doc_id") if isinstance(state, Mapping) else None
        if raw_id:
            cleaned = str(raw_id).strip()
            if cleaned:
                doc_ids.add(cleaned)
    return doc_ids


def _process_crawled_page(
    item: CrawledPagePayload,
    *,
    db_kwargs: dict[str, Any],
    doc_type_counts: dict[str, int],
) -> tuple[int, int]:
    result = upsert_crawled_document(
        doc_id=item.doc_id,
        canonical_url=item.canonical_url,
        subdomain=item.subdomain,
        doc_type=item.doc_type,
        title_raw=item.title_raw,
        content_raw=item.content_raw,
        content_hash=item.content_hash,
        etag=item.etag,
        last_modified=item.last_modified,
        http_status=item.http_status,
        is_scanned=False,
        published_at=item.published_at,
        crawled_at=item.crawled_at,
        sapo=item.sapo,
        outlinks=item.outlinks,
        **db_kwargs,
    )
    _increment_doc_type(doc_type_counts, item.doc_type)
    if result == "UPSERTED":
        return (1, 0)
    return (0, 1)


def _process_attachment(
    item: AttachmentDownloadPayload,
    *,
    tika_client: TikaClient,
    db_kwargs: dict[str, Any],
    doc_type_counts: dict[str, int],
) -> tuple[int, int, int]:
    try:
        extracted = extract_attachment_document(
            tika_client,
            raw_bytes=item.raw_bytes,
            doc_type=item.doc_type,
            url_or_filename=item.filename or item.canonical_url,
            anchor_text=item.anchor_text,
        )
    except TikaExtractionError as exc:
        logger.warning(
            "Skipping attachment after Tika extraction error (%s, doc_type=%s): %s",
            item.canonical_url,
            item.doc_type,
            exc,
        )
        return (0, 0, 1)

    result = upsert_crawled_document(
        doc_id=item.doc_id,
        canonical_url=item.canonical_url,
        subdomain=item.subdomain,
        doc_type=extracted.doc_type,
        title_raw=extracted.title_raw,
        content_raw=extracted.content_raw,
        content_hash=extracted.content_hash,
        etag=item.etag,
        last_modified=item.last_modified,
        http_status=item.http_status,
        is_scanned=extracted.is_scanned,
        published_at=extracted.published_at,
        crawled_at=item.crawled_at,
        **db_kwargs,
    )
    _increment_doc_type(doc_type_counts, extracted.doc_type)
    if result == "UPSERTED":
        return (1, 0, 0)
    return (0, 1, 0)


def _process_status_event(
    item: CrawlStatusEvent,
    *,
    known_doc_ids: set[str],
    db_kwargs: dict[str, Any],
) -> tuple[int, int, int, int]:
    """Handle 304, 404/410, or transient_failure events; return (unchanged, gone, transient, errors)."""
    if item.event_type == "not_modified":
        record_not_modified(
            item.doc_id,
            etag=item.etag,
            last_modified=item.last_modified,
            **db_kwargs,
        )
        return (1, 0, 0, 0)

    if item.event_type == "gone":
        marked = record_gone(
            item.doc_id,
            http_status=item.http_status if item.http_status is not None else 404,
            **db_kwargs,
        )
        return (0, 1 if marked else 0, 0, 0)

    if item.event_type == "transient_failure":
        if item.doc_id.strip() in known_doc_ids:
            record_transient_failure(
                item.doc_id,
                http_status=item.http_status,
                **db_kwargs,
            )
        return (0, 0, 1, 1)

    raise ValueError(f"Unsupported CrawlStatusEvent event_type: {item.event_type!r}")


def run_crawl_cycle(
    settings: CrawlerSettings | None = None,
    *,
    seeds: Sequence[str] | None = None,
    sync: bool = True,
    enable_playwright: bool = True,
    dsn: str | None = None,
    conn: Any | None = None,
    conn_factory: Callable[[], Any] | None = None,
    tika_client: TikaClient | None = None,
    search_client: httpx.Client | None = None,
    spider_runner: Callable[..., tuple[list[Any], int]] | None = None,
) -> CrawlCycleSummary:
    """Execute one incremental crawl cycle: spider -> Tika -> PostgreSQL -> search-service."""
    effective_settings = settings or CrawlerSettings.from_env()
    db_kwargs: dict[str, Any] = {
        "dsn": dsn,
        "conn": conn,
        "conn_factory": conn_factory,
    }
    run_id = create_crawl_run(**db_kwargs)

    owns_tika = tika_client is None
    active_tika = tika_client or TikaClient(
        base_url=effective_settings.tika_base_url,
        timeout_seconds=effective_settings.tika_timeout_seconds,
    )

    pages_crawled = 0
    items_seen = 0
    html_upserted = 0
    attachment_upserted = 0
    unchanged_skipped = 0
    gone_marked = 0
    transient_failures = 0
    docs_upserted = 0
    docs_deleted = 0
    errors_count = 0
    doc_type_counts: dict[str, int] = {}

    try:
        known_urls = load_known_url_states(**db_kwargs)
        known_doc_ids = _extract_known_doc_ids(known_urls)

        runner = spider_runner or run_spider_collect
        items, raw_pages_crawled = runner(
            effective_settings,
            seeds=seeds,
            known_urls=known_urls,
            enable_playwright=enable_playwright,
        )
        pages_crawled = max(0, int(raw_pages_crawled))
        items_seen = len(items)

        for item in items:
            if isinstance(item, CrawledPagePayload):
                upserted_delta, unchanged_delta = _process_crawled_page(
                    item,
                    db_kwargs=db_kwargs,
                    doc_type_counts=doc_type_counts,
                )
                html_upserted += upserted_delta
                unchanged_skipped += unchanged_delta
            elif isinstance(item, AttachmentDownloadPayload):
                att_delta, unchanged_delta, err_delta = _process_attachment(
                    item,
                    tika_client=active_tika,
                    db_kwargs=db_kwargs,
                    doc_type_counts=doc_type_counts,
                )
                attachment_upserted += att_delta
                unchanged_skipped += unchanged_delta
                errors_count += err_delta
            elif isinstance(item, CrawlStatusEvent):
                unchanged_delta, gone_delta, transient_delta, err_delta = _process_status_event(
                    item,
                    known_doc_ids=known_doc_ids,
                    db_kwargs=db_kwargs,
                )
                unchanged_skipped += unchanged_delta
                gone_marked += gone_delta
                transient_failures += transient_delta
                errors_count += err_delta
            else:
                raise TypeError(f"Unsupported crawl item type: {type(item)!r}")

        if sync:
            sync_stats = sync_all_pending(
                search_service_base_url=effective_settings.search_service_base_url,
                internal_api_key=effective_settings.internal_api_key,
                batch_size=SYNC_BATCH_SIZE,
                client=search_client,
                **db_kwargs,
            )
            docs_upserted = sync_stats["upserted"]
            docs_deleted = sync_stats["deleted"]
            errors_count += sync_stats["upsert_failed"] + sync_stats["delete_failed"]

        finish_crawl_run(
            run_id,
            status="COMPLETED",
            pages_crawled=pages_crawled,
            docs_upserted=docs_upserted,
            docs_deleted=docs_deleted,
            errors_count=errors_count,
            **db_kwargs,
        )
        return CrawlCycleSummary(
            run_id=run_id,
            status="COMPLETED",
            pages_crawled=pages_crawled,
            items_seen=items_seen,
            html_upserted=html_upserted,
            attachment_upserted=attachment_upserted,
            unchanged_skipped=unchanged_skipped,
            gone_marked=gone_marked,
            transient_failures=transient_failures,
            docs_upserted=docs_upserted,
            docs_deleted=docs_deleted,
            errors_count=errors_count,
            doc_type_counts=doc_type_counts,
        )
    except Exception:
        errors_count += 1
        logger.exception("Crawl cycle %s failed fatally", run_id)
        try:
            finish_crawl_run(
                run_id,
                status="FAILED",
                pages_crawled=pages_crawled,
                docs_upserted=docs_upserted,
                docs_deleted=docs_deleted,
                errors_count=errors_count,
                **db_kwargs,
            )
        except Exception:
            logger.exception("Failed to record FAILED status for crawl run %s", run_id)
        raise
    finally:
        if owns_tika:
            active_tika.close()


def create_crawl_scheduler(
    settings: CrawlerSettings | None = None,
    *,
    seeds: Sequence[str] | None = None,
    sync: bool = True,
    enable_playwright: bool = True,
    dsn: str | None = None,
    conn_factory: Callable[[], Any] | None = None,
    spider_runner: Callable[..., tuple[list[Any], int]] | None = None,
) -> BackgroundScheduler:
    """Build an APScheduler 3.x BackgroundScheduler configured for incremental crawl cycles."""
    effective_settings = settings or CrawlerSettings.from_env()
    if effective_settings.crawl_interval_minutes < 1:
        raise ValueError(
            f"crawl_interval_minutes must be >= 1, got {effective_settings.crawl_interval_minutes}"
        )

    def _run_scheduled_cycle() -> None:
        try:
            summary = run_crawl_cycle(
                effective_settings,
                seeds=seeds,
                sync=sync,
                enable_playwright=enable_playwright,
                dsn=dsn,
                conn_factory=conn_factory,
                spider_runner=spider_runner,
            )
            logger.info(
                "Scheduled crawl cycle %s finished: status=%s pages=%d upserted=%d deleted=%d errors=%d",
                summary.run_id,
                summary.status,
                summary.pages_crawled,
                summary.docs_upserted,
                summary.docs_deleted,
                summary.errors_count,
            )
        except Exception:
            logger.exception("Scheduled crawl cycle failed")

    scheduler = BackgroundScheduler(timezone=timezone.utc)
    trigger = IntervalTrigger(
        minutes=effective_settings.crawl_interval_minutes,
        timezone=timezone.utc,
    )
    scheduler.add_job(
        _run_scheduled_cycle,
        trigger=trigger,
        id=CRAWL_JOB_ID,
        name="HUST incremental crawl cycle",
        max_instances=1,
        coalesce=True,
        replace_existing=True,
    )
    return scheduler
