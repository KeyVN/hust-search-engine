from __future__ import annotations

import inspect
import logging
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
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
from crawler_nlp.db import connect_db, ensure_frontier_schema
from crawler_nlp.frontier import (
    seed_frontier_from_discovered_subdomains,
    seed_frontier_from_document_links,
    seed_frontier_urls,
)
from crawler_nlp.parallel_crawler import ParallelCrawlSummary, run_parallel_crawl
from crawler_nlp.sitemap_harvester import (
    HarvestedUrl,
    SitemapHarvestSummary,
    harvest_sitemaps,
)
from crawler_nlp.spider import run_spider_collect
from crawler_nlp.subdomain_discovery import (
    DiscoveredSubdomain,
    discover_subdomains,
    save_discovered_subdomains,
)
from crawler_nlp.tika_client import (
    TikaClient,
    TikaExtractionError,
    extract_attachment_document,
)
from crawler_nlp.url_utils import extract_subdomain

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


@dataclass(frozen=True, slots=True)
class DiscoveryAndSeedingSummary:
    """Summary counters produced by subdomain discovery, sitemap harvest, and frontier seeding."""

    subdomains_discovered: int = 0
    subdomains_alive: int = 0
    subdomains_saved: int = 0
    subdomain_seeds_inserted: int = 0
    sitemaps_scanned: int = 0
    sitemaps_fetched: int = 0
    sitemap_urls_found: int = 0
    sitemap_seeds_inserted: int = 0
    document_link_seeds_inserted: int = 0
    settings_seeds_inserted: int = 0
    total_frontier_seeded: int = 0
    errors: list[str] = field(default_factory=list)


_ORIG_ENSURE_FRONTIER_SCHEMA = ensure_frontier_schema
_ORIG_CONNECT_DB = connect_db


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


@contextmanager
def _managed_discovery_connection(
    *,
    conn: Any | None = None,
    conn_factory: Callable[[], Any] | None = None,
) -> Iterator[Any | None]:
    """Yield caller/factory connection if supplied without closing caller-owned connections."""
    if conn is not None:
        yield conn
        return
    if conn_factory is None:
        yield None
        return

    resource = conn_factory()
    if hasattr(resource, "__enter__") and hasattr(resource, "__exit__"):
        with resource as managed_conn:
            yield managed_conn
            commit_fn = getattr(managed_conn, "commit", None)
            if callable(commit_fn):
                commit_fn()
        return

    try:
        yield resource
        commit_fn = getattr(resource, "commit", None)
        if callable(commit_fn):
            commit_fn()
    except Exception:
        rollback_fn = getattr(resource, "rollback", None)
        if callable(rollback_fn):
            rollback_fn()
        raise
    finally:
        close_fn = getattr(resource, "close", None)
        if callable(close_fn):
            close_fn()


