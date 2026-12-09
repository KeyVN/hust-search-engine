from __future__ import annotations

import threading
import weakref
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

import crawler_nlp.db as _db_module
import crawler_nlp.url_utils as _url_utils
from crawler_nlp.url_utils import (
    canonicalize_url,
    compute_doc_id,
    detect_doc_type,
    extract_subdomain,
    is_allowed_hust_url,
)

try:
    from crawler_nlp.url_utils import is_crawler_trap as _imported_is_crawler_trap
except ImportError:  # pragma: no cover - parallel workspace fallback

    def _imported_is_crawler_trap(url: str) -> bool:
        return False


is_crawler_trap = _imported_is_crawler_trap

connect_db = _db_module.connect_db
_ORIG_CONNECT_DB = _db_module.connect_db
_ORIG_ENSURE_FRONTIER_SCHEMA = getattr(_db_module, "ensure_frontier_schema", None)

VALID_FRONTIER_STATUSES: frozenset[str] = frozenset(
    {"PENDING", "LEASED", "DONE", "FAILED", "SKIPPED"}
)
DEFAULT_LEASE_SECONDS = 600
DEFAULT_MAX_PAGES_PER_SUBDOMAIN = 500
DEFAULT_MAX_RETRIES_RECLAIM = 5
DEFAULT_MAX_RETRIES_FAIL = 3
_DB_CHUNK_SIZE = 200
_DOCUMENT_LINKS_PAGE_SIZE = 500
_MAX_ERROR_LENGTH = 4000

_MIGRATION_LOCK = threading.Lock()
_FRONTIER_MIGRATED_CONNECTIONS: weakref.WeakKeyDictionary[Any, int] = weakref.WeakKeyDictionary()

_LEASE_PICK_CTE_SQL = """
WITH picked AS (
    SELECT doc_id
    FROM crawl_frontier
    WHERE status = 'PENDING'
      AND subdomain = %s
    ORDER BY priority DESC, depth ASC, created_at ASC, doc_id ASC
    LIMIT %s
    FOR UPDATE SKIP LOCKED
)
UPDATE crawl_frontier
SET status = 'LEASED',
    leased_by = %s,
    lease_expires_at = NOW() + (CAST(%s AS DOUBLE PRECISION) * INTERVAL '1 second'),
    updated_at = NOW()
WHERE doc_id IN (SELECT doc_id FROM picked)
RETURNING doc_id, canonical_url, subdomain, depth, priority, discovery_source, retry_count
"""


@dataclass(frozen=True, slots=True)
class FrontierItem:
    """A leased crawl frontier item assigned to a worker."""

    doc_id: str
    canonical_url: str
    subdomain: str
    depth: int = 0
    priority: int = 0
    discovery_source: str = "seed"
    retry_count: int = 0


@dataclass(slots=True)
class SubdomainCoverageStats:
    """Per-subdomain crawl frontier and crawled_documents coverage counters."""

    subdomain: str
    pending: int = 0
    leased: int = 0
    done: int = 0
    failed: int = 0
    skipped: int = 0
    crawled_docs: int = 0
    total_frontier: int = 0


@dataclass(frozen=True, slots=True)
class _PreparedSeed:
    doc_id: str
    canonical_url: str
    subdomain: str
    depth: int
    priority: int
    discovery_source: str


@dataclass(slots=True)
class _SubdomainCandidate:
    subdomain: str
    avail: int
    completed_score: int
    max_priority: int
    is_busy: bool


def _check_crawler_trap(url: str) -> bool:
    if is_crawler_trap is not _imported_is_crawler_trap:
        return bool(is_crawler_trap(url))
    url_utils_fn = getattr(_url_utils, "is_crawler_trap", None)
    if callable(url_utils_fn):
        return bool(url_utils_fn(url))
    return bool(is_crawler_trap(url))


def _ensure_frontier_schema_once(conn: Any) -> None:
    """Ensure base and frontier schemas exist without redundant DDL per connection."""
    _db_module.ensure_schema_once(conn)
    ensure_fn = getattr(_db_module, "ensure_frontier_schema", None)
    if not callable(ensure_fn):
        return

    unwrap = getattr(_db_module, "_unwrap_connection", None)
    raw_conn = unwrap(conn) if callable(unwrap) else conn
    if ensure_fn is _ORIG_ENSURE_FRONTIER_SCHEMA:
        migrated_conns = getattr(_db_module, "_MIGRATED_CONNECTIONS", None)
        try:
            if migrated_conns is not None and raw_conn in migrated_conns:
                return
        except TypeError:
            pass

    fn_id = id(ensure_fn)
    with _MIGRATION_LOCK:
        try:
            if _FRONTIER_MIGRATED_CONNECTIONS.get(raw_conn) == fn_id:
                return
        except TypeError:
            pass

    ensure_fn(conn)

    with _MIGRATION_LOCK:
        try:
            _FRONTIER_MIGRATED_CONNECTIONS[raw_conn] = fn_id
        except TypeError:
            pass


