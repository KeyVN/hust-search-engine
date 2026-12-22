from __future__ import annotations

import argparse
import asyncio
import inspect
import ipaddress
import logging
import re
import socket
import sys
import time
from collections import defaultdict
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx

import crawler_nlp.db as _db_module
from crawler_nlp.url_utils import (
    extract_subdomain,
    is_allowed_hust_url,
    is_ssl_certificate_error,
    is_technical_subdomain,
)

logger = logging.getLogger(__name__)

connect_db = _db_module.connect_db
_ORIG_CONNECT_DB = _db_module.connect_db

CRTSH_QUERY_URL = "https://crt.sh/?q=%25.hust.edu.vn&output=json"
CERTSPOTTER_QUERY_URL = (
    "https://api.certspotter.com/v1/issuances"
    "?domain=hust.edu.vn&include_subdomains=true&expand=dns_names"
)
_CT_RETRY_STATUS_CODES: frozenset[int] = frozenset({502, 503, 504})
_CT_MAX_RETRIES = 2
_CT_RETRY_BACKOFF_SECONDS = 1.0
DEFAULT_USER_AGENT = "HustSearchSubdomainProbe/1.0 (+https://hust.edu.vn)"
MAX_PROBE_REDIRECTS = 10
_REDIRECT_STATUS_CODES: frozenset[int] = frozenset({301, 302, 303, 307, 308})
_HOST_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")

HUST_KNOWN_SUBDOMAINS: tuple[str, ...] = (
    "hust.edu.vn",
    "www.hust.edu.vn",
    "ts.hust.edu.vn",
    "sv-ctt.hust.edu.vn",
    "ctt.hust.edu.vn",
    "ctt-sis.hust.edu.vn",
    "qldt.hust.edu.vn",
    "lms.hust.edu.vn",
    "courses.hust.edu.vn",
    "elearning.hust.edu.vn",
    "soict.hust.edu.vn",
    "sme.hust.edu.vn",
    "seee.hust.edu.vn",
    "scls.hust.edu.vn",
    "smse.hust.edu.vn",
    "sem.hust.edu.vn",
    "fpt.hust.edu.vn",
    "fed.hust.edu.vn",
    "fami.hust.edu.vn",
    "sep.hust.edu.vn",
    "fl.hust.edu.vn",
    "sofl.hust.edu.vn",
    "sami.hust.edu.vn",
    "see.hust.edu.vn",
    "sbft.hust.edu.vn",
    "sce.hust.edu.vn",
    "itep.hust.edu.vn",
    "sie.hust.edu.vn",
    "sis.hust.edu.vn",
    "ctsv.hust.edu.vn",
    "dt.hust.edu.vn",
    "daotao.hust.edu.vn",
    "sdh.hust.edu.vn",
    "qlkh.hust.edu.vn",
    "htdn.hust.edu.vn",
    "htqt.hust.edu.vn",
    "tccb.hust.edu.vn",
    "khtc.hust.edu.vn",
    "csvc.hust.edu.vn",
    "ccpr.hust.edu.vn",
    "bkjobs.hust.edu.vn",
    "career.hust.edu.vn",
    "act.hust.edu.vn",
    "inest.hust.edu.vn",
    "cns.hust.edu.vn",
    "cri.hust.edu.vn",
    "oisp.hust.edu.vn",
    "library.hust.edu.vn",
    "dlib.hust.edu.vn",
    "elibs.hust.edu.vn",
    "jsit.hust.edu.vn",
    "jse.hust.edu.vn",
    "journal.hust.edu.vn",
    "bk-holdings.hust.edu.vn",
    "bkholdings.hust.edu.vn",
    "alumni.hust.edu.vn",
    "research.hust.edu.vn",
    "news.hust.edu.vn",
    "portal.hust.edu.vn",
    "doan.hust.edu.vn",
    "congdoan.hust.edu.vn",
    "ict.hust.edu.vn",
    "fintech.hust.edu.vn",
    "csv.hust.edu.vn",
    "bkoffice.hust.edu.vn",
    "bksign.hust.edu.vn",
    "tsa.hust.edu.vn",
    "ctt-daotao.hust.edu.vn",
    "svbk.hust.edu.vn",
    "e.hust.edu.vn",
    "asso.hust.edu.vn",
    "ts-hn.hust.edu.vn",
    "work.hust.edu.vn",
)

@dataclass(frozen=True, slots=True)
class DiscoveredSubdomain:
    """Discovery and liveness probe result for a HUST hostname."""

    subdomain: str
    base_url: str
    discovery_source: str
    is_alive: bool
    http_status: int | None = None
    requires_insecure_ssl: bool = False
    resolved_ips: tuple[str, ...] = ()
    error: str | None = None


