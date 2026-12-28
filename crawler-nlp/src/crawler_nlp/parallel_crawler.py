from __future__ import annotations

import logging
import shutil
import tempfile
import threading
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from crawler_nlp.config import CrawlerSettings
from crawler_nlp.crawl_models import (
    AttachmentDownloadPayload,
    CrawledPagePayload,
    CrawlStatusEvent,
    call_with_supported_kwargs,
    extract_known_doc_ids,
    increment_doc_type,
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
from crawler_nlp.frontier import (
    FrontierItem,
    lease_frontier_batch,
    mark_frontier_done,
    mark_frontier_failed,
    mark_frontier_skipped,
    reclaim_expired_leases,
    release_worker_leases,
    seed_frontier_urls,
)
from crawler_nlp.spider import (
    SpooledAttachment,
    SpiderStreamResult,
    iter_spooled_items,
    run_spider_collect,
    run_spider_stream,
)
from crawler_nlp.tika_client import (
    TikaClient,
    TikaExtractionError,
    extract_attachment_document,
)
from crawler_nlp.url_utils import (
    canonicalize_url,
    compute_doc_id,
    detect_doc_type,
    extract_subdomain,
    is_allowed_hust_url,
    is_crawler_trap,
    is_moderation_blocked_url,
)

logger = logging.getLogger(__name__)

SYNC_BATCH_SIZE = 100


@dataclass(frozen=True, slots=True)
class ParallelCrawlSummary:
    """Aggregated crawl and sync metrics across all waves of a parallel crawl run."""

    run_id: str
    status: str
    waves_completed: int = 0
    workers: int = 0
    pages_crawled: int = 0
    items_seen: int = 0
    html_upserted: int = 0
    attachment_upserted: int = 0
    unchanged_skipped: int = 0
    gone_marked: int = 0
    transient_failures: int = 0
    docs_upserted: int = 0
    docs_deleted: int = 0
    new_urls_seeded: int = 0
    errors_count: int = 0
    doc_type_counts: dict[str, int] = field(default_factory=dict)


@dataclass(slots=True)
class _LeasedTarget:
    doc_id: str
    canonical_url: str
    subdomain: str


@dataclass(slots=True)
class _WorkerBatchResult:
    worker_id: str
    leased_targets: list[_LeasedTarget]
    valid_targets: list[_LeasedTarget]
    items: list[Any]
    pages_crawled: int
    worker_dir: Path | None = None
    crashed: bool = False
    error_message: str | None = None


@dataclass(slots=True)
class _AttachmentExtractOutcome:
    worker_id: str
    item: Any
    matched_doc_id: str | None
    extracted: Any | None = None
    error_reason: str | None = None


def _is_url_in_scope(url: str, allow_hosts: frozenset[str]) -> bool:
    if is_allowed_hust_url(url):
        return True
    if not allow_hosts:
        return False
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return False
    if parts.scheme.lower() not in {"http", "https"} or not parts.netloc:
        return False
    host = (parts.hostname or "").lower().rstrip(".")
    return host in allow_hosts


def _coerce_leased_target(raw: Any) -> _LeasedTarget | None:
    if isinstance(raw, str):
        cleaned = raw.strip()
        if not cleaned:
            return None
        canon = canonicalize_url(cleaned)
        return _LeasedTarget(
            doc_id=compute_doc_id(canon),
            canonical_url=canon,
            subdomain=extract_subdomain(canon),
        )
    if isinstance(raw, Mapping):
        raw_url = str(raw.get("canonical_url") or raw.get("url") or "").strip()
        if not raw_url:
            return None
        canon = canonicalize_url(raw_url)
        raw_doc_id = str(raw.get("doc_id") or "").strip() or compute_doc_id(canon)
        sub = str(raw.get("subdomain") or "").strip().lower() or extract_subdomain(canon)
        return _LeasedTarget(doc_id=raw_doc_id, canonical_url=canon, subdomain=sub)

    raw_url = str(getattr(raw, "canonical_url", "") or getattr(raw, "url", "")).strip()
    if not raw_url:
        return None
    canon = canonicalize_url(raw_url)
    raw_doc_id = str(getattr(raw, "doc_id", "") or "").strip() or compute_doc_id(canon)
    sub = str(getattr(raw, "subdomain", "") or "").strip().lower() or extract_subdomain(canon)
    return _LeasedTarget(doc_id=raw_doc_id, canonical_url=canon, subdomain=sub)


def _is_attachment_item(item: Any) -> bool:
    if isinstance(item, (AttachmentDownloadPayload, SpooledAttachment)):
        return True
    return hasattr(item, "spool_path") and (
        hasattr(item, "read_bytes") or hasattr(item, "doc_type")
    )


def _read_attachment_bytes(item: Any) -> bytes:
    if isinstance(item, AttachmentDownloadPayload):
        return item.raw_bytes
    raw_bytes = getattr(item, "raw_bytes", None)
    if isinstance(raw_bytes, (bytes, bytearray)):
        return bytes(raw_bytes)
    read_fn = getattr(item, "read_bytes", None)
    if callable(read_fn):
        return bytes(read_fn())
    spool_path = getattr(item, "spool_path", None)
    if spool_path is not None:
        return Path(spool_path).read_bytes()
    raise ValueError(f"Attachment item has neither raw_bytes nor spool_path: {item!r}")


def _cleanup_spool_file(item: Any) -> None:
    spool_path = getattr(item, "spool_path", None)
    if spool_path is None:
        return
    try:
        Path(spool_path).unlink(missing_ok=True)
    except OSError as exc:
        logger.warning("Failed to remove attachment spool file %s: %s", spool_path, exc)


def _compute_worker_quotas(wave_target: int, num_workers: int) -> list[int]:
    base, remainder = divmod(wave_target, num_workers)
    return [base + (1 if idx < remainder else 0) for idx in range(num_workers)]


def _build_worker_settings(
    base_settings: CrawlerSettings,
    *,
    batch_urls: Sequence[str],
    max_pages_per_worker: int | None,
    pages_crawled_so_far: int,
) -> CrawlerSettings:
    default_cap = max(len(batch_urls) * 4, 1)
    if max_pages_per_worker is not None:
        worker_max_pages = max(1, int(max_pages_per_worker))
    elif base_settings.max_pages > 0:
        remaining_global = max(1, base_settings.max_pages - pages_crawled_so_far)
        worker_max_pages = min(default_cap, remaining_global)
    else:
        worker_max_pages = default_cap

    return replace(
        base_settings,
        max_depth=0,
        max_pages=worker_max_pages,
        seed_urls=tuple(batch_urls),
    )


def _collect_page_outlinks(
    item: CrawledPagePayload,
    *,
    allow_hosts: frozenset[str],
) -> list[str]:
    candidates: list[str] = []
    for link in item.outlinks:
        raw_target = (
            getattr(link, "target_url", None)
            if not isinstance(link, str)
            else link
        )
        if not raw_target or not isinstance(raw_target, str):
            continue
        if not _is_url_in_scope(raw_target, allow_hosts):
            continue
        canon = canonicalize_url(raw_target)
        if detect_doc_type(canon) is None:
            continue
        if is_crawler_trap(canon):
            continue
        anchor_text = "" if isinstance(link, str) else str(getattr(link, "anchor_text", "") or "")
        blocked, _ = is_moderation_blocked_url(canon, anchor_text)
        if blocked:
            continue
        candidates.append(canon)
    return candidates


def _match_leased_doc_id(
    item: Any,
    *,
    leased_doc_id_set: set[str],
    leased_doc_id_by_url: Mapping[str, str],
) -> str | None:
    raw_doc_id = str(getattr(item, "doc_id", "") or "").strip()
    if raw_doc_id and raw_doc_id in leased_doc_id_set:
        return raw_doc_id
    raw_url = str(getattr(item, "canonical_url", "") or "").strip()
    if raw_url:
        try:
            canon = canonicalize_url(raw_url)
        except ValueError:
            canon = ""
        if canon and canon in leased_doc_id_by_url:
            return leased_doc_id_by_url[canon]
    raw_origin_url = str(getattr(item, "origin_url", "") or "").strip()
    if raw_origin_url:
        try:
            origin_canon = canonicalize_url(raw_origin_url)
        except ValueError:
            origin_canon = ""
        if origin_canon:
            if origin_canon in leased_doc_id_by_url:
                return leased_doc_id_by_url[origin_canon]
            origin_doc_id = compute_doc_id(origin_canon)
            if origin_doc_id in leased_doc_id_set:
                return origin_doc_id
    return None


def _extract_attachment_task(
    *,
    worker_id: str,
    item: Any,
    matched_doc_id: str | None,
    acquire_tika: Callable[[], TikaClient],
) -> _AttachmentExtractOutcome:
    """Read attachment bytes from spool, run Tika extraction, and always unlink spool file."""
    try:
        raw_bytes = _read_attachment_bytes(item)
        client = acquire_tika()
        extracted = extract_attachment_document(
            client,
            raw_bytes=raw_bytes,
            doc_type=item.doc_type,
            url_or_filename=getattr(item, "filename", "") or item.canonical_url,
            anchor_text=getattr(item, "anchor_text", None),
        )
        return _AttachmentExtractOutcome(
            worker_id=worker_id,
            item=item,
            matched_doc_id=matched_doc_id,
            extracted=extracted,
        )
    except (TikaExtractionError, OSError, ValueError) as exc:
        logger.warning(
            "Attachment extraction failed for %s (%s): %s",
            getattr(item, "canonical_url", "<unknown>"),
            getattr(item, "doc_type", "<unknown>"),
            exc,
        )
        return _AttachmentExtractOutcome(
            worker_id=worker_id,
            item=item,
            matched_doc_id=matched_doc_id,
            error_reason=f"tika_error:{exc}",
        )
    finally:
        _cleanup_spool_file(item)


class _TikaClientPool:
    """Thread-safe pool managing lazily created TikaClient instances."""

    def __init__(
        self,
        settings: CrawlerSettings,
        *,
        shared_client: TikaClient | None = None,
        client_factory: Callable[[], TikaClient] | None = None,
    ) -> None:
        self._settings = settings
        self._shared_client = shared_client
        self._client_factory = client_factory
        self._thread_local = threading.local()
        self._created: list[TikaClient] = []
        self._lock = threading.Lock()

    def acquire(self) -> TikaClient:
        if self._shared_client is not None:
            return self._shared_client
        if self._client_factory is not None:
            client = self._client_factory()
            with self._lock:
                self._created.append(client)
            return client
        client = getattr(self._thread_local, "client", None)
        if client is None:
            client = TikaClient(
                base_url=self._settings.tika_base_url,
                timeout_seconds=self._settings.tika_timeout_seconds,
            )
            self._thread_local.client = client
            with self._lock:
                self._created.append(client)
        return client

    def close_all(self) -> None:
        closed_ids: set[int] = set()
        for client in self._created:
            if id(client) in closed_ids:
                continue
            closed_ids.add(id(client))
            close_fn = getattr(client, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    logger.debug("Error closing TikaClient", exc_info=True)


@dataclass(slots=True)
class _CrawlMetrics:
    waves_completed: int = 0
    pages_crawled: int = 0
    items_seen: int = 0
    html_upserted: int = 0
    attachment_upserted: int = 0
    unchanged_skipped: int = 0
    gone_marked: int = 0
    transient_failures: int = 0
    docs_upserted: int = 0
    docs_deleted: int = 0
    new_urls_seeded: int = 0
    errors_count: int = 0
    doc_type_counts: dict[str, int] = field(default_factory=dict)


@dataclass(slots=True)
class _ParallelContext:
    settings: CrawlerSettings
    effective_tika_concurrency: int
    effective_max_per_subdomain: int
    lease_seconds: int
    max_pages_per_worker: int | None
    enable_playwright: bool
    timeout_seconds: float | None
    sync: bool
    allow_hosts: frozenset[str]
    db_kwargs: dict[str, Any]
    db_lock: threading.Lock | None
    search_client: httpx.Client | None
    tika_pool: _TikaClientPool
    stream_runner: Callable[..., Any] | None
    collect_runner: Callable[..., tuple[list[Any], int]]
    iter_items_fn: Callable[..., Iterable[Any]]
    lease_fn: Callable[..., Sequence[Any]]
    mark_done_fn: Callable[..., Any]
    mark_failed_fn: Callable[..., Any]
    mark_skipped_fn: Callable[..., Any]
    reclaim_fn: Callable[..., Any]
    release_fn: Callable[..., Any]
    seed_urls_fn: Callable[..., int]
    sync_fn: Callable[..., dict[str, int]]
    known_urls_fn: Callable[..., Mapping[str, Any]]

    def db_call(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        if self.db_lock is None:
            return call_with_supported_kwargs(fn, *args, **kwargs)
        with self.db_lock:
            return call_with_supported_kwargs(fn, *args, **kwargs)


@dataclass(slots=True)
class _WaveTracking:
    known_doc_ids: set[str]
    leased_count: int = 0
    outlink_candidates: list[str] = field(default_factory=list)
    seen_outlinks: set[str] = field(default_factory=set)
    healthy_workers: list[_WorkerBatchResult] = field(default_factory=list)
    done_ids: dict[str, list[str]] = field(default_factory=dict)
    discovered_done_ids: list[str] = field(default_factory=list)
    failed_reasons: dict[str, dict[str, list[str]]] = field(default_factory=dict)
    skipped_reasons: dict[str, dict[str, list[str]]] = field(default_factory=dict)
    resolved_ids: dict[str, set[str]] = field(default_factory=dict)
    pending_attachments: list[Any] = field(default_factory=list)


def _run_single_worker(
    ctx: _ParallelContext,
    *,
    worker_idx: int,
    quota: int,
    known_urls: Mapping[str, Any],
    pages_crawled_at_wave_start: int,
    worker_dirs: list[Path],
    worker_dirs_lock: threading.Lock,
) -> _WorkerBatchResult:
    worker_id = f"worker-{worker_idx}-{uuid.uuid4().hex[:8]}"
    raw_batch = list(
        ctx.db_call(
            ctx.lease_fn,
            worker_id,
            batch_size=quota,
            lease_seconds=ctx.lease_seconds,
            max_pages_per_subdomain=ctx.effective_max_per_subdomain,
            prefer_distinct_subdomains=True,
            **ctx.db_kwargs,
        )
        or ()
    )
    leased_targets = [
        target
        for raw_entry in raw_batch
        if (target := _coerce_leased_target(raw_entry)) is not None
    ]
    if not leased_targets:
        return _WorkerBatchResult(
            worker_id=worker_id,
            leased_targets=[],
            valid_targets=[],
            items=[],
            pages_crawled=0,
        )

    valid_targets: list[_LeasedTarget] = []
    skipped_reasons: dict[str, list[str]] = {}
    for target in leased_targets:
        if not _is_url_in_scope(target.canonical_url, ctx.allow_hosts):
            skipped_reasons.setdefault("out_of_scope", []).append(target.doc_id)
        elif detect_doc_type(target.canonical_url) is None:
            skipped_reasons.setdefault("unsupported_doc_type", []).append(target.doc_id)
        elif is_crawler_trap(target.canonical_url):
            skipped_reasons.setdefault("crawler_trap", []).append(target.doc_id)
        else:
            mod_blocked, mod_reason = is_moderation_blocked_url(target.canonical_url)
            if mod_blocked:
                skipped_reasons.setdefault(
                    f"moderation_blocked:{mod_reason or 'url_blocked'}", []
                ).append(target.doc_id)
            else:
                valid_targets.append(target)

    for reason, skip_ids in skipped_reasons.items():
        ctx.db_call(ctx.mark_skipped_fn, skip_ids, reason=reason, **ctx.db_kwargs)

    if not valid_targets:
        return _WorkerBatchResult(
            worker_id=worker_id,
            leased_targets=leased_targets,
            valid_targets=[],
            items=[],
            pages_crawled=0,
        )

    batch_urls = [target.canonical_url for target in valid_targets]
    worker_settings = _build_worker_settings(
        ctx.settings,
        batch_urls=batch_urls,
        max_pages_per_worker=ctx.max_pages_per_worker,
        pages_crawled_so_far=pages_crawled_at_wave_start,
    )

    common_kwargs: dict[str, Any] = {
        "seeds": batch_urls,
        "known_urls": known_urls,
        "enable_playwright": ctx.enable_playwright,
        "timeout_seconds": ctx.timeout_seconds,
    }
    if ctx.allow_hosts:
        common_kwargs["allow_hosts"] = sorted(ctx.allow_hosts)

    worker_dir: Path | None = None
    try:
        if ctx.stream_runner is not None:
            worker_dir = Path(tempfile.mkdtemp(prefix=f"hust_parallel_{worker_idx}_"))
            with worker_dirs_lock:
                worker_dirs.append(worker_dir)
            stream_res = call_with_supported_kwargs(
                ctx.stream_runner,
                worker_settings,
                output_dir=worker_dir,
                **common_kwargs,
            )
            worker_items = list(
                call_with_supported_kwargs(
                    ctx.iter_items_fn,
                    stream_res.jsonl_path,
                    load_attachment_bytes=False,
                )
            )
            worker_pages = max(0, int(getattr(stream_res, "pages_crawled", 0)))
        else:
            raw_items, raw_pages = call_with_supported_kwargs(
                ctx.collect_runner,
                worker_settings,
                **common_kwargs,
            )
            worker_items = list(raw_items)
            worker_pages = max(0, int(raw_pages))

        return _WorkerBatchResult(
            worker_id=worker_id,
            leased_targets=leased_targets,
            valid_targets=valid_targets,
            items=worker_items,
            pages_crawled=worker_pages,
            worker_dir=worker_dir,
        )
    except Exception as exc:
        logger.exception("Crawl worker %s failed", worker_id)
        try:
            ctx.db_call(ctx.release_fn, worker_id, **ctx.db_kwargs)
        except Exception:
            logger.exception("Failed to release leases for crashed worker %s", worker_id)
        return _WorkerBatchResult(
            worker_id=worker_id,
            leased_targets=leased_targets,
            valid_targets=valid_targets,
            items=[],
            pages_crawled=0,
            worker_dir=worker_dir,
            crashed=True,
            error_message=str(exc),
        )


def _process_worker_items(
    ctx: _ParallelContext,
    result: _WorkerBatchResult,
    metrics: _CrawlMetrics,
    tracking: _WaveTracking,
    tika_pool: ThreadPoolExecutor,
    tika_futures: list[Future[_AttachmentExtractOutcome]],
) -> None:
    wid = result.worker_id
    tracking.healthy_workers.append(result)
    tracking.done_ids[wid] = []
    tracking.failed_reasons[wid] = {}
    tracking.skipped_reasons[wid] = {}
    tracking.resolved_ids[wid] = set()

    metrics.pages_crawled += result.pages_crawled
    metrics.items_seen += len(result.items)

    leased_doc_id_set = {t.doc_id for t in result.valid_targets}
    leased_doc_id_by_url = {t.canonical_url: t.doc_id for t in result.valid_targets}

    for item in result.items:
        matched_doc_id = _match_leased_doc_id(
            item,
            leased_doc_id_set=leased_doc_id_set,
            leased_doc_id_by_url=leased_doc_id_by_url,
        )
        if isinstance(item, CrawledPagePayload):
            upsert_result = ctx.db_call(
                upsert_crawled_document,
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
                external_outlinks=getattr(item, "external_outlinks", ()),
                **ctx.db_kwargs,
            )
            increment_doc_type(metrics.doc_type_counts, item.doc_type)
            item_doc_id = str(getattr(item, "doc_id", "") or "").strip()
            if upsert_result == "SKIPPED_NON_2XX":
                metrics.errors_count += 1
                if matched_doc_id is not None:
                    tracking.failed_reasons[wid].setdefault(
                        f"non_2xx_http_{item.http_status}", []
                    ).append(matched_doc_id)
                    tracking.resolved_ids[wid].add(matched_doc_id)
                continue
            if upsert_result in ("MODERATED_REJECTED", "MODERATED_QUARANTINED"):
                if matched_doc_id is not None:
                    tracking.skipped_reasons.setdefault(wid, {}).setdefault(
                        f"moderation_blocked:{upsert_result.lower()}", []
                    ).append(matched_doc_id)
                    tracking.resolved_ids[wid].add(matched_doc_id)
                continue

            if upsert_result == "UPSERTED":
                metrics.html_upserted += 1
            else:
                metrics.unchanged_skipped += 1

            for cand in _collect_page_outlinks(item, allow_hosts=ctx.allow_hosts):
                if cand not in tracking.seen_outlinks:
                    tracking.seen_outlinks.add(cand)
                    tracking.outlink_candidates.append(cand)

            if matched_doc_id is not None:
                tracking.done_ids[wid].append(matched_doc_id)
                tracking.resolved_ids[wid].add(matched_doc_id)
            if item_doc_id and item_doc_id != matched_doc_id:
                tracking.discovered_done_ids.append(item_doc_id)

        elif _is_attachment_item(item):
            tracking.pending_attachments.append(item)
            tika_futures.append(
                tika_pool.submit(
                    _extract_attachment_task,
                    worker_id=wid,
                    item=item,
                    matched_doc_id=matched_doc_id,
                    acquire_tika=ctx.tika_pool.acquire,
                )
            )

        elif isinstance(item, CrawlStatusEvent):
            _process_status_event(
                ctx,
                wid=wid,
                item=item,
                matched_doc_id=matched_doc_id,
                metrics=metrics,
                tracking=tracking,
            )
        else:
            raise TypeError(f"Unsupported crawl item type: {type(item)!r}")


def _process_status_event(
    ctx: _ParallelContext,
    *,
    wid: str,
    item: CrawlStatusEvent,
    matched_doc_id: str | None,
    metrics: _CrawlMetrics,
    tracking: _WaveTracking,
) -> None:
    if item.event_type == "not_modified":
        ctx.db_call(
            record_not_modified,
            item.doc_id,
            etag=item.etag,
            last_modified=item.last_modified,
            **ctx.db_kwargs,
        )
        metrics.unchanged_skipped += 1
        if matched_doc_id is not None:
            tracking.done_ids[wid].append(matched_doc_id)
            tracking.resolved_ids[wid].add(matched_doc_id)
    elif item.event_type == "gone":
        marked = ctx.db_call(
            record_gone,
            item.doc_id,
            http_status=item.http_status if item.http_status is not None else 404,
            **ctx.db_kwargs,
        )
        if marked:
            metrics.gone_marked += 1
        if matched_doc_id is not None:
            tracking.done_ids[wid].append(matched_doc_id)
            tracking.resolved_ids[wid].add(matched_doc_id)
    elif item.event_type == "skipped":
        if matched_doc_id is not None:
            reason = getattr(item, "skip_reason", None) or "skipped"
            tracking.skipped_reasons.setdefault(wid, {}).setdefault(reason, []).append(
                matched_doc_id
            )
            tracking.resolved_ids[wid].add(matched_doc_id)
    elif item.event_type == "transient_failure":
        if item.doc_id.strip() in tracking.known_doc_ids:
            ctx.db_call(
                record_transient_failure,
                item.doc_id,
                http_status=item.http_status,
                **ctx.db_kwargs,
            )
        metrics.transient_failures += 1
        metrics.errors_count += 1
        if matched_doc_id is not None:
            reason = (
                f"transient_failure:http_{item.http_status}"
                if item.http_status is not None
                else "transient_failure"
            )
            tracking.failed_reasons[wid].setdefault(reason, []).append(matched_doc_id)
            tracking.resolved_ids[wid].add(matched_doc_id)
    else:
        raise ValueError(f"Unsupported CrawlStatusEvent event_type: {item.event_type!r}")


def _drain_tika_futures(
    ctx: _ParallelContext,
    tika_futures: list[Future[_AttachmentExtractOutcome]],
    metrics: _CrawlMetrics,
    tracking: _WaveTracking,
) -> None:
    for tika_future in as_completed(tika_futures):
        outcome = tika_future.result()
        item = outcome.item
        wid = outcome.worker_id
        if outcome.extracted is None:
            metrics.errors_count += 1
            if outcome.matched_doc_id is not None:
                reason = outcome.error_reason or "tika_extraction_error"
                tracking.failed_reasons[wid].setdefault(reason, []).append(
                    outcome.matched_doc_id
                )
                tracking.resolved_ids[wid].add(outcome.matched_doc_id)
            continue

        extracted = outcome.extracted
        upsert_result = ctx.db_call(
            upsert_crawled_document,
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
            **ctx.db_kwargs,
        )
        increment_doc_type(metrics.doc_type_counts, extracted.doc_type)
        item_doc_id = str(getattr(item, "doc_id", "") or "").strip()
        if upsert_result == "SKIPPED_NON_2XX":
            metrics.errors_count += 1
            if outcome.matched_doc_id is not None:
                tracking.failed_reasons[wid].setdefault(
                    f"non_2xx_http_{item.http_status}", []
                ).append(outcome.matched_doc_id)
                tracking.resolved_ids[wid].add(outcome.matched_doc_id)
            continue
        if upsert_result in ("MODERATED_REJECTED", "MODERATED_QUARANTINED"):
            if outcome.matched_doc_id is not None:
                tracking.skipped_reasons.setdefault(wid, {}).setdefault(
                    f"moderation_blocked:{upsert_result.lower()}", []
                ).append(outcome.matched_doc_id)
                tracking.resolved_ids[wid].add(outcome.matched_doc_id)
            continue

        if upsert_result == "UPSERTED":
            metrics.attachment_upserted += 1
        else:
            metrics.unchanged_skipped += 1

        if outcome.matched_doc_id is not None:
            tracking.done_ids[wid].append(outcome.matched_doc_id)
            tracking.resolved_ids[wid].add(outcome.matched_doc_id)
        if item_doc_id and item_doc_id != outcome.matched_doc_id:
            tracking.discovered_done_ids.append(item_doc_id)


def _finalize_wave_frontier(
    ctx: _ParallelContext,
    metrics: _CrawlMetrics,
    tracking: _WaveTracking,
) -> None:
    for result in tracking.healthy_workers:
        wid = result.worker_id
        done_ids = list(dict.fromkeys(tracking.done_ids.get(wid, ())))
        if done_ids:
            ctx.db_call(ctx.mark_done_fn, done_ids, worker_id=wid, **ctx.db_kwargs)

        done_set = set(done_ids)
        skipped_set: set[str] = set()
        for reason, skipped_ids in tracking.skipped_reasons.get(wid, {}).items():
            deduped_skipped = [
                doc_id for doc_id in dict.fromkeys(skipped_ids) if doc_id not in done_set
            ]
            if deduped_skipped:
                skipped_set.update(deduped_skipped)
                ctx.db_call(ctx.mark_skipped_fn, deduped_skipped, reason=reason, **ctx.db_kwargs)

        excluded_from_failed = done_set | skipped_set
        for reason, failed_ids in tracking.failed_reasons.get(wid, {}).items():
            deduped = [
                doc_id for doc_id in dict.fromkeys(failed_ids) if doc_id not in excluded_from_failed
            ]
            if deduped:
                ctx.db_call(ctx.mark_failed_fn, deduped, error=reason, **ctx.db_kwargs)

        resolved = tracking.resolved_ids.get(wid, set())
        uncollected = [
            target.doc_id
            for target in result.valid_targets
            if target.doc_id not in resolved
        ]
        if uncollected:
            ctx.db_call(
                ctx.mark_failed_fn,
                uncollected,
                error="not_collected_by_spider",
                **ctx.db_kwargs,
            )

    if tracking.discovered_done_ids:
        all_worker_done = {
            doc_id
            for ids in tracking.done_ids.values()
            for doc_id in ids
        }
        extra_done_ids = [
            doc_id
            for doc_id in dict.fromkeys(tracking.discovered_done_ids)
            if doc_id not in all_worker_done
        ]
        if extra_done_ids:
            ctx.db_call(ctx.mark_done_fn, extra_done_ids, **ctx.db_kwargs)

    if tracking.outlink_candidates:
        seeded_count = ctx.db_call(
            ctx.seed_urls_fn,
            tracking.outlink_candidates,
            discovery_source="outlink",
            skip_already_crawled=True,
            **ctx.db_kwargs,
        )
        metrics.new_urls_seeded += max(0, int(seeded_count or 0))

    if ctx.sync:
        sync_stats = ctx.db_call(
            ctx.sync_fn,
            search_service_base_url=ctx.settings.search_service_base_url,
            internal_api_key=ctx.settings.internal_api_key,
            batch_size=SYNC_BATCH_SIZE,
            client=ctx.search_client,
            **ctx.db_kwargs,
        )
        metrics.docs_upserted += int(sync_stats.get("upserted", 0))
        metrics.docs_deleted += int(sync_stats.get("deleted", 0))
        metrics.errors_count += int(sync_stats.get("upsert_failed", 0)) + int(
            sync_stats.get("delete_failed", 0)
        )


def _execute_wave(
    ctx: _ParallelContext,
    worker_quotas: Sequence[int],
    metrics: _CrawlMetrics,
) -> bool:
    """Execute one parallel wave; return False when frontier yielded zero targets."""
    ctx.db_call(ctx.reclaim_fn, **ctx.db_kwargs)
    known_urls = ctx.db_call(ctx.known_urls_fn, **ctx.db_kwargs)
    tracking = _WaveTracking(known_doc_ids=extract_known_doc_ids(known_urls))
    worker_dirs: list[Path] = []
    worker_dirs_lock = threading.Lock()
    pages_at_start = metrics.pages_crawled

    try:
        with (
            ThreadPoolExecutor(
                max_workers=len(worker_quotas),
                thread_name_prefix="crawl-worker",
            ) as worker_pool,
            ThreadPoolExecutor(
                max_workers=ctx.effective_tika_concurrency,
                thread_name_prefix="tika-worker",
            ) as tika_pool,
        ):
            worker_futures = [
                worker_pool.submit(
                    _run_single_worker,
                    ctx,
                    worker_idx=idx,
                    quota=quota,
                    known_urls=known_urls,
                    pages_crawled_at_wave_start=pages_at_start,
                    worker_dirs=worker_dirs,
                    worker_dirs_lock=worker_dirs_lock,
                )
                for idx, quota in enumerate(worker_quotas)
            ]
            tika_futures: list[Future[_AttachmentExtractOutcome]] = []

            for future in as_completed(worker_futures):
                result = future.result()
                tracking.leased_count += len(result.leased_targets)
                if result.crashed:
                    metrics.errors_count += 1
                    continue
                if not result.valid_targets:
                    continue
                _process_worker_items(ctx, result, metrics, tracking, tika_pool, tika_futures)

            _drain_tika_futures(ctx, tika_futures, metrics, tracking)
    finally:
        for pending_item in tracking.pending_attachments:
            _cleanup_spool_file(pending_item)
        for worker_dir in worker_dirs:
            shutil.rmtree(worker_dir, ignore_errors=True)

    if tracking.leased_count == 0:
        return False

    _finalize_wave_frontier(ctx, metrics, tracking)
    metrics.waves_completed += 1
    return True


def run_parallel_crawl(
    settings: CrawlerSettings | None = None,
    *,
    workers: int | None = None,
    waves: int = 1,
    wave_size: int | None = None,
    continuous: bool = False,
    tika_concurrency: int | None = None,
    sync: bool = True,
    enable_playwright: bool = True,
    max_pages_per_worker: int | None = None,
    lease_seconds: int = 600,
    max_pages_per_subdomain: int | None = None,
    allow_hosts: Sequence[str] | None = None,
    dsn: str | None = None,
    conn: Any | None = None,
    conn_factory: Callable[[], Any] | None = None,
    tika_client: TikaClient | None = None,
    tika_client_factory: Callable[[], TikaClient] | None = None,
    search_client: httpx.Client | None = None,
    spider_stream_runner: Callable[..., Any] | None = None,
    spider_runner: Callable[..., tuple[list[Any], int]] | None = None,
    iter_items_fn: Callable[..., Iterable[Any]] | None = None,
    lease_fn: Callable[..., Sequence[Any]] | None = None,
    mark_done_fn: Callable[..., Any] | None = None,
    mark_failed_fn: Callable[..., Any] | None = None,
    mark_skipped_fn: Callable[..., Any] | None = None,
    reclaim_fn: Callable[..., Any] | None = None,
    release_fn: Callable[..., Any] | None = None,
    seed_urls_fn: Callable[..., int] | None = None,
    sync_fn: Callable[..., dict[str, int]] | None = None,
    known_urls_fn: Callable[..., Mapping[str, Any]] | None = None,
    timeout_seconds: float | None = None,
) -> ParallelCrawlSummary:
    """Coordinate parallel frontier-leased spiders, parallel Tika extraction, and per-wave sync."""
    effective_settings = settings or CrawlerSettings.from_env()
    effective_workers = int(
        workers if workers is not None else getattr(effective_settings, "crawl_workers", 4)
    )
    effective_tika_concurrency = int(
        tika_concurrency
        if tika_concurrency is not None
        else getattr(effective_settings, "tika_concurrency", 6)
    )
    effective_wave_size = int(
        wave_size if wave_size is not None else getattr(effective_settings, "wave_size", 400)
    )
    effective_max_per_subdomain = int(
        max_pages_per_subdomain
        if max_pages_per_subdomain is not None
        else getattr(effective_settings, "max_pages_per_subdomain", 500)
    )

    if effective_workers < 1:
        raise ValueError(f"workers must be >= 1, got {effective_workers}")
    if effective_tika_concurrency < 1:
        raise ValueError(f"tika_concurrency must be >= 1, got {effective_tika_concurrency}")
    if effective_wave_size < 1:
        raise ValueError(f"wave_size must be >= 1, got {effective_wave_size}")
    if effective_max_per_subdomain < 0:
        raise ValueError(
            f"max_pages_per_subdomain must be >= 0, got {effective_max_per_subdomain}"
        )
    if lease_seconds < 1:
        raise ValueError(f"lease_seconds must be >= 1, got {lease_seconds}")
    if not continuous and waves < 1:
        raise ValueError(f"waves must be >= 1 when continuous=False, got {waves}")

    normalized_allow_hosts = frozenset(
        host.strip().lower().rstrip(".")
        for host in (allow_hosts or ())
        if host and host.strip()
    )
    # Prefer streaming spool mode unless caller explicitly passed only a collect runner.
    resolved_stream_runner = (
        None
        if (spider_runner is not None and spider_stream_runner is None)
        else (spider_stream_runner or run_spider_stream)
    )

    ctx = _ParallelContext(
        settings=effective_settings,
        effective_tika_concurrency=effective_tika_concurrency,
        effective_max_per_subdomain=effective_max_per_subdomain,
        lease_seconds=lease_seconds,
        max_pages_per_worker=max_pages_per_worker,
        enable_playwright=enable_playwright,
        timeout_seconds=timeout_seconds,
        sync=sync,
        allow_hosts=normalized_allow_hosts,
        db_kwargs={"dsn": dsn, "conn": conn, "conn_factory": conn_factory},
        db_lock=threading.Lock() if conn is not None else None,
        search_client=search_client,
        tika_pool=_TikaClientPool(
            effective_settings,
            shared_client=tika_client,
            client_factory=tika_client_factory,
        ),
        stream_runner=resolved_stream_runner,
        collect_runner=spider_runner or run_spider_collect,
        iter_items_fn=iter_items_fn or iter_spooled_items,
        lease_fn=lease_fn or lease_frontier_batch,
        mark_done_fn=mark_done_fn or mark_frontier_done,
        mark_failed_fn=mark_failed_fn or mark_frontier_failed,
        mark_skipped_fn=mark_skipped_fn or mark_frontier_skipped,
        reclaim_fn=reclaim_fn or reclaim_expired_leases,
        release_fn=release_fn or release_worker_leases,
        seed_urls_fn=seed_urls_fn or seed_frontier_urls,
        sync_fn=sync_fn or sync_all_pending,
        known_urls_fn=known_urls_fn or load_known_url_states,
    )

    run_id = ctx.db_call(create_crawl_run, **ctx.db_kwargs)
    metrics = _CrawlMetrics()

    try:
        while True:
            if not continuous and metrics.waves_completed >= waves:
                break
            if (
                effective_settings.max_pages > 0
                and metrics.pages_crawled >= effective_settings.max_pages
            ):
                break
            if effective_settings.max_pages > 0:
                remaining_budget = max(0, effective_settings.max_pages - metrics.pages_crawled)
                if remaining_budget == 0:
                    break
                wave_target = min(effective_wave_size, remaining_budget)
            else:
                wave_target = effective_wave_size

            worker_quotas = [
                quota
                for quota in _compute_worker_quotas(wave_target, effective_workers)
                if quota > 0
            ]
            if not worker_quotas:
                break
            if not _execute_wave(ctx, worker_quotas, metrics):
                break

        ctx.db_call(
            finish_crawl_run,
            run_id,
            status="COMPLETED",
            pages_crawled=metrics.pages_crawled,
            docs_upserted=metrics.docs_upserted,
            docs_deleted=metrics.docs_deleted,
            errors_count=metrics.errors_count,
            **ctx.db_kwargs,
        )
        return ParallelCrawlSummary(
            run_id=run_id,
            status="COMPLETED",
            waves_completed=metrics.waves_completed,
            workers=effective_workers,
            pages_crawled=metrics.pages_crawled,
            items_seen=metrics.items_seen,
            html_upserted=metrics.html_upserted,
            attachment_upserted=metrics.attachment_upserted,
            unchanged_skipped=metrics.unchanged_skipped,
            gone_marked=metrics.gone_marked,
            transient_failures=metrics.transient_failures,
            docs_upserted=metrics.docs_upserted,
            docs_deleted=metrics.docs_deleted,
            new_urls_seeded=metrics.new_urls_seeded,
            errors_count=metrics.errors_count,
            doc_type_counts=metrics.doc_type_counts,
        )
    except Exception:
        metrics.errors_count += 1
        logger.exception("Parallel crawl run %s failed fatally", run_id)
        try:
            ctx.db_call(
                finish_crawl_run,
                run_id,
                status="FAILED",
                pages_crawled=metrics.pages_crawled,
                docs_upserted=metrics.docs_upserted,
                docs_deleted=metrics.docs_deleted,
                errors_count=metrics.errors_count,
                **ctx.db_kwargs,
            )
        except Exception:
            logger.exception("Failed to record FAILED status for parallel crawl run %s", run_id)
        raise
    finally:
        ctx.tika_pool.close_all()