@contextmanager
def _open_from_factory(conn_factory: Callable[[], Any]) -> Iterator[Any]:
    resource = conn_factory()
    if hasattr(resource, "__enter__") and hasattr(resource, "__exit__"):
        with resource as managed_conn:
            yield managed_conn
            managed_conn.commit()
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


@contextmanager
def _use_db(
    *,
    dsn: str | None = None,
    conn: Any | None = None,
    conn_factory: Callable[[], Any] | None = None,
) -> Iterator[Any]:
    """Yield a DB connection; commit and close only when owned by this helper."""
    if conn is not None:
        _ensure_frontier_schema_once(conn)
        yield conn
        return

    if conn_factory is not None:
        with _open_from_factory(conn_factory) as managed_conn:
            _ensure_frontier_schema_once(managed_conn)
            yield managed_conn
        return

    connector = connect_db if connect_db is not _ORIG_CONNECT_DB else _db_module.connect_db
    with connector(dsn) as managed_conn:
        _ensure_frontier_schema_once(managed_conn)
        yield managed_conn
        managed_conn.commit()


def _dedupe_doc_ids(doc_ids: Sequence[str]) -> list[str]:
    seen: set[str] = set()
    cleaned: list[str] = []
    for raw_id in doc_ids:
        if not isinstance(raw_id, str):
            continue
        item = raw_id.strip()
        if item and item not in seen:
            seen.add(item)
            cleaned.append(item)
    return cleaned


def _chunked(items: Sequence[Any], size: int = _DB_CHUNK_SIZE) -> Iterator[Sequence[Any]]:
    for idx in range(0, len(items), size):
        yield items[idx : idx + size]


def _extract_raw_seed_fields(
    entry: str | Mapping[str, Any] | Any,
    *,
    default_source: str,
    default_depth: int,
    default_priority: int,
) -> tuple[str, int, int, str] | None:
    if isinstance(entry, str):
        raw_url = entry
        depth = default_depth
        priority = default_priority
        source = default_source
    elif isinstance(entry, Mapping):
        raw_url = (
            entry.get("canonical_url")
            or entry.get("url")
            or entry.get("target_url")
            or entry.get("base_url")
            or ""
        )
        raw_depth = entry.get("depth")
        raw_priority = entry.get("priority")
        raw_source = entry.get("discovery_source")
        depth = default_depth if raw_depth is None else int(raw_depth)
        priority = default_priority if raw_priority is None else int(raw_priority)
        source = str(raw_source).strip() if raw_source else default_source
    else:
        raw_url = (
            getattr(entry, "canonical_url", None)
            or getattr(entry, "url", None)
            or getattr(entry, "target_url", None)
            or getattr(entry, "base_url", None)
            or ""
        )
        raw_depth = getattr(entry, "depth", None)
        raw_priority = getattr(entry, "priority", None)
        raw_source = getattr(entry, "discovery_source", None)
        depth = default_depth if raw_depth is None else int(raw_depth)
        priority = default_priority if raw_priority is None else int(raw_priority)
        source = str(raw_source).strip() if raw_source else default_source

    if not isinstance(raw_url, str) or not raw_url.strip():
        return None

    clean_source = (source or "seed").strip()[:32] or "seed"
    return raw_url.strip(), max(0, depth), priority, clean_source


def _prepare_seed(
    entry: str | Mapping[str, Any] | Any,
    *,
    default_source: str,
    default_depth: int,
    default_priority: int,
) -> _PreparedSeed | None:
    extracted = _extract_raw_seed_fields(
        entry,
        default_source=default_source,
        default_depth=default_depth,
        default_priority=default_priority,
    )
    if extracted is None:
        return None

    raw_url, depth, priority, source = extracted
    if not is_allowed_hust_url(raw_url):
        return None
    try:
        canon = canonicalize_url(raw_url)
    except ValueError:
        return None
    if not is_allowed_hust_url(canon):
        return None
    if detect_doc_type(canon) is None:
        return None
    if _check_crawler_trap(canon):
        return None

    subdomain = extract_subdomain(canon)
    if not subdomain:
        return None

    return _PreparedSeed(
        doc_id=compute_doc_id(canon),
        canonical_url=canon,
        subdomain=subdomain[:255],
        depth=depth,
        priority=priority,
        discovery_source=source,
    )


def _prepare_seeds_deduped(
    urls: Iterable[str | Mapping[str, Any]],
    *,
    discovery_source: str,
    default_depth: int,
    default_priority: int,
) -> list[_PreparedSeed]:
    if isinstance(urls, (str, bytes)):
        raise TypeError("urls must be a sequence or iterable of URLs, not str/bytes")

    by_doc_id: dict[str, _PreparedSeed] = {}
    for entry in urls:
        prepared = _prepare_seed(
            entry,
            default_source=discovery_source,
            default_depth=default_depth,
            default_priority=default_priority,
        )
        if prepared is None:
            continue
        existing = by_doc_id.get(prepared.doc_id)
        if existing is None:
            by_doc_id[prepared.doc_id] = prepared
        else:
            by_doc_id[prepared.doc_id] = _PreparedSeed(
                doc_id=existing.doc_id,
                canonical_url=existing.canonical_url,
                subdomain=existing.subdomain,
                depth=min(existing.depth, prepared.depth),
                priority=max(existing.priority, prepared.priority),
                discovery_source=(
                    prepared.discovery_source
                    if prepared.priority > existing.priority
                    else existing.discovery_source
                ),
            )
    return list(by_doc_id.values())