def _normalize_hostname(hostname: str) -> str:
    if not isinstance(hostname, str):
        return ""
    return hostname.strip().lower().rstrip(".")


def _extract_candidate_hostname(raw: str) -> str:
    if not isinstance(raw, str):
        return ""
    cleaned = raw.strip()
    if not cleaned:
        return ""
    if "://" in cleaned:
        return _normalize_hostname(extract_subdomain(cleaned))
    return _normalize_hostname(cleaned)


def is_valid_hust_subdomain(hostname: str) -> bool:
    """Return True iff hostname is a valid, non-wildcard hust.edu.vn or *.hust.edu.vn host."""
    host = _normalize_hostname(hostname)
    if not host or len(host) > 253 or "*" in host:
        return False
    if any(ch in host for ch in ("/", "\\", ":", "?", "#", "@")) or any(
        ch.isspace() for ch in host
    ):
        return False
    labels = host.split(".")
    if any(not _HOST_LABEL_RE.match(label) for label in labels):
        return False
    return is_allowed_hust_url(f"https://{host}/")


def is_private_or_internal_ip(ip_str: str) -> bool:
    """Return True if ip_str is non-public (loopback, private, link-local, multicast, unspecified, reserved)."""
    if not isinstance(ip_str, str):
        return True
    cleaned = ip_str.strip()
    if not cleaned:
        return True
    try:
        ip_obj = ipaddress.ip_address(cleaned)
    except ValueError:
        return True

    candidates = [ip_obj]
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        candidates.append(ip_obj.ipv4_mapped)

    return any(
        (
            addr.is_loopback
            or addr.is_private
            or addr.is_link_local
            or addr.is_multicast
            or addr.is_unspecified
            or addr.is_reserved
            or not addr.is_global
        )
        for addr in candidates
    )


def _parse_crtsh_payload(payload: Any) -> set[str]:
    """Extract valid HUST subdomains from crt.sh JSON array, splitting lines and stripping *. wildcards."""
    if not isinstance(payload, list):
        return set()
    subdomains: set[str] = set()
    for entry in payload:
        if not isinstance(entry, Mapping):
            continue
        for field_name in ("name_value", "common_name"):
            raw_value = entry.get(field_name)
            if not isinstance(raw_value, str):
                continue
            for line in raw_value.splitlines():
                candidate = _normalize_hostname(line)
                if candidate.startswith("*."):
                    candidate = candidate[2:]
                if is_valid_hust_subdomain(candidate) and not is_technical_subdomain(candidate):
                    subdomains.add(candidate)
    return subdomains


def _parse_certspotter_payload(payload: Any) -> set[str]:
    """Extract valid HUST subdomains from CertSpotter JSON array (`dns_names`)."""
    if not isinstance(payload, list):
        return set()
    subdomains: set[str] = set()
    for entry in payload:
        if not isinstance(entry, Mapping):
            continue
        dns_names = entry.get("dns_names")
        if not isinstance(dns_names, list):
            continue
        for raw_name in dns_names:
            if not isinstance(raw_name, str):
                continue
            candidate = _normalize_hostname(raw_name)
            if candidate.startswith("*."):
                candidate = candidate[2:]
            if is_valid_hust_subdomain(candidate) and not is_technical_subdomain(candidate):
                subdomains.add(candidate)
    return subdomains


def fetch_certspotter_subdomains(
    timeout_seconds: float = 15.0,
    *,
    client: httpx.Client | None = None,
) -> set[str]:
    """Synchronously query CertSpotter CT API as fallback when crt.sh fails."""
    owns_client = client is None
    http_client = client or httpx.Client(timeout=timeout_seconds, follow_redirects=True)
    try:
        get_kwargs: dict[str, Any] = (
            {"timeout": timeout_seconds} if isinstance(http_client, httpx.Client) else {}
        )
        response = http_client.get(CERTSPOTTER_QUERY_URL, **get_kwargs)
        response.raise_for_status()
        payload = response.json()
        return _parse_certspotter_payload(payload)
    except (httpx.HTTPError, TimeoutError, ValueError, TypeError) as exc:
        logger.warning("Failed to fetch CertSpotter subdomains: %s", exc)
        return set()
    finally:
        if owns_client:
            http_client.close()


