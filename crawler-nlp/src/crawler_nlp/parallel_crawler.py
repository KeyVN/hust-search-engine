from __future__ import annotations

import importlib
import inspect
import json
import logging
import shutil
import tempfile
import threading
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from crawler_nlp.config import CrawlerSettings
from crawler_nlp.crawl_models import (
    AttachmentDownloadPayload,
    CrawledPagePayload,
    CrawlItem,
    CrawlStatusEvent,
    deserialize_crawl_item,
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
from crawler_nlp.url_utils import (
    canonicalize_url,
    compute_doc_id,
    detect_doc_type,
    extract_subdomain,
    is_allowed_hust_url,
)

try:
    from crawler_nlp.url_utils import is_crawler_trap
except ImportError:

    def is_crawler_trap(url: str) -> bool:
        return False


try:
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
except ImportError:

    @dataclass(frozen=True, slots=True)
    class FrontierItem:  # type: ignore[no-redef]
        """Fallback FrontierItem contract when crawler_nlp.frontier is not yet merged."""

        doc_id: str
        canonical_url: str
        subdomain: str
        depth: int = 0
        priority: int = 0
        discovery_source: str = "seed"
        retry_count: int = 0

    lease_frontier_batch = None  # type: ignore[assignment]
    mark_frontier_done = None  # type: ignore[assignment]
    mark_frontier_failed = None  # type: ignore[assignment]
    mark_frontier_skipped = None  # type: ignore[assignment]
    reclaim_expired_leases = None  # type: ignore[assignment]
    release_worker_leases = None  # type: ignore[assignment]
    seed_frontier_urls = None  # type: ignore[assignment]


try:
    from crawler_nlp.spider import (
        SpooledAttachment,
        SpiderStreamResult,
        iter_spooled_items,
        run_spider_stream,
    )

    _SPIDER_SPOOLED_ATTACHMENT_CLS: type[Any] | None = SpooledAttachment
except ImportError:
    _SPIDER_SPOOLED_ATTACHMENT_CLS = None
    run_spider_stream = None  # type: ignore[assignment]

    @dataclass(frozen=True, slots=True)
    class SpooledAttachment:  # type: ignore[no-redef]
        """Fallback SpooledAttachment contract matching crawler_nlp.spider."""

        doc_id: str
        canonical_url: str
        subdomain: str
        doc_type: str
        filename: str
        anchor_text: str
        spool_path: Path
        etag: str | None = None
        last_modified: str | None = None
        http_status: int = 200
        crawled_at: datetime | None = None
        extended_text: str = ""

        def read_bytes(self) -> bytes:
            return Path(self.spool_path).read_bytes()

    @dataclass(frozen=True, slots=True)
    class SpiderStreamResult:  # type: ignore[no-redef]
        """Fallback SpiderStreamResult contract matching crawler_nlp.spider."""

        jsonl_path: Path
        spool_dir: Path
        pages_crawled: int = 0
        items_count: int = 0

    def iter_spooled_items(  # type: ignore[no-redef]
        jsonl_path: Path,
        *,
        load_attachment_bytes: bool = False,
    ) -> Iterable[CrawlItem | SpooledAttachment]:
        """Fallback JSONL stream reader compatible with crawler_nlp.spider."""
        with Path(jsonl_path).open("r", encoding="utf-8") as fh:
            for line in fh:
                cleaned = line.strip()
                if not cleaned:
                    continue
                data = json.loads(cleaned)
                if data.get("kind") == "attachment_spool":
                    spool_path = Path(data["spool_path"])
                    raw_crawled_at = data.get("crawled_at")
                    crawled_at = (
                        datetime.fromisoformat(raw_crawled_at)
                        if isinstance(raw_crawled_at, str) and raw_crawled_at
                        else None
                    )
                    if load_attachment_bytes:
                        yield AttachmentDownloadPayload(
                            doc_id=str(data["doc_id"]),
                            canonical_url=str(data["canonical_url"]),
                            subdomain=str(data["subdomain"]),
                            doc_type=str(data["doc_type"]),
                            filename=str(data.get("filename") or ""),
                            anchor_text=str(data.get("anchor_text") or ""),
                            raw_bytes=spool_path.read_bytes(),
                            etag=data.get("etag"),
                            last_modified=data.get("last_modified"),
                            http_status=int(data.get("http_status", 200)),
                            crawled_at=crawled_at,
                            extended_text=str(data.get("extended_text") or ""),
                        )
                    else:
                        yield SpooledAttachment(
                            doc_id=str(data["doc_id"]),
                            canonical_url=str(data["canonical_url"]),
                            subdomain=str(data["subdomain"]),
                            doc_type=str(data["doc_type"]),
                            filename=str(data.get("filename") or ""),
                            anchor_text=str(data.get("anchor_text") or ""),
                            spool_path=spool_path,
                            etag=data.get("etag"),
                            last_modified=data.get("last_modified"),
                            http_status=int(data.get("http_status", 200)),
                            crawled_at=crawled_at,
                            extended_text=str(data.get("extended_text") or ""),
                        )
                else:
                    yield deserialize_crawl_item(data)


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


def _call_with_supported_kwargs(
    fn: Callable[..., Any],
    *args: Any,
    **kwargs: Any,
) -> Any:
    """Invoke fn passing only the keyword arguments accepted by its signature."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return fn(*args, **kwargs)
    params = sig.parameters
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return fn(*args, **kwargs)
    supported = {key: value for key, value in kwargs.items() if key in params}
    return fn(*args, **supported)


def _noop_frontier_fn(*_args: Any, **_kwargs: Any) -> int:
    return 0


def _resolve_frontier_fn(
    override: Callable[..., Any] | None,
    module_global: Callable[..., Any] | None,
    attr_name: str,
    *,
    required: bool = False,
) -> Callable[..., Any]:
    if override is not None:
        return override
    if module_global is not None:
        return module_global
    try:
        frontier_mod = importlib.import_module("crawler_nlp.frontier")
        resolved = getattr(frontier_mod, attr_name, None)
        if callable(resolved):
            return resolved
    except ImportError:
        pass
    if required:
        raise RuntimeError(
            f"crawler_nlp.frontier.{attr_name} is unavailable and no override hook was supplied"
        )
    return _noop_frontier_fn


def _resolve_spider_stream_fn(
    override: Callable[..., Any] | None,
) -> Callable[..., Any] | None:
    if override is not None:
        return override
    if run_spider_stream is not None:
        return run_spider_stream
    try:
        spider_mod = importlib.import_module("crawler_nlp.spider")
        resolved = getattr(spider_mod, "run_spider_stream", None)
        if callable(resolved):
            return resolved
    except ImportError:
        pass
    return None


def _increment_doc_type(counts: dict[str, int], doc_type: str) -> None:
    counts[doc_type] = counts.get(doc_type, 0) + 1


def _extract_known_doc_ids(known_urls: Mapping[str, Any]) -> set[str]:
    doc_ids: set[str] = set()
    for state in known_urls.values():
        raw_id = state.get("doc_id") if isinstance(state, Mapping) else getattr(state, "doc_id", None)
        if raw_id:
            cleaned = str(raw_id).strip()
            if cleaned:
                doc_ids.add(cleaned)
    return doc_ids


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
    if isinstance(item, AttachmentDownloadPayload):
        return True
    if _SPIDER_SPOOLED_ATTACHMENT_CLS is not None and isinstance(item, _SPIDER_SPOOLED_ATTACHMENT_CLS):
        return True
    if isinstance(item, SpooledAttachment):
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
    default_cap = max(len(batch_urls) * 2, 1)
    if max_pages_per_worker is not None:
        worker_max_pages = max(1, int(max_pages_per_worker))
    elif base_settings.max_pages > 0:
        remaining_global = max(1, base_settings.max_pages - pages_crawled_so_far)
        worker_max_pages = min(default_cap, remaining_global)
    else:
        worker_max_pages = default_cap

    return replace(
        base_settings,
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
        canon = canonicalize_url(raw_url)
        if canon in leased_doc_id_by_url:
            return leased_doc_id_by_url[canon]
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

    active_lease_fn = _resolve_frontier_fn(
        lease_fn, lease_frontier_batch, "lease_frontier_batch", required=True
    )
    active_reclaim_fn = _resolve_frontier_fn(
        reclaim_fn, reclaim_expired_leases, "reclaim_expired_leases"
    )
    active_mark_done_fn = _resolve_frontier_fn(
        mark_done_fn, mark_frontier_done, "mark_frontier_done"
    )
    active_mark_failed_fn = _resolve_frontier_fn(
        mark_failed_fn, mark_frontier_failed, "mark_frontier_failed"
    )
    active_mark_skipped_fn = _resolve_frontier_fn(
        mark_skipped_fn, mark_frontier_skipped, "mark_frontier_skipped"
    )
    active_release_fn = _resolve_frontier_fn(
        release_fn, release_worker_leases, "release_worker_leases"
    )
    active_seed_urls_fn = _resolve_frontier_fn(
        seed_urls_fn, seed_frontier_urls, "seed_frontier_urls"
    )
    active_sync_fn = sync_fn or sync_all_pending
    active_known_urls_fn = known_urls_fn or load_known_url_states

    # Prefer streaming spool mode unless caller explicitly passed only a collect runner.
    resolved_stream_runner = (
        None
        if (spider_runner is not None and spider_stream_runner is None)
        else _resolve_spider_stream_fn(spider_stream_runner)
    )
    active_collect_runner = spider_runner or run_spider_collect
    active_iter_items = iter_items_fn or iter_spooled_items

    db_kwargs: dict[str, Any] = {
        "dsn": dsn,
        "conn": conn,
        "conn_factory": conn_factory,
    }
    db_lock = threading.Lock() if conn is not None else None

    def _db_call(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        if db_lock is None:
            return _call_with_supported_kwargs(fn, *args, **kwargs)
        with db_lock:
            return _call_with_supported_kwargs(fn, *args, **kwargs)

    thread_local_tika = threading.local()
    created_tika_clients: list[TikaClient] = []
    tika_clients_lock = threading.Lock()

    def _acquire_tika_client() -> TikaClient:
        if tika_client is not None:
            return tika_client
        if tika_client_factory is not None:
            client = tika_client_factory()
            with tika_clients_lock:
                created_tika_clients.append(client)
            return client
        client = getattr(thread_local_tika, "client", None)
        if client is None:
            client = TikaClient(
                base_url=effective_settings.tika_base_url,
                timeout_seconds=effective_settings.tika_timeout_seconds,
            )
            thread_local_tika.client = client
            with tika_clients_lock:
                created_tika_clients.append(client)
        return client

    run_id = _db_call(create_crawl_run, **db_kwargs)

    waves_completed = 0
    pages_crawled = 0
    items_seen = 0
    html_upserted = 0
    attachment_upserted = 0
    unchanged_skipped = 0
    gone_marked = 0
    transient_failures = 0
    docs_upserted = 0
    docs_deleted = 0
    new_urls_seeded = 0
    errors_count = 0
    doc_type_counts: dict[str, int] = {}

    try:
        while True:
            if not continuous and waves_completed >= waves:
                break
            if effective_settings.max_pages > 0 and pages_crawled >= effective_settings.max_pages:
                break

            _db_call(active_reclaim_fn, **db_kwargs)
            known_urls = _db_call(active_known_urls_fn, **db_kwargs)
            known_doc_ids = _extract_known_doc_ids(known_urls)

            if effective_settings.max_pages > 0:
                remaining_budget = max(0, effective_settings.max_pages - pages_crawled)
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

            worker_dirs: list[Path] = []
            worker_dirs_lock = threading.Lock()
            pending_attachments_for_cleanup: list[Any] = []
            pages_crawled_at_wave_start = pages_crawled

            def _run_single_worker(worker_idx: int, quota: int) -> _WorkerBatchResult:
                worker_id = f"worker-{worker_idx}-{uuid.uuid4().hex[:8]}"
                raw_batch = list(
                    _db_call(
                        active_lease_fn,
                        worker_id,
                        batch_size=quota,
                        lease_seconds=lease_seconds,
                        max_pages_per_subdomain=effective_max_per_subdomain,
                        prefer_distinct_subdomains=True,
                        **db_kwargs,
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
                    if not _is_url_in_scope(target.canonical_url, normalized_allow_hosts):
                        skipped_reasons.setdefault("out_of_scope", []).append(target.doc_id)
                    elif detect_doc_type(target.canonical_url) is None:
                        skipped_reasons.setdefault("unsupported_doc_type", []).append(
                            target.doc_id
                        )
                    elif is_crawler_trap(target.canonical_url):
                        skipped_reasons.setdefault("crawler_trap", []).append(target.doc_id)
                    else:
                        valid_targets.append(target)

                for reason, skip_ids in skipped_reasons.items():
                    _db_call(active_mark_skipped_fn, skip_ids, reason=reason, **db_kwargs)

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
                    effective_settings,
                    batch_urls=batch_urls,
                    max_pages_per_worker=max_pages_per_worker,
                    pages_crawled_so_far=pages_crawled_at_wave_start,
                )

                worker_dir: Path | None = None
                try:
                    if resolved_stream_runner is not None:
                        worker_dir = Path(
                            tempfile.mkdtemp(prefix=f"hust_parallel_{worker_idx}_")
                        )
                        with worker_dirs_lock:
                            worker_dirs.append(worker_dir)

                        stream_kwargs: dict[str, Any] = {
                            "output_dir": worker_dir,
                            "seeds": batch_urls,
                            "known_urls": known_urls,
                            "enable_playwright": enable_playwright,
                            "timeout_seconds": timeout_seconds,
                        }
                        if normalized_allow_hosts:
                            stream_kwargs["allow_hosts"] = sorted(normalized_allow_hosts)

                        stream_res = _call_with_supported_kwargs(
                            resolved_stream_runner,
                            worker_settings,
                            **stream_kwargs,
                        )
                        worker_items = list(
                            _call_with_supported_kwargs(
                                active_iter_items,
                                stream_res.jsonl_path,
                                load_attachment_bytes=False,
                            )
                        )
                        worker_pages = max(0, int(getattr(stream_res, "pages_crawled", 0)))
                    else:
                        collect_kwargs: dict[str, Any] = {
                            "seeds": batch_urls,
                            "known_urls": known_urls,
                            "enable_playwright": enable_playwright,
                            "timeout_seconds": timeout_seconds,
                        }
                        if normalized_allow_hosts:
                            collect_kwargs["allow_hosts"] = sorted(normalized_allow_hosts)

                        raw_items, raw_pages = _call_with_supported_kwargs(
                            active_collect_runner,
                            worker_settings,
                            **collect_kwargs,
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
                        _db_call(active_release_fn, worker_id, **db_kwargs)
                    except Exception:
                        logger.exception(
                            "Failed to release leases for crashed worker %s", worker_id
                        )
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

            wave_leased_count = 0
            wave_outlink_candidates: list[str] = []
            seen_outlink_set: set[str] = set()
            healthy_workers: list[_WorkerBatchResult] = []
            worker_done_ids: dict[str, list[str]] = {}
            worker_failed_reasons: dict[str, dict[str, list[str]]] = {}
            worker_resolved_ids: dict[str, set[str]] = {}

            try:
                with (
                    ThreadPoolExecutor(
                        max_workers=len(worker_quotas),
                        thread_name_prefix="crawl-worker",
                    ) as worker_pool,
                    ThreadPoolExecutor(
                        max_workers=effective_tika_concurrency,
                        thread_name_prefix="tika-worker",
                    ) as tika_pool,
                ):
                    worker_futures: dict[Future[_WorkerBatchResult], int] = {
                        worker_pool.submit(_run_single_worker, idx, quota): idx
                        for idx, quota in enumerate(worker_quotas)
                    }
                    tika_futures: list[Future[_AttachmentExtractOutcome]] = []

                    for future in as_completed(worker_futures):
                        result = future.result()
                        wave_leased_count += len(result.leased_targets)
                        if result.crashed:
                            errors_count += 1
                            continue
                        if not result.valid_targets:
                            continue

                        healthy_workers.append(result)
                        worker_done_ids[result.worker_id] = []
                        worker_failed_reasons[result.worker_id] = {}
                        worker_resolved_ids[result.worker_id] = set()

                        pages_crawled += result.pages_crawled
                        items_seen += len(result.items)

                        leased_doc_id_set = {t.doc_id for t in result.valid_targets}
                        leased_doc_id_by_url = {
                            t.canonical_url: t.doc_id for t in result.valid_targets
                        }

                        for item in result.items:
                            matched_doc_id = _match_leased_doc_id(
                                item,
                                leased_doc_id_set=leased_doc_id_set,
                                leased_doc_id_by_url=leased_doc_id_by_url,
                            )
                            if isinstance(item, CrawledPagePayload):
                                upsert_result = _db_call(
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
                                    **db_kwargs,
                                )
                                _increment_doc_type(doc_type_counts, item.doc_type)
                                if upsert_result == "UPSERTED":
                                    html_upserted += 1
                                else:
                                    unchanged_skipped += 1

                                for cand in _collect_page_outlinks(
                                    item, allow_hosts=normalized_allow_hosts
                                ):
                                    if cand not in seen_outlink_set:
                                        seen_outlink_set.add(cand)
                                        wave_outlink_candidates.append(cand)

                                if matched_doc_id is not None:
                                    worker_done_ids[result.worker_id].append(matched_doc_id)
                                    worker_resolved_ids[result.worker_id].add(matched_doc_id)

                            elif _is_attachment_item(item):
                                pending_attachments_for_cleanup.append(item)
                                tika_futures.append(
                                    tika_pool.submit(
                                        _extract_attachment_task,
                                        worker_id=result.worker_id,
                                        item=item,
                                        matched_doc_id=matched_doc_id,
                                        acquire_tika=_acquire_tika_client,
                                    )
                                )

                            elif isinstance(item, CrawlStatusEvent):
                                if item.event_type == "not_modified":
                                    _db_call(
                                        record_not_modified,
                                        item.doc_id,
                                        etag=item.etag,
                                        last_modified=item.last_modified,
                                        **db_kwargs,
                                    )
                                    unchanged_skipped += 1
                                    if matched_doc_id is not None:
                                        worker_done_ids[result.worker_id].append(matched_doc_id)
                                        worker_resolved_ids[result.worker_id].add(matched_doc_id)
                                elif item.event_type == "gone":
                                    marked = _db_call(
                                        record_gone,
                                        item.doc_id,
                                        http_status=(
                                            item.http_status if item.http_status is not None else 404
                                        ),
                                        **db_kwargs,
                                    )
                                    if marked:
                                        gone_marked += 1
                                    if matched_doc_id is not None:
                                        worker_done_ids[result.worker_id].append(matched_doc_id)
                                        worker_resolved_ids[result.worker_id].add(matched_doc_id)
                                elif item.event_type == "transient_failure":
                                    if item.doc_id.strip() in known_doc_ids:
                                        _db_call(
                                            record_transient_failure,
                                            item.doc_id,
                                            http_status=item.http_status,
                                            **db_kwargs,
                                        )
                                    transient_failures += 1
                                    errors_count += 1
                                    if matched_doc_id is not None:
                                        reason = (
                                            f"transient_failure:http_{item.http_status}"
                                            if item.http_status is not None
                                            else "transient_failure"
                                        )
                                        worker_failed_reasons[result.worker_id].setdefault(
                                            reason, []
                                        ).append(matched_doc_id)
                                        worker_resolved_ids[result.worker_id].add(matched_doc_id)
                                else:
                                    raise ValueError(
                                        f"Unsupported CrawlStatusEvent event_type: {item.event_type!r}"
                                    )
                            else:
                                raise TypeError(f"Unsupported crawl item type: {type(item)!r}")

                    for tika_future in as_completed(tika_futures):
                        outcome = tika_future.result()
                        item = outcome.item
                        wid = outcome.worker_id
                        if outcome.extracted is None:
                            errors_count += 1
                            if outcome.matched_doc_id is not None:
                                reason = outcome.error_reason or "tika_extraction_error"
                                worker_failed_reasons[wid].setdefault(reason, []).append(
                                    outcome.matched_doc_id
                                )
                                worker_resolved_ids[wid].add(outcome.matched_doc_id)
                            continue

                        extracted = outcome.extracted
                        upsert_result = _db_call(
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
                            **db_kwargs,
                        )
                        _increment_doc_type(doc_type_counts, extracted.doc_type)
                        if upsert_result == "UPSERTED":
                            attachment_upserted += 1
                        else:
                            unchanged_skipped += 1

                        if outcome.matched_doc_id is not None:
                            worker_done_ids[wid].append(outcome.matched_doc_id)
                            worker_resolved_ids[wid].add(outcome.matched_doc_id)

            finally:
                for pending_item in pending_attachments_for_cleanup:
                    _cleanup_spool_file(pending_item)
                for worker_dir in worker_dirs:
                    shutil.rmtree(worker_dir, ignore_errors=True)

            if wave_leased_count == 0:
                break

            for result in healthy_workers:
                wid = result.worker_id
                done_ids = list(dict.fromkeys(worker_done_ids.get(wid, ())))
                if done_ids:
                    _db_call(active_mark_done_fn, done_ids, worker_id=wid, **db_kwargs)

                done_set = set(done_ids)
                for reason, failed_ids in worker_failed_reasons.get(wid, {}).items():
                    deduped = [doc_id for doc_id in dict.fromkeys(failed_ids) if doc_id not in done_set]
                    if deduped:
                        _db_call(active_mark_failed_fn, deduped, error=reason, **db_kwargs)

                resolved = worker_resolved_ids.get(wid, set())
                uncollected = [
                    target.doc_id
                    for target in result.valid_targets
                    if target.doc_id not in resolved
                ]
                if uncollected:
                    _db_call(
                        active_mark_failed_fn,
                        uncollected,
                        error="not_collected_by_spider",
                        **db_kwargs,
                    )

            if wave_outlink_candidates:
                seeded_count = _db_call(
                    active_seed_urls_fn,
                    wave_outlink_candidates,
                    discovery_source="outlink",
                    **db_kwargs,
                )
                new_urls_seeded += max(0, int(seeded_count or 0))

            if sync:
                sync_stats = _db_call(
                    active_sync_fn,
                    search_service_base_url=effective_settings.search_service_base_url,
                    internal_api_key=effective_settings.internal_api_key,
                    batch_size=SYNC_BATCH_SIZE,
                    client=search_client,
                    **db_kwargs,
                )
                docs_upserted += int(sync_stats.get("upserted", 0))
                docs_deleted += int(sync_stats.get("deleted", 0))
                errors_count += int(sync_stats.get("upsert_failed", 0)) + int(
                    sync_stats.get("delete_failed", 0)
                )

            waves_completed += 1

        _db_call(
            finish_crawl_run,
            run_id,
            status="COMPLETED",
            pages_crawled=pages_crawled,
            docs_upserted=docs_upserted,
            docs_deleted=docs_deleted,
            errors_count=errors_count,
            **db_kwargs,
        )
        return ParallelCrawlSummary(
            run_id=run_id,
            status="COMPLETED",
            waves_completed=waves_completed,
            workers=effective_workers,
            pages_crawled=pages_crawled,
            items_seen=items_seen,
            html_upserted=html_upserted,
            attachment_upserted=attachment_upserted,
            unchanged_skipped=unchanged_skipped,
            gone_marked=gone_marked,
            transient_failures=transient_failures,
            docs_upserted=docs_upserted,
            docs_deleted=docs_deleted,
            new_urls_seeded=new_urls_seeded,
            errors_count=errors_count,
            doc_type_counts=doc_type_counts,
        )
    except Exception:
        errors_count += 1
        logger.exception("Parallel crawl run %s failed fatally", run_id)
        try:
            _db_call(
                finish_crawl_run,
                run_id,
                status="FAILED",
                pages_crawled=pages_crawled,
                docs_upserted=docs_upserted,
                docs_deleted=docs_deleted,
                errors_count=errors_count,
                **db_kwargs,
            )
        except Exception:
            logger.exception("Failed to record FAILED status for parallel crawl run %s", run_id)
        raise
    finally:
        closed_ids: set[int] = set()
        for client in created_tika_clients:
            if id(client) in closed_ids:
                continue
            closed_ids.add(id(client))
            close_fn = getattr(client, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    logger.debug("Error closing TikaClient", exc_info=True)