def _filter_already_crawled_ids(cur: Any, doc_ids: Sequence[str]) -> set[str]:
    if not doc_ids:
        return set()
    cur.execute(
        """
        SELECT doc_id
        FROM crawled_documents
        WHERE doc_id = ANY(%s)
          AND sync_status IN ('SYNCED', 'PENDING_UPSERT')
        """,
        (list(doc_ids),),
    )
    return {str(row[0]).strip() for row in cur.fetchall() if row and row[0]}


def _insert_seed_chunks(
    cur: Any,
    seeds: Sequence[_PreparedSeed],
    *,
    skip_already_crawled: bool,
) -> int:
    inserted_total = 0
    for chunk in _chunked(seeds, _DB_CHUNK_SIZE):
        candidates = list(chunk)
        if skip_already_crawled:
            crawled_ids = _filter_already_crawled_ids(
                cur,
                [seed.doc_id for seed in candidates],
            )
            candidates = [seed for seed in candidates if seed.doc_id not in crawled_ids]
        if not candidates:
            continue

        placeholders = ", ".join(
            "(%s, %s, %s, %s, %s, %s, 'PENDING', 0, NOW(), NOW())" for _ in candidates
        )
        params: list[Any] = []
        for seed in candidates:
            params.extend(
                (
                    seed.doc_id,
                    seed.canonical_url,
                    seed.subdomain,
                    seed.depth,
                    seed.priority,
                    seed.discovery_source,
                )
            )
        cur.execute(
            f"""
            INSERT INTO crawl_frontier (
                doc_id,
                canonical_url,
                subdomain,
                depth,
                priority,
                discovery_source,
                status,
                retry_count,
                created_at,
                updated_at
            ) VALUES {placeholders}
            ON CONFLICT DO NOTHING
            RETURNING doc_id
            """,
            params,
        )
        inserted_ids = {str(row[0]).strip() for row in cur.fetchall() if row and row[0]}
        inserted_total += len(inserted_ids)

        conflicted = [seed for seed in candidates if seed.doc_id not in inserted_ids]
        if conflicted:
            _upgrade_pending_priorities(cur, conflicted)

    return inserted_total


def _upgrade_pending_priorities(cur: Any, conflicted: Sequence[_PreparedSeed]) -> None:
    cur.execute(
        """
        SELECT doc_id, priority
        FROM crawl_frontier
        WHERE doc_id = ANY(%s)
          AND status = 'PENDING'
        """,
        ([seed.doc_id for seed in conflicted],),
    )
    existing_priorities = {
        str(row[0]).strip(): int(row[1]) for row in cur.fetchall() if row and row[0]
    }
    for seed in conflicted:
        current_prio = existing_priorities.get(seed.doc_id)
        if current_prio is not None and seed.priority > current_prio:
            cur.execute(
                """
                UPDATE crawl_frontier
                SET priority = %s,
                    updated_at = NOW()
                WHERE doc_id = %s
                  AND status = 'PENDING'
                  AND priority < %s
                """,
                (seed.priority, seed.doc_id, seed.priority),
            )


def seed_frontier_urls(
    urls: Iterable[str | Mapping[str, Any]],
    *,
    discovery_source: str = "seed",
    default_depth: int = 0,
    default_priority: int = 0,
    skip_already_crawled: bool = False,
    dsn: str | None = None,
    conn: Any | None = None,
    conn_factory: Callable[[], Any] | None = None,
) -> int:
    """Filter, canonicalize, and batch-insert URLs into crawl_frontier; return new row count."""
    prepared = _prepare_seeds_deduped(
        urls,
        discovery_source=discovery_source,
        default_depth=default_depth,
        default_priority=default_priority,
    )
    if not prepared:
        return 0

    with _use_db(dsn=dsn, conn=conn, conn_factory=conn_factory) as db_conn:
        with db_conn.cursor() as cur:
            return _insert_seed_chunks(
                cur,
                prepared,
                skip_already_crawled=skip_already_crawled,
            )