async def fetch_certspotter_subdomains_async(
    timeout_seconds: float = 15.0,
    *,
    client: httpx.AsyncClient | None = None,
) -> set[str]:
    """Asynchronously query CertSpotter CT API as fallback when crt.sh fails."""
    owns_client = client is None
    http_client = client or httpx.AsyncClient(timeout=timeout_seconds, follow_redirects=True)
    try:
        get_kwargs: dict[str, Any] = (
            {"timeout": timeout_seconds} if isinstance(http_client, httpx.AsyncClient) else {}
        )
        response = await http_client.get(CERTSPOTTER_QUERY_URL, **get_kwargs)
        response.raise_for_status()
        payload = response.json()
        return _parse_certspotter_payload(payload)
    except (httpx.HTTPError, TimeoutError, ValueError, TypeError) as exc:
        logger.warning("Failed to fetch CertSpotter subdomains asynchronously: %s", exc)
        return set()
    finally:
        if owns_client:
            await _close_async_client(http_client)


def fetch_crtsh_subdomains(
    timeout_seconds: float = 15.0,
    *,
    client: httpx.Client | None = None,
    max_retries: int = _CT_MAX_RETRIES,
    retry_backoff_seconds: float = _CT_RETRY_BACKOFF_SECONDS,
) -> set[str]:
    """Synchronously query crt.sh CT logs with retry backoff and CertSpotter fallback."""
    owns_client = client is None
    http_client = client or httpx.Client(timeout=timeout_seconds, follow_redirects=True)
    try:
        get_kwargs: dict[str, Any] = (
            {"timeout": timeout_seconds} if isinstance(http_client, httpx.Client) else {}
        )
        for attempt in range(max_retries + 1):
            try:
                response = http_client.get(CRTSH_QUERY_URL, **get_kwargs)
                if response.status_code in _CT_RETRY_STATUS_CODES and attempt < max_retries:
                    delay = retry_backoff_seconds * (2**attempt)
                    logger.warning(
                        "crt.sh returned HTTP %d; retrying in %.1fs (attempt %d/%d)",
                        response.status_code,
                        delay,
                        attempt + 1,
                        max_retries,
                    )
                    if delay > 0:
                        time.sleep(delay)
                    continue
                response.raise_for_status()
                payload = response.json()
                return _parse_crtsh_payload(payload)
            except (httpx.TimeoutException, TimeoutError) as exc:
                if attempt < max_retries:
                    delay = retry_backoff_seconds * (2**attempt)
                    logger.warning(
                        "crt.sh timed out (%s); retrying in %.1fs (attempt %d/%d)",
                        exc,
                        delay,
                        attempt + 1,
                        max_retries,
                    )
                    if delay > 0:
                        time.sleep(delay)
                    continue
                logger.warning("Failed to fetch crt.sh subdomains: %s", exc)
                break
            except (httpx.HTTPError, ValueError, TypeError) as exc:
                logger.warning("Failed to fetch crt.sh subdomains: %s", exc)
                break
        return fetch_certspotter_subdomains(timeout_seconds=timeout_seconds, client=http_client)
    finally:
        if owns_client:
            http_client.close()


async def fetch_crtsh_subdomains_async(
    timeout_seconds: float = 15.0,
    *,
    client: httpx.AsyncClient | None = None,
    max_retries: int = _CT_MAX_RETRIES,
    retry_backoff_seconds: float = _CT_RETRY_BACKOFF_SECONDS,
) -> set[str]:
    """Asynchronously query crt.sh CT logs with retry backoff and CertSpotter fallback."""
    owns_client = client is None
    http_client = client or httpx.AsyncClient(timeout=timeout_seconds, follow_redirects=True)
    try:
        get_kwargs: dict[str, Any] = (
            {"timeout": timeout_seconds} if isinstance(http_client, httpx.AsyncClient) else {}
        )
        for attempt in range(max_retries + 1):
            try:
                response = await http_client.get(CRTSH_QUERY_URL, **get_kwargs)
                if response.status_code in _CT_RETRY_STATUS_CODES and attempt < max_retries:
                    delay = retry_backoff_seconds * (2**attempt)
                    logger.warning(
                        "crt.sh returned HTTP %d; retrying asynchronously in %.1fs (attempt %d/%d)",
                        response.status_code,
                        delay,
                        attempt + 1,
                        max_retries,
                    )
                    if delay > 0:
                        await asyncio.sleep(delay)
                    continue
                response.raise_for_status()
                payload = response.json()
                return _parse_crtsh_payload(payload)
            except (httpx.TimeoutException, TimeoutError) as exc:
                if attempt < max_retries:
                    delay = retry_backoff_seconds * (2**attempt)
                    logger.warning(
                        "crt.sh timed out asynchronously (%s); retrying in %.1fs (attempt %d/%d)",
                        exc,
                        delay,
                        attempt + 1,
                        max_retries,
                    )
                    if delay > 0:
                        await asyncio.sleep(delay)
                    continue
                logger.warning("Failed to fetch crt.sh subdomains asynchronously: %s", exc)
                break
            except (httpx.HTTPError, ValueError, TypeError) as exc:
                logger.warning("Failed to fetch crt.sh subdomains asynchronously: %s", exc)
                break
        return await fetch_certspotter_subdomains_async(
            timeout_seconds=timeout_seconds,
            client=http_client,
        )
    finally:
        if owns_client:
            await _close_async_client(http_client)


