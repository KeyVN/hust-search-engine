from __future__ import annotations

import asyncio
from email.utils import parsedate_to_datetime
import gzip
import logging
import re
import socket
import ssl
import xml.etree.ElementTree as ET
import zlib
from collections.abc import Callable, Iterable, Sequence
from contextlib import AsyncExitStack
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx

import crawler_nlp.db as _db_module
from crawler_nlp.url_utils import (
    DOCUMENT_EXTENSIONS,
    canonicalize_url,
    detect_doc_type,
    extract_subdomain,
    is_allowed_hust_url,
    is_crawler_trap,
    is_ssl_certificate_error,
)

try:
    from lxml import etree as lxml_etree
except ImportError:  # pragma: no cover - optional fallback when lxml is absent
    lxml_etree = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

COMMON_SITEMAP_PATHS: tuple[str, ...] = (
    "/sitemap.xml",
    "/sitemap_index.xml",
    "/wp-sitemap.xml",
    "/sitemap.xml.gz",
    "/vi/sitemap.xml",
)
DOCUMENT_PRIORITY = 10
HTML_PRIORITY = 5
_GZIP_MAGIC = b"\x1f\x8b"
_MAX_REDIRECTS = 5
_REDIRECT_STATUS_CODES: frozenset[int] = frozenset({301, 302, 303, 307, 308})
_TRANSIENT_RETRY_STATUS_CODES: frozenset[int] = frozenset({429, 503})
_MAX_TRANSIENT_RETRIES = 3
_MAX_RETRY_AFTER_SECONDS = 30.0
_DEFAULT_USER_AGENT = "HUSTSearchBot/1.0 (+https://hust.edu.vn)"
_ROBOTS_SITEMAP_RE = re.compile(r"^\s*sitemap\s*:\s*(.*)$", re.IGNORECASE)
_BARE_AMP_BYTES_RE = re.compile(
    rb"&(?!amp;|lt;|gt;|quot;|apos;|#\d+;|#x[0-9a-fA-F]+;)"
)
_INVALID_XML_CTRL_BYTES_RE = re.compile(rb"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_XML_START_RE = re.compile(rb"<\?xml\b|<urlset\b|<sitemapindex\b", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class HarvestedUrl:
    """Normalized HUST URL discovered from a sitemap with crawl priority."""

    canonical_url: str
    subdomain: str
    doc_type: str
    priority: int
    discovery_source: str = "sitemap"
    lastmod: str | None = None
    sitemap_url: str = ""


@dataclass(frozen=True, slots=True)
class SitemapHarvestSummary:
    """Aggregate statistics and non-fatal errors from harvesting sitemaps."""

    subdomains_scanned: int
    sitemaps_fetched: int
    urls_found: int
    urls_by_subdomain: dict[str, int] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    hosts_with_sitemap: tuple[str, ...] = ()


def _format_netloc(scheme: str, hostname: str, port: int | None) -> str:
    if (scheme == "http" and port == 80) or (scheme == "https" and port == 443) or port is None:
        return hostname
    return f"{hostname}:{port}"


def _normalize_fetch_url(raw_url: str) -> str:
    """Normalize scheme, host, default port, and fragment while preserving query order."""
    parts = urlsplit(raw_url.strip())
    scheme = parts.scheme.lower()
    hostname = (parts.hostname or "").lower().rstrip(".")
    netloc = _format_netloc(scheme, hostname, parts.port) if hostname else parts.netloc.lower()
    path = parts.path or "/"
    return urlunsplit((scheme, netloc, path, parts.query, ""))


def _extract_base_origin(raw_url: str) -> tuple[str, str] | None:
    """Extract (subdomain, origin_url) from a base URL if allowed within HUST."""
    if not is_allowed_hust_url(raw_url):
        return None
    parts = urlsplit(raw_url.strip())
    scheme = parts.scheme.lower()
    hostname = (parts.hostname or "").lower().rstrip(".")
    if not hostname:
        return None
    netloc = _format_netloc(scheme, hostname, parts.port)
    return hostname, f"{scheme}://{netloc}"


def _local_name(tag: Any) -> str:
    if not isinstance(tag, str):
        return ""
    if "}" in tag:
        return tag.rsplit("}", 1)[-1].lower()
    return tag.lower()


def _find_child_text(element: Any, target_name: str) -> str | None:
    for child in element:
        if _local_name(child.tag) == target_name:
            text = "".join(child.itertext()).strip()
            return text or None
    return None


def _is_html_payload(data: bytes) -> bool:
    lower_head = data.lstrip(b"\xef\xbb\xbf \t\r\n")[:64].lower()
    return lower_head.startswith(b"<!doctype html") or lower_head.startswith(b"<html")


def _maybe_decompress_sitemap(
    raw_bytes: bytes,
    sitemap_url: str,
    is_gzip: bool | None,
) -> bytes | None:
    """Decompress gzipped sitemap payloads when flagged, `.gz`-suffixed, or gzip-magic."""
    if not raw_bytes:
        return b""

    if is_gzip is False:
        return raw_bytes

    has_magic = raw_bytes.startswith(_GZIP_MAGIC)
    url_is_gz = bool(sitemap_url) and urlsplit(sitemap_url).path.lower().endswith(".gz")

    if is_gzip is True or has_magic:
        try:
            return gzip.decompress(raw_bytes)
        except (OSError, EOFError, zlib.error):
            return None

    if url_is_gz:
        # HTTP clients may auto-decode Content-Encoding: gzip on `.xml.gz` endpoints.
        if raw_bytes.lstrip(b"\xef\xbb\xbf \t\r\n").startswith(b"<"):
            return raw_bytes
        try:
            return gzip.decompress(raw_bytes)
        except (OSError, EOFError, zlib.error):
            return None

    return raw_bytes


def _parse_xml_root(xml_bytes: bytes) -> tuple[Any | None, str | None]:
    """Parse `<sitemapindex>` or `<urlset>` root safely, tolerating mild XML blemishes."""
    cleaned = xml_bytes.lstrip(b"\xef\xbb\xbf \t\r\n").rstrip()
    if not cleaned or _is_html_payload(cleaned):
        return None, None

    root: Any | None = None
    try:
        root = ET.fromstring(cleaned)
    except ET.ParseError:
        root = None

    if root is None:
        if not cleaned.startswith(b"<"):
            match = _XML_START_RE.search(cleaned)
            if match is not None:
                cleaned = cleaned[match.start() :]
        if _is_html_payload(cleaned):
            return None, None
        sanitized = _INVALID_XML_CTRL_BYTES_RE.sub(b"", cleaned)
        sanitized = _BARE_AMP_BYTES_RE.sub(b"&amp;", sanitized)
        try:
            root = ET.fromstring(sanitized)
        except ET.ParseError:
            if lxml_etree is not None:
                parser = lxml_etree.XMLParser(
                    recover=True,
                    resolve_entities=False,
                    no_network=True,
                )
                try:
                    root = lxml_etree.fromstring(sanitized, parser=parser)
                except Exception:
                    root = None

    if root is None:
        return None, None

    kind = _local_name(root.tag)
    if kind not in {"sitemapindex", "urlset"}:
        return None, None
    return root, kind


def parse_robots_sitemaps(robots_text: str, base_url: str) -> list[str]:
    """Read case-insensitive `Sitemap:` directives, resolve relative URLs, and deduplicate."""
    if not robots_text or not isinstance(robots_text, str):
        return []

    resolved_base = base_url.strip()
    seen: set[str] = set()
    sitemaps: list[str] = []

    for raw_line in robots_text.splitlines():
        line = raw_line.lstrip("\ufeff").split("#", 1)[0].strip()
        if not line:
            continue
        match = _ROBOTS_SITEMAP_RE.match(line)
        if not match:
            continue
        raw_target = match.group(1).strip()
        if not raw_target:
            continue
        resolved = urljoin(resolved_base, raw_target)
        if not is_allowed_hust_url(resolved):
            continue
        normalized = _normalize_fetch_url(resolved)
        if normalized not in seen:
            seen.add(normalized)
            sitemaps.append(normalized)

    return sitemaps


def _upsert_harvested_url(
    bucket: dict[str, HarvestedUrl],
    item: HarvestedUrl,
) -> None:
    """Insert item keyed by canonical_url, backfilling lastmod if previously absent."""
    existing = bucket.get(item.canonical_url)
    if existing is None:
        bucket[item.canonical_url] = item
    elif existing.lastmod is None and item.lastmod is not None:
        bucket[item.canonical_url] = replace(existing, lastmod=item.lastmod)


def _parse_sitemap_xml_with_status(
    raw_bytes: bytes,
    sitemap_url: str,
    *,
    is_gzip: bool | None = None,
) -> tuple[list[str], list[HarvestedUrl], str | None]:
    payload = _maybe_decompress_sitemap(raw_bytes, sitemap_url, is_gzip)
    if payload is None or not payload:
        return [], [], None

    root, kind = _parse_xml_root(payload)
    if root is None or kind is None:
        return [], [], None

    if kind == "sitemapindex":
        seen_children: set[str] = set()
        child_sitemaps: list[str] = []
        for node in root.iter():
            if _local_name(node.tag) != "sitemap":
                continue
            raw_loc = _find_child_text(node, "loc")
            if not raw_loc or not is_allowed_hust_url(raw_loc):
                continue
            normalized = _normalize_fetch_url(raw_loc)
            if normalized not in seen_children:
                seen_children.add(normalized)
                child_sitemaps.append(normalized)
        return child_sitemaps, [], kind

    harvested_by_url: dict[str, HarvestedUrl] = {}
    for node in root.iter():
        if _local_name(node.tag) != "url":
            continue
        raw_loc = _find_child_text(node, "loc")
        if not raw_loc or not is_allowed_hust_url(raw_loc):
            continue
        try:
            canon = canonicalize_url(raw_loc)
        except ValueError:
            continue
        if not is_allowed_hust_url(canon) or is_crawler_trap(canon):
            continue
        doc_type = detect_doc_type(canon)
        if doc_type is None:
            continue
        lastmod = _find_child_text(node, "lastmod")
        priority = DOCUMENT_PRIORITY if doc_type in DOCUMENT_EXTENSIONS else HTML_PRIORITY
        subdomain = extract_subdomain(canon)
        _upsert_harvested_url(
            harvested_by_url,
            HarvestedUrl(
                canonical_url=canon,
                subdomain=subdomain,
                doc_type=doc_type,
                priority=priority,
                discovery_source="sitemap",
                lastmod=lastmod,
                sitemap_url=sitemap_url,
            ),
        )

    return [], list(harvested_by_url.values()), kind


def parse_sitemap_xml(
    raw_bytes: bytes,
    sitemap_url: str,
    *,
    is_gzip: bool | None = None,
) -> tuple[list[str], list[HarvestedUrl]]:
    """Parse XML/gzipped `<sitemapindex>` or `<urlset>` into child sitemaps and filtered URLs."""
    child_sitemaps, harvested, _ = _parse_sitemap_xml_with_status(
        raw_bytes,
        sitemap_url,
        is_gzip=is_gzip,
    )
    return child_sitemaps, harvested


def _decode_robots_text(response: httpx.Response) -> str:
    try:
        return response.text
    except (LookupError, UnicodeDecodeError):
        return response.content.decode("utf-8", errors="replace")


def _parse_retry_after(
    header_value: str | None,
    *,
    fallback_seconds: float,
    max_seconds: float = _MAX_RETRY_AFTER_SECONDS,
) -> float:
    """Parse HTTP Retry-After header (seconds or HTTP-date), clamped to [0, max_seconds]."""
    if header_value is None:
        return min(max(0.0, fallback_seconds), max_seconds)
    cleaned = header_value.strip()
    if not cleaned:
        return min(max(0.0, fallback_seconds), max_seconds)
    try:
        seconds = float(cleaned)
    except ValueError:
        try:
            retry_dt = parsedate_to_datetime(cleaned)
        except (TypeError, ValueError, IndexError):
            return min(max(0.0, fallback_seconds), max_seconds)
        if retry_dt.tzinfo is None:
            retry_dt = retry_dt.replace(tzinfo=timezone.utc)
        seconds = (retry_dt - datetime.now(timezone.utc)).total_seconds()
    return min(max(0.0, seconds), max_seconds)


def mark_subdomains_has_sitemap(
    subdomains: Iterable[str],
    *,
    dsn: str | None = None,
    conn: Any | None = None,
) -> int:
    """Mark discovered_subdomains.has_sitemap = TRUE for hosts with at least one valid sitemap."""
    seen: set[str] = set()
    normalized: list[str] = []
    for raw in subdomains:
        if not isinstance(raw, str):
            continue
        host = raw.strip().lower().rstrip(".")
        if host and host not in seen:
            seen.add(host)
            normalized.append(host)

    if not normalized:
        return 0

    sql = """
        UPDATE discovered_subdomains
        SET has_sitemap = TRUE, updated_at = NOW()
        WHERE subdomain = ANY(%s)
    """
    with _db_module.use_db(
        dsn=dsn,
        conn=conn,
        ensure_schema=False,
        commit=True,
    ) as active_conn:
        with active_conn.cursor() as cur:
            cur.execute(sql, (normalized,))
            rowcount = getattr(cur, "rowcount", None)
    if isinstance(rowcount, int) and rowcount >= 0:
        return rowcount
    return len(normalized)


async def harvest_sitemaps_async(
    base_urls: Sequence[str],
    *,
    concurrency: int = 16,
    per_host_concurrency: int = 1,
    per_host_delay_seconds: float = 1.5,
    per_ip_delay_seconds: float | None = None,
    max_retries: int = _MAX_TRANSIENT_RETRIES,
    max_consecutive_429: int = 2,
    max_sitemaps_per_host: int = 50,
    max_depth: int = 3,
    timeout_seconds: float = 12.0,
    allow_insecure_ssl: bool = True,
    client: httpx.AsyncClient | None = None,
    insecure_client: httpx.AsyncClient | None = None,
    resolve_ip_fn: Callable[[str], str] | None = None,
) -> tuple[list[HarvestedUrl], SitemapHarvestSummary]:
    """Concurrently harvest and recursively expand sitemaps across HUST subdomains."""
    effective_delay = (
        per_host_delay_seconds if per_ip_delay_seconds is None else per_ip_delay_seconds
    )
    if concurrency < 1:
        raise ValueError("concurrency must be >= 1")
    if per_host_concurrency < 1:
        raise ValueError("per_host_concurrency must be >= 1")
    if effective_delay < 0:
        raise ValueError("per_host_delay_seconds must be >= 0")
    if max_retries < 0:
        raise ValueError("max_retries must be >= 0")
    if max_consecutive_429 < 1:
        raise ValueError("max_consecutive_429 must be >= 1")
    if max_sitemaps_per_host < 1:
        raise ValueError("max_sitemaps_per_host must be >= 1")
    if max_depth < 0:
        raise ValueError("max_depth must be >= 0")
    if timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be > 0")

    origins_by_host: dict[str, str] = {}
    for raw_url in base_urls:
        parsed = _extract_base_origin(raw_url)
        if parsed is None:
            continue
        host, origin = parsed
        if host not in origins_by_host:
            origins_by_host[host] = origin

    if not origins_by_host:
        return [], SitemapHarvestSummary(
            subdomains_scanned=0,
            sitemaps_fetched=0,
            urls_found=0,
            urls_by_subdomain={},
            errors=[],
            hosts_with_sitemap=(),
        )

    semaphore = asyncio.Semaphore(concurrency)
    ip_semaphores: dict[str, asyncio.Semaphore] = {}
    ip_delay_locks: dict[str, asyncio.Lock] = {}
    ip_last_request_at: dict[str, float] = {}
    resolved_ip_cache: dict[str, str] = {}
    host_resolve_locks: dict[str, asyncio.Lock] = {}
    host_consecutive_429: dict[str, int] = {}
    circuit_open_hosts: set[str] = set()
    insecure_client_lock = asyncio.Lock()
    insecure_hosts: set[str] = set()
    visited_sitemaps: set[str] = set()
    host_sitemap_counts: dict[str, int] = {}
    valid_sitemap_hosts: set[str] = set()
    harvested_by_url: dict[str, HarvestedUrl] = {}
    errors: list[str] = []
    sitemaps_fetched = 0
    loop = asyncio.get_running_loop()

    def _merge_items(items: Sequence[HarvestedUrl]) -> None:
        for item in items:
            _upsert_harvested_url(harvested_by_url, item)

    def _try_reserve_sitemap(sitemap_url: str) -> str | None:
        if not is_allowed_hust_url(sitemap_url):
            return None
        norm_url = _normalize_fetch_url(sitemap_url)
        if norm_url in visited_sitemaps:
            return None
        host = extract_subdomain(norm_url)
        if host_sitemap_counts.get(host, 0) >= max_sitemaps_per_host:
            return None
        visited_sitemaps.add(norm_url)
        host_sitemap_counts[host] = host_sitemap_counts.get(host, 0) + 1
        return norm_url

    headers = {"User-Agent": _DEFAULT_USER_AGENT}
    async with AsyncExitStack() as stack:
        if client is not None:
            secure_client = client
        else:
            secure_client = await stack.enter_async_context(
                httpx.AsyncClient(
                    timeout=timeout_seconds,
                    follow_redirects=False,
                    headers=headers,
                )
            )

        fallback_insecure_client: httpx.AsyncClient | None = insecure_client

        async def _get_insecure_client() -> httpx.AsyncClient:
            nonlocal fallback_insecure_client
            if fallback_insecure_client is not None:
                return fallback_insecure_client
            async with insecure_client_lock:
                if fallback_insecure_client is None:
                    fallback_insecure_client = await stack.enter_async_context(
                        httpx.AsyncClient(
                            timeout=timeout_seconds,
                            verify=False,
                            follow_redirects=False,
                            headers=headers,
                        )
                    )
            return fallback_insecure_client

        async def _resolve_rate_key(host: str) -> str:
            cached = resolved_ip_cache.get(host)
            if cached is not None:
                return cached
            lock = host_resolve_locks.setdefault(host, asyncio.Lock())
            async with lock:
                cached = resolved_ip_cache.get(host)
                if cached is not None:
                    return cached
                if resolve_ip_fn is not None:
                    try:
                        ip = (resolve_ip_fn(host) or "").strip()
                    except OSError:
                        ip = ""
                else:
                    try:
                        infos = await loop.getaddrinfo(host, None, type=socket.SOCK_STREAM)
                        ip = str(infos[0][4][0]).strip() if infos else ""
                    except OSError:
                        ip = ""
                key = ip or host
                resolved_ip_cache[host] = key
                return key

        async def _wait_for_rate_slot(rate_key: str) -> None:
            if effective_delay <= 0:
                return
            lock = ip_delay_locks.setdefault(rate_key, asyncio.Lock())
            async with lock:
                now = loop.time()
                last_at = ip_last_request_at.get(rate_key)
                if last_at is not None:
                    wait_seconds = effective_delay - (now - last_at)
                    if wait_seconds > 0:
                        await asyncio.sleep(wait_seconds)
                ip_last_request_at[rate_key] = loop.time()

        async def _fetch_once(current_url: str, host: str) -> tuple[httpx.Response | None, str | None]:
            scheme = urlsplit(current_url).scheme.lower()
            rate_key = await _resolve_rate_key(host)
            rate_sem = ip_semaphores.setdefault(rate_key, asyncio.Semaphore(per_host_concurrency))
            async with rate_sem:
                async with semaphore:
                    await _wait_for_rate_slot(rate_key)
                    use_insecure = allow_insecure_ssl and scheme == "https" and host in insecure_hosts
                    active_client = await _get_insecure_client() if use_insecure else secure_client
                    try:
                        resp = await active_client.get(current_url)
                        return resp, None
                    except (httpx.HTTPError, ssl.SSLError) as exc:
                        can_retry_insecure = (
                            allow_insecure_ssl
                            and scheme == "https"
                            and active_client is secure_client
                            and is_allowed_hust_url(current_url)
                            and is_ssl_certificate_error(exc)
                        )
                        if not can_retry_insecure:
                            return None, f"Failed fetching {current_url}: {exc}"
                        insecure_hosts.add(host)
                        retry_client = await _get_insecure_client()
                        try:
                            resp = await retry_client.get(current_url)
                            return resp, None
                        except (httpx.HTTPError, ssl.SSLError) as retry_exc:
                            return (
                                None,
                                f"Failed fetching {current_url} (insecure SSL retry): {retry_exc}",
                            )

        async def _fetch_url(target_url: str) -> tuple[httpx.Response | None, str | None]:
            current_url = target_url
            for _ in range(_MAX_REDIRECTS + 1):
                host = extract_subdomain(current_url)
                if host in circuit_open_hosts:
                    return None, f"Circuit breaker open for {host} (repeated HTTP 429); skipped {current_url}"
                resp: httpx.Response | None = None
                err: str | None = None
                for attempt in range(max_retries + 1):
                    resp, err = await _fetch_once(current_url, host)
                    if err is not None:
                        return None, err
                    assert resp is not None
                    if resp.status_code in _TRANSIENT_RETRY_STATUS_CODES and attempt < max_retries:
                        backoff = float(2**attempt)
                        delay = _parse_retry_after(
                            resp.headers.get("Retry-After"),
                            fallback_seconds=backoff,
                        )
                        logger.debug(
                            "Retrying %s after HTTP %d in %.2fs (attempt %d/%d)",
                            current_url,
                            resp.status_code,
                            delay,
                            attempt + 1,
                            max_retries,
                        )
                        if delay > 0:
                            await asyncio.sleep(delay)
                        continue
                    break

                assert resp is not None
                if resp.status_code == 429:
                    streak = host_consecutive_429.get(host, 0) + 1
                    host_consecutive_429[host] = streak
                    if streak >= max_consecutive_429 and host not in circuit_open_hosts:
                        circuit_open_hosts.add(host)
                        logger.warning(
                            "Opening sitemap circuit breaker for %s after %d consecutive HTTP 429 responses",
                            host,
                            streak,
                        )
                elif resp.status_code < 500:
                    host_consecutive_429[host] = 0
                if resp.status_code in _REDIRECT_STATUS_CODES and "location" in resp.headers:
                    next_url = urljoin(current_url, resp.headers["location"])
                    if not is_allowed_hust_url(next_url):
                        return (
                            None,
                            f"Blocked redirect outside HUST scope: {current_url} -> {next_url}",
                        )
                    current_url = _normalize_fetch_url(next_url)
                    continue

                final_url = str(resp.url) if resp.request is not None else current_url
                if final_url and not is_allowed_hust_url(final_url):
                    return None, f"Blocked response outside HUST scope: {final_url}"
                return resp, None

            return None, f"Too many redirects fetching {target_url}"

        async def _process_explicit_sitemap(sitemap_url: str, depth: int) -> None:
            nonlocal sitemaps_fetched
            host = extract_subdomain(sitemap_url)
            if host in circuit_open_hosts:
                return
            reserved = _try_reserve_sitemap(sitemap_url)
            if reserved is None:
                return

            resp, err = await _fetch_url(reserved)
            if err is not None:
                if extract_subdomain(reserved) not in circuit_open_hosts:
                    errors.append(err)
                return
            assert resp is not None

            if resp.status_code >= 400:
                errors.append(f"HTTP {resp.status_code} fetching sitemap {reserved}")
                return

            final_url = str(resp.url) if resp.request is not None else reserved
            if final_url != reserved:
                visited_sitemaps.add(_normalize_fetch_url(final_url))

            sitemaps_fetched += 1
            child_sitemaps, items, root_kind = _parse_sitemap_xml_with_status(
                resp.content,
                final_url,
            )
            if root_kind is None:
                errors.append(f"Invalid or unsupported sitemap XML at {final_url}")
                return

            valid_sitemap_hosts.add(extract_subdomain(reserved))
            valid_sitemap_hosts.add(extract_subdomain(final_url))
            _merge_items(items)
            if child_sitemaps and depth < max_depth:
                await asyncio.gather(
                    *(_process_explicit_sitemap(child_url, depth + 1) for child_url in child_sitemaps)
                )

        async def _probe_fallback_sitemaps(host: str, origin: str) -> None:
            nonlocal sitemaps_fetched
            broken_error: str | None = None
            found_valid = False

            for path in COMMON_SITEMAP_PATHS:
                if host in circuit_open_hosts:
                    break
                if host_sitemap_counts.get(host, 0) >= max_sitemaps_per_host:
                    break
                cand_url = _normalize_fetch_url(urljoin(origin, path))
                if cand_url in visited_sitemaps:
                    continue
                visited_sitemaps.add(cand_url)

                resp, err = await _fetch_url(cand_url)
                if err is not None:
                    errors.append(err)
                    break
                assert resp is not None

                if resp.status_code != 200:
                    continue

                final_url = str(resp.url) if resp.request is not None else cand_url
                if final_url != cand_url:
                    visited_sitemaps.add(_normalize_fetch_url(final_url))

                child_sitemaps, items, root_kind = _parse_sitemap_xml_with_status(
                    resp.content,
                    final_url,
                )
                if root_kind is None:
                    if resp.content and not _is_html_payload(resp.content):
                        broken_error = f"Invalid or unsupported sitemap XML at {final_url}"
                    continue

                found_valid = True
                host_sitemap_counts[host] = host_sitemap_counts.get(host, 0) + 1
                valid_sitemap_hosts.add(host)
                sitemaps_fetched += 1
                _merge_items(items)
                if child_sitemaps and max_depth > 0:
                    await asyncio.gather(
                        *(_process_explicit_sitemap(child_url, 1) for child_url in child_sitemaps)
                    )
                break

            if not found_valid and broken_error is not None:
                errors.append(broken_error)

        async def _scan_host(host: str, origin: str) -> None:
            robots_url = _normalize_fetch_url(urljoin(origin, "/robots.txt"))
            resp, err = await _fetch_url(robots_url)
            if err is not None:
                errors.append(err)
                return
            assert resp is not None

            declared_sitemaps: list[str] = []
            if resp.status_code == 200:
                final_robots_url = str(resp.url) if resp.request is not None else robots_url
                declared_sitemaps = parse_robots_sitemaps(
                    _decode_robots_text(resp),
                    final_robots_url,
                )

            if declared_sitemaps:
                await asyncio.gather(
                    *(_process_explicit_sitemap(sm_url, 0) for sm_url in declared_sitemaps)
                )
            else:
                await _probe_fallback_sitemaps(host, origin)

        await asyncio.gather(*(_scan_host(host, origin) for host, origin in origins_by_host.items()))

    results = list(harvested_by_url.values())
    urls_by_subdomain: dict[str, int] = {}
    for item in results:
        urls_by_subdomain[item.subdomain] = urls_by_subdomain.get(item.subdomain, 0) + 1

    summary = SitemapHarvestSummary(
        subdomains_scanned=len(origins_by_host),
        sitemaps_fetched=sitemaps_fetched,
        urls_found=len(results),
        urls_by_subdomain=urls_by_subdomain,
        errors=errors,
        hosts_with_sitemap=tuple(sorted(valid_sitemap_hosts)),
    )
    return results, summary


def harvest_sitemaps(
    base_urls: Sequence[str],
    **kwargs: Any,
) -> tuple[list[HarvestedUrl], SitemapHarvestSummary]:
    """Synchronous wrapper executing `harvest_sitemaps_async` via `asyncio.run`."""
    return asyncio.run(harvest_sitemaps_async(base_urls, **kwargs))