def seed_frontier_from_document_links(
    *,
    limit: int | None = None,
    default_priority: int = 2,
    skip_crawled: bool = True,
    dsn: str | None = None,
    conn: Any | None = None,
    conn_factory: Callable[[], Any] | None = None,
) -> int:
    """Seed crawl_frontier from distinct unseeded target_urls in document_links."""
    if limit is not None:
        if limit < 0:
            raise ValueError(f"limit must be >= 0, got {limit}")
        if limit == 0:
            return 0

    crawled_filter_sql = ""
    if skip_crawled:
        crawled_filter_sql = """
          AND NOT EXISTS (
              SELECT 1
              FROM crawled_documents cd
              WHERE cd.sync_status IN ('SYNCED', 'PENDING_UPSERT')
                AND (
                    cd.canonical_url = dl.target_url
                    OR (dl.target_doc_id IS NOT NULL AND cd.doc_id = dl.target_doc_id)
                )
          )
        """

    base_where = f"""
        WHERE dl.target_url IS NOT NULL
          AND dl.target_url <> ''
          AND NOT EXISTS (
              SELECT 1
              FROM crawl_frontier cf
              WHERE cf.canonical_url = dl.target_url
                 OR (dl.target_doc_id IS NOT NULL AND cf.doc_id = dl.target_doc_id)
          )
        {crawled_filter_sql}
    """

    first_page_sql = f"""
        SELECT DISTINCT dl.target_url
        FROM document_links dl
        {base_where}
        ORDER BY dl.target_url ASC
        LIMIT %s
    """
    next_page_sql = f"""
        SELECT DISTINCT dl.target_url
        FROM document_links dl
        {base_where}
          AND dl.target_url > %s
        ORDER BY dl.target_url ASC
        LIMIT %s
    """

    page_size = (
        _DOCUMENT_LINKS_PAGE_SIZE
        if limit is None
        else min(1000, max(limit * 2, 100))
    )
    seen_doc_ids: set[str] = set()
    inserted_total = 0
    last_target_url: str | None = None

    with _use_db(dsn=dsn, conn=conn, conn_factory=conn_factory) as db_conn:
        with db_conn.cursor() as cur:
            while True:
                if last_target_url is None:
                    cur.execute(first_page_sql, (page_size,))
                else:
                    cur.execute(next_page_sql, (last_target_url, page_size))
                rows = cur.fetchall()
                if not rows:
                    break

                last_target_url = str(rows[-1][0])
                raw_urls = [str(row[0]) for row in rows if row and row[0]]
                prepared = _prepare_seeds_deduped(
                    raw_urls,
                    discovery_source="document_links",
                    default_depth=1,
                    default_priority=default_priority,
                )
                candidates = [seed for seed in prepared if seed.doc_id not in seen_doc_ids]
                for seed in candidates:
                    seen_doc_ids.add(seed.doc_id)

                if candidates and limit is not None:
                    remaining = limit - inserted_total
                    if remaining <= 0:
                        break
                    candidates = _filter_unseeded_candidates(
                        cur,
                        candidates,
                        skip_crawled=skip_crawled,
                    )[:remaining]

                if candidates:
                    inserted_total += _insert_seed_chunks(
                        cur,
                        candidates,
                        skip_already_crawled=skip_crawled,
                    )

                if limit is not None and inserted_total >= limit:
                    break
                if len(rows) < page_size:
                    break

    return inserted_total


def _filter_unseeded_candidates(
    cur: Any,
    candidates: Sequence[_PreparedSeed],
    *,
    skip_crawled: bool,
) -> list[_PreparedSeed]:
    if not candidates:
        return []
    candidate_ids = [seed.doc_id for seed in candidates]
    existing_frontier: set[str] = set()
    for chunk in _chunked(candidate_ids, _DB_CHUNK_SIZE):
        cur.execute(
            "SELECT doc_id FROM crawl_frontier WHERE doc_id = ANY(%s)",
            (list(chunk),),
        )
        existing_frontier.update(str(row[0]).strip() for row in cur.fetchall() if row and row[0])

    crawled_ids: set[str] = set()
    if skip_crawled:
        for chunk in _chunked(candidate_ids, _DB_CHUNK_SIZE):
            crawled_ids.update(_filter_already_crawled_ids(cur, list(chunk)))

    blocked = existing_frontier | crawled_ids
    return [seed for seed in candidates if seed.doc_id not in blocked]


def seed_frontier_from_discovered_subdomains(
    *,
    default_priority: int = 5,
    skip_already_crawled: bool = False,
    dsn: str | None = None,
    conn: Any | None = None,
    conn_factory: Callable[[], Any] | None = None,
) -> int:
    """Seed crawl_frontier from alive base_urls in discovered_subdomains."""
    with _use_db(dsn=dsn, conn=conn, conn_factory=conn_factory) as db_conn:
        with db_conn.cursor() as cur:
            cur.execute(
                """
                SELECT base_url
                FROM discovered_subdomains
                WHERE is_alive = TRUE
                  AND base_url IS NOT NULL
                  AND base_url <> ''
                ORDER BY subdomain ASC
                """
            )
            base_urls = [str(row[0]) for row in cur.fetchall() if row and row[0]]
            if not base_urls:
                return 0
            prepared = _prepare_seeds_deduped(
                base_urls,
                discovery_source="subdomain_discovery",
                default_depth=0,
                default_priority=default_priority,
            )
            if not prepared:
                return 0
            return _insert_seed_chunks(
                cur,
                prepared,
                skip_already_crawled=skip_already_crawled,
            )