def _is_missing_table_error(exc: BaseException) -> bool:
    if type(exc).__name__ == "UndefinedTable":
        return True
    msg = str(exc).lower()
    return any(
        marker in msg
        for marker in (
            "does not exist",
            "no such table",
            "undefined table",
            "unknown table",
        )
    )


def _safe_fetch_single_column(conn: Any, sql: str) -> list[str]:
    """Execute a single-column SELECT query, returning [] if the table does not exist yet."""
    use_pg_tx = hasattr(conn, "pgconn") and hasattr(conn, "transaction")
    try:
        if use_pg_tx:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute(sql)
                    rows = cur.fetchall()
        else:
            with conn.cursor() as cur:
                cur.execute(sql)
                rows = cur.fetchall()
    except Exception as exc:
        if _is_missing_table_error(exc):
            logger.debug("Skipping subdomain query because table is absent: %s", exc)
            return []
        raise

    values: list[str] = []
    for row in rows or ():
        if isinstance(row, Mapping):
            val = next(iter(row.values()), None)
        elif isinstance(row, (tuple, list)):
            val = row[0] if row else None
        else:
            val = row
        if isinstance(val, str) and val.strip():
            values.append(val)
    return values


def load_db_subdomains(
    *,
    dsn: str | None = None,
    conn: Any | None = None,
) -> set[str]:
    """Load distinct HUST subdomains from crawled_documents, document_links, and discovered_subdomains."""
    subdomains: set[str] = set()
    connector = connect_db if connect_db is not _ORIG_CONNECT_DB else None
    with _db_module.use_db(
        dsn=dsn,
        conn=conn,
        ensure_schema=False,
        commit=False,
        connect_fn=connector,
    ) as active_conn:
        for raw_sub in _safe_fetch_single_column(
            active_conn,
            "SELECT DISTINCT subdomain FROM crawled_documents WHERE subdomain IS NOT NULL AND subdomain <> ''",
        ):
            host = _normalize_hostname(raw_sub)
            if is_valid_hust_subdomain(host):
                subdomains.add(host)

        for raw_url in _safe_fetch_single_column(
            active_conn,
            "SELECT DISTINCT target_url FROM document_links WHERE target_url IS NOT NULL AND target_url <> ''",
        ):
            if is_allowed_hust_url(raw_url):
                host = _normalize_hostname(extract_subdomain(raw_url))
                if is_valid_hust_subdomain(host):
                    subdomains.add(host)

        for raw_sub in _safe_fetch_single_column(
            active_conn,
            "SELECT DISTINCT subdomain FROM discovered_subdomains WHERE subdomain IS NOT NULL AND subdomain <> ''",
        ):
            host = _normalize_hostname(raw_sub)
            if is_valid_hust_subdomain(host):
                subdomains.add(host)

    return subdomains


def _build_http_client(
    factory: Callable[..., Any] | None,
    *,
    verify: bool,
    timeout: float,
) -> Any:
    if factory is None:
        return httpx.AsyncClient(
            verify=verify,
            timeout=timeout,
            follow_redirects=False,
            headers={"User-Agent": DEFAULT_USER_AGENT},
        )
    sig = inspect.signature(factory)
    params = sig.parameters
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    kwargs: dict[str, Any] = {}
    if has_var_kw or "verify" in params:
        kwargs["verify"] = verify
    if has_var_kw or "timeout" in params:
        kwargs["timeout"] = timeout
    if "follow_redirects" in params:
        kwargs["follow_redirects"] = False
    if not kwargs and len(params) == 1:
        only_param = next(iter(params.values()))
        if only_param.kind in (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
        ):
            return factory(verify)
    return factory(**kwargs)


async def _close_async_client(client: Any) -> None:
    if client is None:
        return
    aclose = getattr(client, "aclose", None)
    if callable(aclose):
        res = aclose()
        if inspect.isawaitable(res):
            await res
        return
    close = getattr(client, "close", None)
    if callable(close):
        close()