def _call_supported(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Call `fn` forwarding only keyword arguments accepted by its signature."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return fn(*args, **kwargs)
    accepts_var_kw = any(
        param.kind == inspect.Parameter.VAR_KEYWORD for param in sig.parameters.values()
    )
    if accepts_var_kw:
        return fn(*args, **kwargs)
    filtered = {key: value for key, value in kwargs.items() if key in sig.parameters}
    return fn(*args, **filtered)


def _load_alive_subdomain_urls(*, dsn: str | None = None, conn: Any | None = None) -> list[str]:
    """Read alive base URLs from `discovered_subdomains` if available."""
    sql = (
        "SELECT base_url FROM discovered_subdomains "
        "WHERE is_alive = TRUE AND base_url IS NOT NULL AND base_url <> '' "
        "ORDER BY subdomain ASC"
    )
    try:
        if conn is not None:
            with conn.cursor() as cur:
                cur.execute(sql)
                return [str(row[0]).strip() for row in cur.fetchall() if row and row[0]]
        if ensure_frontier_schema is not _ORIG_ENSURE_FRONTIER_SCHEMA and connect_db is _ORIG_CONNECT_DB:
            return []
        with connect_db(dsn) as db_conn:
            with db_conn.cursor() as cur:
                cur.execute(sql)
                return [str(row[0]).strip() for row in cur.fetchall() if row and row[0]]
    except Exception as exc:
        logger.debug("Unable to read discovered_subdomains base_urls: %s", exc)
        return []


def _collect_sitemap_base_urls(
    *,
    explicit_seeds: Sequence[str] | None,
    settings_seeds: Sequence[str],
    discovered: Sequence[DiscoveredSubdomain],
    dsn: str | None = None,
    conn: Any | None = None,
) -> list[str]:
    """Assemble deduplicated target base URLs for sitemap harvesting."""
    dead_hosts = {
        item.subdomain.strip().lower()
        for item in discovered
        if not item.is_alive and item.subdomain
    }
    ordered: list[str] = []
    seen_hosts: set[str] = set()

    def _add(raw_url: str, *, allow_dead: bool = False) -> None:
        cleaned = raw_url.strip()
        if not cleaned:
            return
        host = extract_subdomain(cleaned).strip().lower()
        if not host:
            return
        if not allow_dead and host in dead_hosts:
            return
        if host in seen_hosts:
            return
        seen_hosts.add(host)
        ordered.append(cleaned)

    if explicit_seeds is not None:
        for url in explicit_seeds:
            _add(url, allow_dead=True)

    for item in discovered:
        if item.is_alive and item.base_url:
            _add(item.base_url)

    for db_url in _load_alive_subdomain_urls(dsn=dsn, conn=conn):
        _add(db_url)

    if explicit_seeds is None:
        for url in settings_seeds:
            _add(url)

    return ordered


def run_discovery_and_seeding(
    settings: CrawlerSettings | None = None,
    *,
    seeds: Sequence[str] | None = None,
    do_discover_subdomains: bool = True,
    do_harvest_sitemaps: bool = True,
    do_seed_from_links: bool = True,
    do_seed_settings_urls: bool = True,
    extra_subdomains: Iterable[str] = (),
    include_crtsh: bool = True,
    include_db: bool = True,
    include_known: bool = True,
    discovery_concurrency: int = 24,
    discovery_timeout_seconds: float = 10.0,
    sitemap_concurrency: int = 16,
    sitemap_max_per_host: int = 50,
    sitemap_max_depth: int = 3,
    sitemap_timeout_seconds: float = 12.0,
    links_limit: int | None = None,
    skip_already_crawled: bool = False,
    dsn: str | None = None,
    conn: Any | None = None,
    conn_factory: Callable[[], Any] | None = None,
    discover_fn: Callable[..., list[DiscoveredSubdomain]] | None = None,
    save_subdomains_fn: Callable[..., int] | None = None,
    harvest_sitemaps_fn: Callable[..., tuple[list[HarvestedUrl], SitemapHarvestSummary]] | None = None,
) -> DiscoveryAndSeedingSummary:
    """Run frontier schema migration, subdomain discovery, sitemap harvesting, and frontier seeding."""
    effective_settings = settings or CrawlerSettings.from_env()
    active_discover = discover_fn or discover_subdomains
    active_save = save_subdomains_fn or save_discovered_subdomains
    active_harvest = harvest_sitemaps_fn or harvest_sitemaps

    subdomains_discovered = 0
    subdomains_alive = 0
    subdomains_saved = 0
    subdomain_seeds_inserted = 0
    sitemaps_scanned = 0
    sitemaps_fetched = 0
    sitemap_urls_found = 0
    sitemap_seeds_inserted = 0
    document_link_seeds_inserted = 0
    settings_seeds_inserted = 0
    errors: list[str] = []
    discovered_items: list[DiscoveredSubdomain] = []

    with _managed_discovery_connection(conn=conn, conn_factory=conn_factory) as active_conn:
        db_kwargs: dict[str, Any] = (
            {"conn": active_conn} if active_conn is not None else {"dsn": dsn}
        )
        if active_conn is not None:
            ensure_frontier_schema(active_conn)
        else:
            ensure_frontier_schema(dsn=dsn)

        if do_seed_settings_urls:
            target_seeds = tuple(seeds) if seeds is not None else effective_settings.seed_urls
            if target_seeds:
                settings_seeds_inserted = int(
                    seed_frontier_urls(
                        target_seeds,
                        discovery_source="seed",
                        default_depth=0,
                        default_priority=5,
                        skip_already_crawled=skip_already_crawled,
                        **db_kwargs,
                    )
                )

        if do_discover_subdomains:
            discovered_items = list(
                _call_supported(
                    active_discover,
                    include_crtsh=include_crtsh,
                    include_db=include_db,
                    include_known=include_known,
                    extra_subdomains=extra_subdomains,
                    concurrency=discovery_concurrency,
                    timeout_seconds=discovery_timeout_seconds,
                    persist=False,
                    **db_kwargs,
                )
            )
            subdomains_discovered = len(discovered_items)
            subdomains_alive = sum(1 for item in discovered_items if item.is_alive)
            if discovered_items:
                subdomains_saved = int(
                    _call_supported(active_save, discovered_items, **db_kwargs)
                )
            subdomain_seeds_inserted = int(
                seed_frontier_from_discovered_subdomains(
                    skip_already_crawled=skip_already_crawled,
                    **db_kwargs,
                )
            )

        if do_harvest_sitemaps:
            base_urls = _collect_sitemap_base_urls(
                explicit_seeds=seeds,
                settings_seeds=effective_settings.seed_urls,
                discovered=discovered_items,
                **db_kwargs,
            )
            if base_urls:
                harvested_urls, harvest_summary = _call_supported(
                    active_harvest,
                    base_urls,
                    concurrency=sitemap_concurrency,
                    max_sitemaps_per_host=sitemap_max_per_host,
                    max_depth=sitemap_max_depth,
                    timeout_seconds=sitemap_timeout_seconds,
                    allow_insecure_ssl=effective_settings.allow_insecure_ssl_fallback_hust,
                )
                sitemaps_scanned = harvest_summary.subdomains_scanned
                sitemaps_fetched = harvest_summary.sitemaps_fetched
                sitemap_urls_found = harvest_summary.urls_found
                errors.extend(harvest_summary.errors)
                if harvested_urls:
                    sitemap_seeds_inserted = int(
                        seed_frontier_urls(
                            harvested_urls,
                            discovery_source="sitemap",
                            skip_already_crawled=skip_already_crawled,
                            **db_kwargs,
                        )
                    )

        if do_seed_from_links:
            document_link_seeds_inserted = int(
                seed_frontier_from_document_links(
                    limit=links_limit,
                    skip_crawled=True,
                    **db_kwargs,
                )
            )

    total_frontier_seeded = (
        settings_seeds_inserted
        + subdomain_seeds_inserted
        + sitemap_seeds_inserted
        + document_link_seeds_inserted
    )
    return DiscoveryAndSeedingSummary(
        subdomains_discovered=subdomains_discovered,
        subdomains_alive=subdomains_alive,
        subdomains_saved=subdomains_saved,
        subdomain_seeds_inserted=subdomain_seeds_inserted,
        sitemaps_scanned=sitemaps_scanned,
        sitemaps_fetched=sitemaps_fetched,
        sitemap_urls_found=sitemap_urls_found,
        sitemap_seeds_inserted=sitemap_seeds_inserted,
        document_link_seeds_inserted=document_link_seeds_inserted,
        settings_seeds_inserted=settings_seeds_inserted,
        total_frontier_seeded=total_frontier_seeded,
        errors=errors,
    )


def create_crawl_scheduler(
    settings: CrawlerSettings | None = None,
    *,
    seeds: Sequence[str] | None = None,
    sync: bool = True,
    enable_playwright: bool = True,
    dsn: str | None = None,
    conn_factory: Callable[[], Any] | None = None,
    spider_runner: Callable[..., tuple[list[Any], int]] | None = None,
    use_parallel: bool = False,
    workers: int | None = None,
    waves: int = 1,
    wave_size: int | None = None,
    continuous: bool = False,
    discover_before_crawl: bool = False,
    harvest_sitemaps_before_crawl: bool = False,
    seed_from_links_before_crawl: bool = False,
) -> BackgroundScheduler:
    """Build an APScheduler 3.x BackgroundScheduler configured for crawl cycles."""
    effective_settings = settings or CrawlerSettings.from_env()
    if effective_settings.crawl_interval_minutes < 1:
        raise ValueError(
            f"crawl_interval_minutes must be >= 1, got {effective_settings.crawl_interval_minutes}"
        )

    def _run_scheduled_cycle() -> None:
        try:
            if not use_parallel:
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
                return

            if (
                discover_before_crawl
                or harvest_sitemaps_before_crawl
                or seed_from_links_before_crawl
                or seeds is not None
            ):
                seed_summary = run_discovery_and_seeding(
                    effective_settings,
                    seeds=seeds,
                    do_discover_subdomains=discover_before_crawl,
                    do_harvest_sitemaps=harvest_sitemaps_before_crawl,
                    do_seed_from_links=seed_from_links_before_crawl,
                    do_seed_settings_urls=True,
                    dsn=dsn,
                    conn_factory=conn_factory,
                )
                logger.info(
                    "Scheduled discovery/seeding finished: alive=%d/%d sitemap_urls=%d total_seeded=%d",
                    seed_summary.subdomains_alive,
                    seed_summary.subdomains_discovered,
                    seed_summary.sitemap_urls_found,
                    seed_summary.total_frontier_seeded,
                )

            parallel_summary: ParallelCrawlSummary = run_parallel_crawl(
                effective_settings,
                workers=workers,
                waves=waves,
                wave_size=wave_size,
                continuous=continuous,
                sync=sync,
                enable_playwright=enable_playwright,
                dsn=dsn,
                conn_factory=conn_factory,
                spider_runner=spider_runner,
            )
            logger.info(
                "Scheduled parallel crawl %s finished: status=%s waves=%d pages=%d upserted=%d deleted=%d errors=%d",
                parallel_summary.run_id,
                parallel_summary.status,
                parallel_summary.waves_completed,
                parallel_summary.pages_crawled,
                parallel_summary.docs_upserted,
                parallel_summary.docs_deleted,
                parallel_summary.errors_count,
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
        name="HUST parallel crawl cycle" if use_parallel else "HUST incremental crawl cycle",
        max_instances=1,
        coalesce=True,
        replace_existing=True,
    )
    return scheduler