def _reclaim_expired_leases_in_cur(cur: Any, *, max_retries: int) -> int:
    cur.execute(
        """
        UPDATE crawl_frontier
        SET status = CASE WHEN retry_count + 1 < %s THEN 'PENDING' ELSE 'FAILED' END,
            retry_count = retry_count + 1,
            leased_by = NULL,
            lease_expires_at = NULL,
            last_error = 'lease_expired',
            updated_at = NOW()
        WHERE status = 'LEASED'
          AND lease_expires_at IS NOT NULL
          AND lease_expires_at < NOW()
        RETURNING doc_id
        """,
        (max_retries,),
    )
    return len(cur.fetchall())


def reclaim_expired_leases(
    *,
    max_retries: int = DEFAULT_MAX_RETRIES_RECLAIM,
    dsn: str | None = None,
    conn: Any | None = None,
    conn_factory: Callable[[], Any] | None = None,
) -> int:
    """Return expired LEASED rows to PENDING or FAILED if retries exceeded."""
    if max_retries < 1:
        raise ValueError(f"max_retries must be >= 1, got {max_retries}")

    with _use_db(dsn=dsn, conn=conn, conn_factory=conn_factory) as db_conn:
        with db_conn.cursor() as cur:
            return _reclaim_expired_leases_in_cur(cur, max_retries=max_retries)


def _load_subdomain_candidates(
    cur: Any,
    *,
    worker_id: str,
    max_pages_per_subdomain: int,
    exclude_subdomains: set[str],
) -> list[_SubdomainCandidate]:
    cur.execute(
        """
        SELECT
            subdomain,
            SUM(CASE WHEN status = 'PENDING' THEN 1 ELSE 0 END) AS pending_cnt,
            SUM(CASE WHEN status = 'LEASED' THEN 1 ELSE 0 END) AS leased_cnt,
            SUM(CASE WHEN status = 'DONE' THEN 1 ELSE 0 END) AS done_cnt,
            SUM(
                CASE
                    WHEN status = 'LEASED' AND (leased_by IS NULL OR leased_by <> %s) THEN 1
                    ELSE 0
                END
            ) AS other_leased_cnt,
            MAX(CASE WHEN status = 'PENDING' THEN priority ELSE NULL END) AS max_priority
        FROM crawl_frontier
        GROUP BY subdomain
        HAVING SUM(CASE WHEN status = 'PENDING' THEN 1 ELSE 0 END) > 0
        """,
        (worker_id,),
    )
    frontier_rows = cur.fetchall()
    if not frontier_rows:
        return []

    filtered_rows: list[tuple[str, int, int, int, int, int]] = []
    candidate_subdomains: list[str] = []
    for row in frontier_rows:
        sub = str(row[0]).strip()
        if not sub or sub.lower() in exclude_subdomains:
            continue
        pending_cnt = int(row[1] or 0)
        leased_cnt = int(row[2] or 0)
        done_cnt = int(row[3] or 0)
        other_leased_cnt = int(row[4] or 0)
        max_priority = int(row[5] or 0)

        cap_used = done_cnt + leased_cnt
        if max_pages_per_subdomain > 0:
            remaining_cap = max_pages_per_subdomain - cap_used
            if remaining_cap <= 0:
                continue
            avail = min(pending_cnt, remaining_cap)
        else:
            avail = pending_cnt

        if avail <= 0:
            continue
        filtered_rows.append(
            (sub, avail, cap_used, other_leased_cnt, max_priority, pending_cnt)
        )
        candidate_subdomains.append(sub)

    if not candidate_subdomains:
        return []

    crawled_counts: dict[str, int] = {}
    for chunk in _chunked(candidate_subdomains, _DB_CHUNK_SIZE):
        cur.execute(
            """
            SELECT subdomain, COUNT(*) AS crawled_cnt
            FROM crawled_documents
            WHERE subdomain = ANY(%s)
              AND sync_status NOT IN ('DELETED', 'PENDING_DELETE')
            GROUP BY subdomain
            """,
            (list(chunk),),
        )
        for row in cur.fetchall():
            if row and row[0]:
                crawled_counts[str(row[0]).strip()] = int(row[1] or 0)

    candidates = [
        _SubdomainCandidate(
            subdomain=sub,
            avail=avail,
            completed_score=crawled_counts.get(sub, 0) + cap_used,
            max_priority=max_priority,
            is_busy=other_leased_cnt > 0,
        )
        for sub, avail, cap_used, other_leased_cnt, max_priority, _ in filtered_rows
    ]
    candidates.sort(key=lambda c: (c.completed_score, -c.max_priority, c.subdomain))
    return candidates


def _compute_round_robin_quotas(
    candidates: Sequence[_SubdomainCandidate],
    needed: int,
) -> dict[str, int]:
    quotas: dict[str, int] = {c.subdomain: 0 for c in candidates if c.avail > 0}
    remaining = needed
    while remaining > 0:
        progressed = False
        for c in candidates:
            if remaining == 0:
                break
            current = quotas.get(c.subdomain, 0)
            if current < c.avail:
                quotas[c.subdomain] = current + 1
                remaining -= 1
                progressed = True
        if not progressed:
            break
    return {sub: q for sub, q in quotas.items() if q > 0}