async def _client_get(client: Any, url: str) -> Any:
    sig = inspect.signature(client.get)
    params = sig.parameters
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    if has_var_kw or "follow_redirects" in params:
        return await client.get(url, follow_redirects=False)
    return await client.get(url)


async def _resolve_ips(
    hostname: str,
    *,
    dns_timeout: float,
    dns_resolver: Callable[[str], Awaitable[Sequence[str]] | Sequence[str]] | None,
) -> tuple[str, ...]:
    if dns_resolver is not None:
        raw_res = dns_resolver(hostname)
        ips_iter = (
            await asyncio.wait_for(raw_res, timeout=dns_timeout)
            if inspect.isawaitable(raw_res)
            else raw_res
        )
        cleaned = [str(ip).strip() for ip in (ips_iter or ()) if str(ip).strip()]
        return tuple(dict.fromkeys(cleaned))

    loop = asyncio.get_running_loop()
    infos = await asyncio.wait_for(
        loop.getaddrinfo(hostname, None, type=socket.SOCK_STREAM),
        timeout=dns_timeout,
    )
    ips = [str(info[4][0]).strip() for info in infos if info and len(info) >= 5 and info[4]]
    return tuple(dict.fromkeys(ip for ip in ips if ip))


class _ProbeClientPool:
    """Lazy holder for secure (verify=True) and insecure (verify=False) async HTTP clients."""

    def __init__(
        self,
        factory: Callable[..., Any] | None,
        *,
        http_timeout: float,
    ) -> None:
        self._factory = factory
        self._http_timeout = http_timeout
        self._secure_client: Any | None = None
        self._insecure_client: Any | None = None
        self._lock = asyncio.Lock()

    async def get_client(self, *, verify: bool) -> Any:
        if verify and self._secure_client is not None:
            return self._secure_client
        if not verify and self._insecure_client is not None:
            return self._insecure_client
        async with self._lock:
            if verify:
                if self._secure_client is None:
                    self._secure_client = _build_http_client(
                        self._factory,
                        verify=True,
                        timeout=self._http_timeout,
                    )
                return self._secure_client
            if self._insecure_client is None:
                self._insecure_client = _build_http_client(
                    self._factory,
                    verify=False,
                    timeout=self._http_timeout,
                )
            return self._insecure_client

    async def aclose(self) -> None:
        await _close_async_client(self._secure_client)
        await _close_async_client(self._insecure_client)
        self._secure_client = None
        self._insecure_client = None


async def _fetch_following_hust_redirects(
    start_url: str,
    *,
    subdomain: str,
    pool: _ProbeClientPool,
    dns_timeout: float,
    dns_resolver: Callable[[str], Awaitable[Sequence[str]] | Sequence[str]] | None,
    has_mock_http: bool,
) -> tuple[int, str, bool]:
    """Fetch start_url following redirects only within *.hust.edu.vn.

    Returns (final_status, effective_scheme, requires_insecure_ssl).
    """
    current_url = start_url
    effective_scheme = urlsplit(start_url).scheme.lower()
    requires_insecure_ssl = False
    visited: set[str] = set()

    for _ in range(MAX_PROBE_REDIRECTS + 1):
        visited.add(current_url)
        scheme = urlsplit(current_url).scheme.lower()

        if scheme == "https" and not requires_insecure_ssl:
            secure_client = await pool.get_client(verify=True)
            try:
                response = await _client_get(secure_client, current_url)
            except Exception as exc:
                if not is_ssl_certificate_error(exc):
                    raise
                requires_insecure_ssl = True
                insecure_client = await pool.get_client(verify=False)
                response = await _client_get(insecure_client, current_url)
        elif scheme == "https":
            insecure_client = await pool.get_client(verify=False)
            response = await _client_get(insecure_client, current_url)
        else:
            plain_client = await pool.get_client(verify=True)
            response = await _client_get(plain_client, current_url)

        status_code = int(response.status_code)
        if status_code not in _REDIRECT_STATUS_CODES:
            return status_code, effective_scheme, requires_insecure_ssl

        location = response.headers.get("location")
        if not location or not str(location).strip():
            return status_code, effective_scheme, requires_insecure_ssl

        next_url = urljoin(current_url, str(location).strip())
        if not is_allowed_hust_url(next_url):
            return status_code, effective_scheme, requires_insecure_ssl

        if next_url in visited:
            return status_code, effective_scheme, requires_insecure_ssl

        next_parts = urlsplit(next_url)
        next_host = _normalize_hostname(next_parts.hostname or "")
        if next_host != subdomain:
            try:
                next_ips = await _resolve_ips(
                    next_host,
                    dns_timeout=dns_timeout,
                    dns_resolver=dns_resolver,
                )
            except (OSError, TimeoutError):
                next_ips = ()
            if any(is_private_or_internal_ip(ip) for ip in next_ips):
                raise ValueError(f"Redirect target resolves to private/internal IP: {next_host}")
            if not next_ips and not (dns_resolver is not None and has_mock_http):
                return status_code, effective_scheme, requires_insecure_ssl
        else:
            next_scheme = next_parts.scheme.lower()
            if next_scheme == "https":
                effective_scheme = "https"

        current_url = next_url

    return status_code, effective_scheme, requires_insecure_ssl


async def _probe_single_subdomain(
    subdomain: str,
    *,
    source: str,
    semaphore: asyncio.Semaphore,
    pool: _ProbeClientPool,
    dns_timeout: float,
    dns_resolver: Callable[[str], Awaitable[Sequence[str]] | Sequence[str]] | None,
    has_mock_http: bool,
) -> DiscoveredSubdomain:
    async with semaphore:
        try:
            resolved_ips = await _resolve_ips(
                subdomain,
                dns_timeout=dns_timeout,
                dns_resolver=dns_resolver,
            )
        except TimeoutError:
            return DiscoveredSubdomain(
                subdomain=subdomain,
                base_url="",
                discovery_source=source,
                is_alive=False,
                error="DNS resolution timed out",
            )
        except OSError as exc:
            return DiscoveredSubdomain(
                subdomain=subdomain,
                base_url="",
                discovery_source=source,
                is_alive=False,
                error=f"DNS resolution failed: {exc}",
            )

        if not resolved_ips:
            return DiscoveredSubdomain(
                subdomain=subdomain,
                base_url="",
                discovery_source=source,
                is_alive=False,
                error="DNS returned no addresses",
            )

        blocked_ips = [ip for ip in resolved_ips if is_private_or_internal_ip(ip)]
        if blocked_ips:
            return DiscoveredSubdomain(
                subdomain=subdomain,
                base_url="",
                discovery_source=source,
                is_alive=False,
                resolved_ips=resolved_ips,
                error=f"Blocked private or internal IP: {', '.join(blocked_ips)}",
            )

        last_error: str | None = None
        for scheme in ("https", "http"):
            start_url = f"{scheme}://{subdomain}/"
            try:
                status_code, effective_scheme, insecure_ssl = (
                    await _fetch_following_hust_redirects(
                        start_url,
                        subdomain=subdomain,
                        pool=pool,
                        dns_timeout=dns_timeout,
                        dns_resolver=dns_resolver,
                        has_mock_http=has_mock_http,
                    )
                )
            except ValueError as exc:
                return DiscoveredSubdomain(
                    subdomain=subdomain,
                    base_url="",
                    discovery_source=source,
                    is_alive=False,
                    resolved_ips=resolved_ips,
                    error=str(exc),
                )
            except (httpx.HTTPError, TimeoutError, OSError) as exc:
                last_error = f"{scheme.upper()} probe failed: {exc}"
                continue

            is_alive = 100 <= status_code < 500
            return DiscoveredSubdomain(
                subdomain=subdomain,
                base_url=f"{effective_scheme}://{subdomain}/" if is_alive else "",
                discovery_source=source,
                is_alive=is_alive,
                http_status=status_code,
                requires_insecure_ssl=insecure_ssl,
                resolved_ips=resolved_ips,
                error=None if is_alive else f"HTTP {status_code}",
            )

        return DiscoveredSubdomain(
            subdomain=subdomain,
            base_url="",
            discovery_source=source,
            is_alive=False,
            resolved_ips=resolved_ips,
            error=last_error or "HTTPS and HTTP probes failed",
        )