def _row_to_frontier_item(row: tuple[Any, ...]) -> FrontierItem:
    return FrontierItem(
        doc_id=str(row[0]).strip(),
        canonical_url=str(row[1]).strip(),
        subdomain=str(row[2]).strip(),
        depth=int(row[3] or 0),
        priority=int(row[4] or 0),
        discovery_source=str(row[5] or "seed").strip(),
        retry_count=int(row[6] or 0),
    )


def _lease_from_tier(
    cur: Any,
    candidates: Sequence[_SubdomainCandidate],
    *,
    needed: int,
    worker_id: str,
    lease_seconds: int,
) -> list[FrontierItem]:
    if needed <= 0 or not candidates:
        return []

    by_subdomain: dict[str, list[FrontierItem]] = {c.subdomain: [] for c in candidates}
    total_leased = 0

    while total_leased < needed:
        quotas = _compute_round_robin_quotas(candidates, needed - total_leased)
        if not quotas:
            break

        leased_this_pass = 0
        for c in candidates:
            quota = quotas.get(c.subdomain, 0)
            if quota <= 0:
                continue

            cur.execute(
                _LEASE_PICK_CTE_SQL,
                (c.subdomain, quota, worker_id, lease_seconds),
            )
            picked_items = [_row_to_frontier_item(row) for row in cur.fetchall()]
            picked_items.sort(key=lambda item: (-item.priority, item.depth, item.doc_id))
            by_subdomain[c.subdomain].extend(picked_items)
            got = len(picked_items)
            leased_this_pass += got
            total_leased += got
            if got < quota:
                c.avail = 0
            else:
                c.avail = max(0, c.avail - got)

        if leased_this_pass == 0:
            break

    ordered: list[FrontierItem] = []
    max_bucket = max((len(items) for items in by_subdomain.values()), default=0)
    for idx in range(max_bucket):
        for c in candidates:
            bucket = by_subdomain[c.subdomain]
            if idx < len(bucket):
                ordered.append(bucket[idx])
    return ordered


def lease_frontier_batch(
    worker_id: str,
    *,
    batch_size: int = 100,
    lease_seconds: int = DEFAULT_LEASE_SECONDS,
    max_pages_per_subdomain: int = DEFAULT_MAX_PAGES_PER_SUBDOMAIN,
    exclude_subdomains: Sequence[str] = (),
    prefer_distinct_subdomains: bool = True,
    reclaim_expired: bool = True,
    max_retries: int = DEFAULT_MAX_RETRIES_RECLAIM,
    dsn: str | None = None,
    conn: Any | None = None,
    conn_factory: Callable[[], Any] | None = None,
) -> list[FrontierItem]:
    """Lease a domain-fair round-robin batch using PostgreSQL FOR UPDATE SKIP LOCKED."""
    clean_worker = worker_id.strip()
    if not clean_worker:
        raise ValueError("worker_id must not be blank")
    if batch_size < 0:
        raise ValueError(f"batch_size must be >= 0, got {batch_size}")
    if lease_seconds < 1:
        raise ValueError(f"lease_seconds must be >= 1, got {lease_seconds}")
    if max_pages_per_subdomain < 0:
        raise ValueError(
            f"max_pages_per_subdomain must be >= 0, got {max_pages_per_subdomain}"
        )
    if max_retries < 1:
        raise ValueError(f"max_retries must be >= 1, got {max_retries}")
    if batch_size == 0:
        return []

    excluded_set = {
        sub.strip().lower() for sub in exclude_subdomains if isinstance(sub, str) and sub.strip()
    }

    with _use_db(dsn=dsn, conn=conn, conn_factory=conn_factory) as db_conn:
        with db_conn.cursor() as cur:
            if reclaim_expired:
                _reclaim_expired_leases_in_cur(cur, max_retries=max_retries)

            candidates = _load_subdomain_candidates(
                cur,
                worker_id=clean_worker,
                max_pages_per_subdomain=max_pages_per_subdomain,
                exclude_subdomains=excluded_set,
            )
            if not candidates:
                return []

            if prefer_distinct_subdomains:
                tier1 = [c for c in candidates if not c.is_busy]
                tier2 = [c for c in candidates if c.is_busy]
            else:
                tier1 = candidates
                tier2 = []

            leased = _lease_from_tier(
                cur,
                tier1,
                needed=batch_size,
                worker_id=clean_worker,
                lease_seconds=lease_seconds,
            )
            if len(leased) < batch_size and tier2:
                leased.extend(
                    _lease_from_tier(
                        cur,
                        tier2,
                        needed=batch_size - len(leased),
                        worker_id=clean_worker,
                        lease_seconds=lease_seconds,
                    )
                )
            return leased