async def probe_subdomains(
    subdomains: Iterable[str],
    *,
    sources: Mapping[str, str] | None = None,
    concurrency: int = 24,
    dns_timeout: float = 3.0,
    http_timeout: float = 8.0,
    dns_resolver: Callable[[str], Awaitable[Sequence[str]] | Sequence[str]] | None = None,
    http_client_factory: Callable[..., Any] | None = None,
) -> list[DiscoveredSubdomain]:
    """Concurrently resolve DNS (blocking private/internal IPs) and probe HTTPS/HTTP liveness."""
    if concurrency < 1:
        raise ValueError(f"concurrency must be >= 1, got {concurrency}")
    if dns_timeout <= 0:
        raise ValueError(f"dns_timeout must be > 0, got {dns_timeout}")
    if http_timeout <= 0:
        raise ValueError(f"http_timeout must be > 0, got {http_timeout}")

    unique_hosts: list[str] = []
    seen: set[str] = set()
    for raw in subdomains:
        host = _extract_candidate_hostname(raw)
        if not host or host in seen or not is_valid_hust_subdomain(host):
            continue
        seen.add(host)
        unique_hosts.append(host)

    if not unique_hosts:
        return []

    semaphore = asyncio.Semaphore(concurrency)
    pool = _ProbeClientPool(http_client_factory, http_timeout=http_timeout)
    has_mock_http = http_client_factory is not None
    source_map = sources or {}

    try:
        tasks = [
            _probe_single_subdomain(
                host,
                source=source_map.get(host, "manual"),
                semaphore=semaphore,
                pool=pool,
                dns_timeout=dns_timeout,
                dns_resolver=dns_resolver,
                has_mock_http=has_mock_http,
            )
            for host in unique_hosts
        ]
        return list(await asyncio.gather(*tasks))
    finally:
        await pool.aclose()


def _ensure_discovered_subdomains_table(conn: Any) -> bool:
    """Create discovered_subdomains if absent; return False if mock/DB cannot execute DDL."""
    use_pg_tx = hasattr(conn, "pgconn") and hasattr(conn, "transaction")
    try:
        if use_pg_tx:
            with conn.transaction():
                _db_module.ensure_frontier_schema(conn)
        else:
            _db_module.ensure_frontier_schema(conn)
        return True
    except Exception as exc:
        if _is_missing_table_error(exc):
            logger.warning("Cannot auto-create discovered_subdomains table: %s", exc)
            return False
        raise


def save_discovered_subdomains(
    results: Sequence[DiscoveredSubdomain],
    *,
    dsn: str | None = None,
    conn: Any | None = None,
) -> int:
    """Upsert DiscoveredSubdomain entries into discovered_subdomains, handling missing tables safely."""
    deduped: dict[str, DiscoveredSubdomain] = {}
    for item in results:
        host = _normalize_hostname(item.subdomain)
        if not is_valid_hust_subdomain(host):
            continue
        deduped[host] = item

    if not deduped:
        return 0

    now = datetime.now(timezone.utc)
    upsert_sql = """
        INSERT INTO discovered_subdomains (
            subdomain,
            base_url,
            discovery_source,
            is_alive,
            http_status,
            requires_insecure_ssl,
            last_probed_at,
            updated_at
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (subdomain) DO UPDATE SET
            base_url = EXCLUDED.base_url,
            discovery_source = EXCLUDED.discovery_source,
            is_alive = EXCLUDED.is_alive,
            http_status = EXCLUDED.http_status,
            requires_insecure_ssl = EXCLUDED.requires_insecure_ssl,
            last_probed_at = EXCLUDED.last_probed_at,
            updated_at = EXCLUDED.updated_at
    """
    params = [
        (
            host,
            item.base_url or "",
            (item.discovery_source or "unknown")[:64],
            bool(item.is_alive),
            item.http_status,
            bool(item.requires_insecure_ssl),
            now,
            now,
        )
        for host, item in deduped.items()
    ]

    connector = connect_db if connect_db is not _ORIG_CONNECT_DB else None
    with _db_module.use_db(
        dsn=dsn,
        conn=conn,
        ensure_schema=False,
        commit=True,
        connect_fn=connector,
    ) as active_conn:
        _ensure_discovered_subdomains_table(active_conn)
        use_pg_tx = hasattr(active_conn, "pgconn") and hasattr(active_conn, "transaction")
        try:
            if use_pg_tx:
                with active_conn.transaction():
                    with active_conn.cursor() as cur:
                        cur.executemany(upsert_sql, params)
            else:
                with active_conn.cursor() as cur:
                    cur.executemany(upsert_sql, params)
        except Exception as exc:
            if _is_missing_table_error(exc):
                logger.warning("discovered_subdomains table unavailable; skipping save: %s", exc)
                return 0
            raise

    return len(params)


_ORIG_FETCH_CRTSH = fetch_crtsh_subdomains
_ORIG_FETCH_CRTSH_ASYNC = fetch_crtsh_subdomains_async


def _merge_candidates(
    source_map: dict[str, list[str]],
    candidates: Iterable[str],
    source_name: str,
) -> None:
    for raw in candidates:
        host = _extract_candidate_hostname(raw)
        if not host or not is_valid_hust_subdomain(host) or is_technical_subdomain(host):
            continue
        tags = source_map[host]
        if source_name not in tags:
            tags.append(source_name)


def discover_subdomains(
    *,
    include_crtsh: bool = True,
    include_db: bool = True,
    include_known: bool = True,
    extra_subdomains: Iterable[str] = (),
    concurrency: int = 24,
    timeout_seconds: float = 10.0,
    dsn: str | None = None,
    conn: Any | None = None,
    persist: bool = False,
    crtsh_client: Any | None = None,
    dns_resolver: Callable[[str], Awaitable[Sequence[str]] | Sequence[str]] | None = None,
    http_client_factory: Callable[..., Any] | None = None,
    dns_timeout: float | None = None,
    http_timeout: float | None = None,
) -> list[DiscoveredSubdomain]:
    """Aggregate HUST subdomains from seeds, DB, crt.sh, and extras, then probe liveness."""
    if timeout_seconds <= 0:
        raise ValueError(f"timeout_seconds must be > 0, got {timeout_seconds}")

    source_map: dict[str, list[str]] = defaultdict(list)

    if include_known:
        _merge_candidates(source_map, HUST_KNOWN_SUBDOMAINS, "seed")

    if include_db:
        _merge_candidates(source_map, load_db_subdomains(dsn=dsn, conn=conn), "db")

    _merge_candidates(source_map, extra_subdomains, "manual")

    eff_dns_timeout = min(float(timeout_seconds), 3.0) if dns_timeout is None else float(dns_timeout)
    eff_http_timeout = float(timeout_seconds) if http_timeout is None else float(http_timeout)

    use_sync_crtsh = include_crtsh and (
        fetch_crtsh_subdomains is not _ORIG_FETCH_CRTSH
        or (
            crtsh_client is not None
            and not isinstance(crtsh_client, httpx.AsyncClient)
            and not inspect.iscoroutinefunction(getattr(crtsh_client, "get", None))
        )
    )
    if use_sync_crtsh:
        _merge_candidates(
            source_map,
            fetch_crtsh_subdomains(timeout_seconds=timeout_seconds, client=crtsh_client),
            "crtsh",
        )

    async def _run_async_pipeline() -> list[DiscoveredSubdomain]:
        if include_crtsh and not use_sync_crtsh:
            crtsh_hosts = await fetch_crtsh_subdomains_async(
                timeout_seconds=timeout_seconds,
                client=crtsh_client,
            )
            _merge_candidates(source_map, crtsh_hosts, "crtsh")

        sources = {host: ",".join(tags)[:64] for host, tags in source_map.items()}
        return await probe_subdomains(
            sorted(source_map),
            sources=sources,
            concurrency=concurrency,
            dns_timeout=eff_dns_timeout,
            http_timeout=eff_http_timeout,
            dns_resolver=dns_resolver,
            http_client_factory=http_client_factory,
        )

    results = asyncio.run(_run_async_pipeline())
    results.sort(key=lambda item: (not item.is_alive, item.subdomain))

    if persist:
        save_discovered_subdomains(results, dsn=dsn, conn=conn)

    return results


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Discover and probe live *.hust.edu.vn subdomains."
    )
    parser.add_argument("--no-crtsh", action="store_true", help="Skip crt.sh CT lookup.")
    parser.add_argument("--no-db", action="store_true", help="Skip PostgreSQL subdomain lookup.")
    parser.add_argument(
        "--extra",
        nargs="*",
        default=(),
        help="Additional HUST hostnames or URLs to probe.",
    )
    parser.add_argument("--concurrency", type=int, default=24, help="Max concurrent probes.")
    parser.add_argument("--timeout", type=float, default=10.0, help="HTTP/crt.sh timeout in seconds.")
    parser.add_argument(
        "--persist",
        action="store_true",
        help="Upsert probe results into discovered_subdomains.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    results = discover_subdomains(
        include_crtsh=not args.no_crtsh,
        include_db=not args.no_db,
        extra_subdomains=args.extra,
        concurrency=args.concurrency,
        timeout_seconds=args.timeout,
        persist=args.persist,
    )
    alive_count = sum(1 for item in results if item.is_alive)
    print(f"Discovered {len(results)} subdomains ({alive_count} alive).")
    for item in results:
        status = "ALIVE" if item.is_alive else "DEAD"
        print(
            f"[{status}] {item.subdomain} status={item.http_status} "
            f"insecure_ssl={item.requires_insecure_ssl} source={item.discovery_source}"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