def _update_frontier_terminal_or_retry(
    doc_ids: Sequence[str],
    *,
    sql_without_worker: str,
    sql_with_worker: str,
    prefix_params: tuple[Any, ...],
    worker_id: str | None,
    dsn: str | None,
    conn: Any | None,
    conn_factory: Callable[[], Any] | None,
) -> int:
    clean_ids = _dedupe_doc_ids(doc_ids)
    if not clean_ids:
        return 0

    clean_worker = worker_id.strip() if isinstance(worker_id, str) and worker_id.strip() else None
    updated = 0
    with _use_db(dsn=dsn, conn=conn, conn_factory=conn_factory) as db_conn:
        with db_conn.cursor() as cur:
            for chunk in _chunked(clean_ids, _DB_CHUNK_SIZE):
                chunk_list = list(chunk)
                if clean_worker is not None:
                    cur.execute(sql_with_worker, (*prefix_params, chunk_list, clean_worker))
                else:
                    cur.execute(sql_without_worker, (*prefix_params, chunk_list))
                updated += len(cur.fetchall())
    return updated


def mark_frontier_done(
    doc_ids: Sequence[str],
    *,
    worker_id: str | None = None,
    dsn: str | None = None,
    conn: Any | None = None,
    conn_factory: Callable[[], Any] | None = None,
) -> int:
    """Mark frontier records as DONE and clear lease metadata."""
    base_sql = """
        UPDATE crawl_frontier
        SET status = 'DONE',
            leased_by = NULL,
            lease_expires_at = NULL,
            last_error = NULL,
            updated_at = NOW()
        WHERE doc_id = ANY(%s)
    """
    return _update_frontier_terminal_or_retry(
        doc_ids,
        sql_without_worker=f"{base_sql} RETURNING doc_id",
        sql_with_worker=f"{base_sql} AND leased_by = %s RETURNING doc_id",
        prefix_params=(),
        worker_id=worker_id,
        dsn=dsn,
        conn=conn,
        conn_factory=conn_factory,
    )


def mark_frontier_failed(
    doc_ids: Sequence[str],
    *,
    error: str | None = None,
    max_retries: int = DEFAULT_MAX_RETRIES_FAIL,
    worker_id: str | None = None,
    dsn: str | None = None,
    conn: Any | None = None,
    conn_factory: Callable[[], Any] | None = None,
) -> int:
    """Increment retry_count; return to PENDING if retry_count + 1 < max_retries else FAILED."""
    if max_retries < 1:
        raise ValueError(f"max_retries must be >= 1, got {max_retries}")

    clean_error = error.strip()[:_MAX_ERROR_LENGTH] if isinstance(error, str) and error.strip() else None
    base_sql = """
        UPDATE crawl_frontier
        SET status = CASE WHEN retry_count + 1 < %s THEN 'PENDING' ELSE 'FAILED' END,
            retry_count = retry_count + 1,
            leased_by = NULL,
            lease_expires_at = NULL,
            last_error = COALESCE(%s, last_error),
            updated_at = NOW()
        WHERE doc_id = ANY(%s)
    """
    return _update_frontier_terminal_or_retry(
        doc_ids,
        sql_without_worker=f"{base_sql} RETURNING doc_id",
        sql_with_worker=f"{base_sql} AND leased_by = %s RETURNING doc_id",
        prefix_params=(max_retries, clean_error),
        worker_id=worker_id,
        dsn=dsn,
        conn=conn,
        conn_factory=conn_factory,
    )


def mark_frontier_skipped(
    doc_ids: Sequence[str],
    *,
    reason: str | None = None,
    worker_id: str | None = None,
    dsn: str | None = None,
    conn: Any | None = None,
    conn_factory: Callable[[], Any] | None = None,
) -> int:
    """Mark frontier records as SKIPPED and clear lease metadata."""
    clean_reason = (
        reason.strip()[:_MAX_ERROR_LENGTH] if isinstance(reason, str) and reason.strip() else None
    )
    base_sql = """
        UPDATE crawl_frontier
        SET status = 'SKIPPED',
            leased_by = NULL,
            lease_expires_at = NULL,
            last_error = COALESCE(%s, last_error),
            updated_at = NOW()
        WHERE doc_id = ANY(%s)
    """
    return _update_frontier_terminal_or_retry(
        doc_ids,
        sql_without_worker=f"{base_sql} RETURNING doc_id",
        sql_with_worker=f"{base_sql} AND leased_by = %s RETURNING doc_id",
        prefix_params=(clean_reason,),
        worker_id=worker_id,
        dsn=dsn,
        conn=conn,
        conn_factory=conn_factory,
    )


def release_worker_leases(
    worker_id: str,
    *,
    doc_ids: Sequence[str] | None = None,
    dsn: str | None = None,
    conn: Any | None = None,
    conn_factory: Callable[[], Any] | None = None,
) -> int:
    """Release active LEASED rows held by worker_id back to PENDING without counting retries."""
    clean_worker = worker_id.strip()
    if not clean_worker:
        raise ValueError("worker_id must not be blank")

    clean_ids = _dedupe_doc_ids(doc_ids) if doc_ids is not None else None
    if doc_ids is not None and not clean_ids:
        return 0

    with _use_db(dsn=dsn, conn=conn, conn_factory=conn_factory) as db_conn:
        with db_conn.cursor() as cur:
            if clean_ids is None:
                cur.execute(
                    """
                    UPDATE crawl_frontier
                    SET status = 'PENDING',
                        leased_by = NULL,
                        lease_expires_at = NULL,
                        updated_at = NOW()
                    WHERE status = 'LEASED'
                      AND leased_by = %s
                    RETURNING doc_id
                    """,
                    (clean_worker,),
                )
                return len(cur.fetchall())

            released = 0
            for chunk in _chunked(clean_ids, _DB_CHUNK_SIZE):
                cur.execute(
                    """
                    UPDATE crawl_frontier
                    SET status = 'PENDING',
                        leased_by = NULL,
                        lease_expires_at = NULL,
                        updated_at = NOW()
                    WHERE status = 'LEASED'
                      AND leased_by = %s
                      AND doc_id = ANY(%s)
                    RETURNING doc_id
                    """,
                    (clean_worker, list(chunk)),
                )
                released += len(cur.fetchall())
            return released


def get_frontier_stats(
    *,
    dsn: str | None = None,
    conn: Any | None = None,
    conn_factory: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    """Return overall status totals and per-subdomain SubdomainCoverageStats coverage."""
    with _use_db(dsn=dsn, conn=conn, conn_factory=conn_factory) as db_conn:
        with db_conn.cursor() as cur:
            cur.execute(
                """
                SELECT
                    subdomain,
                    SUM(CASE WHEN status = 'PENDING' THEN 1 ELSE 0 END) AS pending_cnt,
                    SUM(CASE WHEN status = 'LEASED' THEN 1 ELSE 0 END) AS leased_cnt,
                    SUM(CASE WHEN status = 'DONE' THEN 1 ELSE 0 END) AS done_cnt,
                    SUM(CASE WHEN status = 'FAILED' THEN 1 ELSE 0 END) AS failed_cnt,
                    SUM(CASE WHEN status = 'SKIPPED' THEN 1 ELSE 0 END) AS skipped_cnt
                FROM crawl_frontier
                GROUP BY subdomain
                ORDER BY subdomain ASC
                """
            )
            frontier_rows = cur.fetchall()

            cur.execute(
                """
                SELECT subdomain, COUNT(*) AS crawled_cnt
                FROM crawled_documents
                WHERE sync_status NOT IN ('DELETED', 'PENDING_DELETE')
                GROUP BY subdomain
                ORDER BY subdomain ASC
                """
            )
            crawled_rows = cur.fetchall()

    crawled_by_sub: dict[str, int] = {
        str(row[0]).strip(): int(row[1] or 0)
        for row in crawled_rows
        if row and row[0]
    }
    frontier_by_sub: dict[str, tuple[int, int, int, int, int]] = {
        str(row[0]).strip(): (
            int(row[1] or 0),
            int(row[2] or 0),
            int(row[3] or 0),
            int(row[4] or 0),
            int(row[5] or 0),
        )
        for row in frontier_rows
        if row and row[0]
    }

    all_subdomains = sorted(set(frontier_by_sub) | set(crawled_by_sub))
    subdomains: dict[str, SubdomainCoverageStats] = {}

    total_pending = 0
    total_leased = 0
    total_done = 0
    total_failed = 0
    total_skipped = 0
    total_crawled_docs = 0

    for sub in all_subdomains:
        pending, leased, done, failed, skipped = frontier_by_sub.get(sub, (0, 0, 0, 0, 0))
        crawled_docs = crawled_by_sub.get(sub, 0)
        total_frontier = pending + leased + done + failed + skipped

        subdomains[sub] = SubdomainCoverageStats(
            subdomain=sub,
            pending=pending,
            leased=leased,
            done=done,
            failed=failed,
            skipped=skipped,
            crawled_docs=crawled_docs,
            total_frontier=total_frontier,
        )

        total_pending += pending
        total_leased += leased
        total_done += done
        total_failed += failed
        total_skipped += skipped
        total_crawled_docs += crawled_docs

    return {
        "pending": total_pending,
        "leased": total_leased,
        "done": total_done,
        "failed": total_failed,
        "skipped": total_skipped,
        "total": total_pending + total_leased + total_done + total_failed + total_skipped,
        "crawled_docs": total_crawled_docs,
        "subdomains": subdomains,
    }


__all__ = [
    "DEFAULT_LEASE_SECONDS",
    "DEFAULT_MAX_PAGES_PER_SUBDOMAIN",
    "DEFAULT_MAX_RETRIES_FAIL",
    "DEFAULT_MAX_RETRIES_RECLAIM",
    "FrontierItem",
    "SubdomainCoverageStats",
    "VALID_FRONTIER_STATUSES",
    "connect_db",
    "get_frontier_stats",
    "is_crawler_trap",
    "lease_frontier_batch",
    "mark_frontier_done",
    "mark_frontier_failed",
    "mark_frontier_skipped",
    "reclaim_expired_leases",
    "release_worker_leases",
    "seed_frontier_from_discovered_subdomains",
    "seed_frontier_from_document_links",
    "seed_frontier_urls",
]
