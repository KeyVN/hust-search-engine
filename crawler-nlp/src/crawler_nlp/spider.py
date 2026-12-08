from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import unicodedata
from collections.abc import AsyncIterator, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Self, cast
from urllib.parse import urljoin, urlsplit

import scrapy
from bs4 import BeautifulSoup, Comment, Tag
from OpenSSL import SSL
from scrapy import signals
from scrapy.core.downloader.contextfactory import _ScrapyClientContextFactory
from scrapy.core.downloader.tls import (
    _TWISTED_VERSION_MAP,
    _ScrapyClientTLSOptions,
    _ScrapyClientTLSOptions26,
)
from scrapy.crawler import Crawler, CrawlerProcess
from scrapy.exceptions import DownloadCancelledError, IgnoreRequest, StopDownload
from scrapy.http import Request, Response, TextResponse
from scrapy.utils._deps_compat import TWISTED_TLS_NEW_IMPL
from scrapy.utils._ssl import _get_tls_version_limits
from twisted.internet._sslverify import ClientTLSOptions, trustRootFromCertificates
from twisted.internet.ssl import Certificate, TLSVersion, optionsForClientTLS
from twisted.python.failure import Failure
from twisted.web.iweb import IPolicyForHTTPS
from zope.interface import implementer

from crawler_nlp.config import CrawlerSettings
from crawler_nlp.crawl_models import (
    AttachmentDownloadPayload,
    CrawledPagePayload,
    CrawlItem,
    CrawlStatusEvent,
    DocumentLinkPayload,
    KnownUrlState,
    deserialize_crawl_item,
    serialize_crawl_item,
)
from crawler_nlp.link_processing import (
    DEFAULT_MAX_EXTENDED_TEXT_CHARS,
    bound_context_around_anchor,
    normalize_inline_text,
    safe_canonicalize_hust_url,
)
from crawler_nlp.url_utils import (
    DOCUMENT_EXTENSIONS,
    canonicalize_url,
    compute_doc_id,
    detect_doc_type,
    extract_filename,
    extract_subdomain,
    is_allowed_hust_url,
)

logger = logging.getLogger(__name__)

PLAYWRIGHT_FALLBACK_MIN_CHARS = 200
ATTACHMENT_PRIORITY = 10
SEED_PRIORITY = 5
HTML_PRIORITY = 0
_PEM_CERT_BLOCK_RE = re.compile(
    r"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----",
    re.DOTALL,
)
_STRIP_TAGS: tuple[str, ...] = ("script", "style", "noscript", "template")
_BOILERPLATE_CONTAINER_TAGS: frozenset[str] = frozenset({"nav", "header", "footer", "aside"})
_BOILERPLATE_ARIA_ROLES: frozenset[str] = frozenset({"navigation", "banner", "contentinfo"})
_TIGHT_CONTEXT_TAGS: frozenset[str] = frozenset(
    {"p", "li", "td", "th", "dd", "dt", "blockquote", "figcaption", "h1", "h2", "h3", "h4", "h5", "h6"}
)
_BLOCK_CONTEXT_TAGS: frozenset[str] = _TIGHT_CONTEXT_TAGS | frozenset({"div", "article", "section"})
_SAPO_META_SELECTORS: tuple[tuple[str, str], ...] = (
    ("name", "description"),
    ("property", "og:description"),
    ("name", "twitter:description"),
    ("itemprop", "description"),
)
_SAPO_DOM_SELECTORS: tuple[str, ...] = (
    ".hometext",
    ".sapo",
    ".article-sapo",
    ".news-sapo",
    ".entry-summary",
    "p.lead",
    "[itemprop='description']:not(meta)",
)
_PUBLISHED_META_SELECTORS: tuple[tuple[str, str], ...] = (
    ("property", "article:published_time"),
    ("name", "pubdate"),
    ("name", "publishdate"),
    ("name", "date"),
    ("itemprop", "datePublished"),
)


def _decode_header(headers: Mapping[Any, Any], name: str, max_len: int | None = None) -> str | None:
    raw = headers.get(name)
    if raw is None:
        raw = headers.get(name.encode("latin-1"))
    if raw is None:
        lowered = name.lower()
        for key, val in headers.items():
            key_str = key.decode("latin-1", errors="ignore") if isinstance(key, bytes) else str(key)
            if key_str.lower() == lowered:
                raw = val
                break
    if raw is None:
        return None
    if isinstance(raw, bytes):
        value = raw.decode("latin-1", errors="replace").strip()
    else:
        value = str(raw).strip()
    if not value:
        return None
    if max_len is not None and len(value) > max_len:
        return value[:max_len]
    return value


def _parse_iso_datetime(raw: str | None) -> datetime | None:
    if not raw:
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    candidate = cleaned[:-1] + "+00:00" if cleaned.endswith("Z") else cleaned
    try:
        dt = datetime.fromisoformat(candidate)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _load_trust_root_from_pem(bundle_path: str) -> Any:
    path = Path(bundle_path)
    if not path.is_file():
        raise FileNotFoundError(f"Custom CA bundle not found: {bundle_path}")
    pem_text = path.read_text(encoding="utf-8")
    blocks = _PEM_CERT_BLOCK_RE.findall(pem_text)
    if not blocks:
        raise ValueError(f"Custom CA bundle contains no PEM certificates: {bundle_path}")
    certs = [Certificate.loadPEM(block.encode("ascii")) for block in blocks]
    return trustRootFromCertificates(certs)


def _coerce_domain_list(raw: Any) -> tuple[str, ...]:
    if raw is None:
        return ()
    if isinstance(raw, str):
        items = raw.split(",")
    elif isinstance(raw, Iterable):
        items = list(raw)
    else:
        return ()
    return tuple(str(item).strip().lower() for item in items if str(item).strip())


def compute_content_hash(title_raw: str, content_raw: str) -> str:
    """Compute SHA-256 content_hash matching crawler_nlp.ingest_json."""
    return hashlib.sha256(f"{title_raw}\n{content_raw}".encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class ExtractedLink:
    url: str
    anchor_text: str
    extended_text: str = ""


@dataclass(frozen=True, slots=True)
class ExtractedHtml:
    title_raw: str
    content_raw: str
    published_at: datetime | None
    links: tuple[ExtractedLink, ...]
    sapo: str = ""
    outlinks: tuple[ExtractedLink, ...] = ()


def _is_inside_boilerplate_container(tag: Tag) -> bool:
    for node in (tag, *tag.parents):
        if not isinstance(node, Tag):
            continue
        if (node.name or "").lower() in _BOILERPLATE_CONTAINER_TAGS:
            return True
        raw_role = node.get("role")
        if raw_role:
            roles = {part.strip().lower() for part in str(raw_role).split() if part.strip()}
            if roles & _BOILERPLATE_ARIA_ROLES:
                return True
    return False


def _extract_anchor_extended_text(anchor: Tag, anchor_text: str) -> str:
    anchor_norm = normalize_inline_text(anchor_text).lower()
    fallback_text = ""
    for parent in anchor.parents:
        if not isinstance(parent, Tag):
            continue
        tag_name = (parent.name or "").lower()
        if tag_name in {"body", "html", "main"}:
            break
        if tag_name in _BOILERPLATE_CONTAINER_TAGS:
            break
        if tag_name not in _BLOCK_CONTEXT_TAGS:
            continue

        block_text = normalize_inline_text(parent.get_text(" ", strip=True))
        if not block_text:
            continue
        if not fallback_text:
            fallback_text = block_text

        if len(block_text) > 600 and anchor_norm and anchor_norm in block_text.lower():
            return bound_context_around_anchor(anchor_text, block_text, max_chars=DEFAULT_MAX_EXTENDED_TEXT_CHARS)

        if block_text.lower() != anchor_norm and len(block_text) > len(anchor_text):
            return bound_context_around_anchor(anchor_text, block_text, max_chars=DEFAULT_MAX_EXTENDED_TEXT_CHARS)

        if tag_name in _TIGHT_CONTEXT_TAGS:
            # Keep stepping one level up only when tight tag contains nothing beyond the anchor itself.
            continue
        break

    return (
        bound_context_around_anchor(anchor_text, fallback_text, max_chars=DEFAULT_MAX_EXTENDED_TEXT_CHARS)
        if fallback_text
        else ""
    )


def _extract_anchor_text(anchor: Tag) -> str:
    text = " ".join(anchor.get_text(" ", strip=True).split())
    if not text:
        title_attr = str(anchor.get("title") or "").strip()
        if title_attr:
            text = " ".join(title_attr.split())
        else:
            img = anchor.find("img", alt=True)
            if img:
                text = " ".join(str(img.get("alt") or "").split())
    return unicodedata.normalize("NFC", text)


def _extract_sapo_from_soup(soup: BeautifulSoup) -> str:
    for attr_name, attr_val in _SAPO_META_SELECTORS:
        meta_tag = soup.find("meta", attrs={attr_name: re.compile(f"^{re.escape(attr_val)}$", re.IGNORECASE)})
        if meta_tag and meta_tag.get("content"):
            cleaned = normalize_inline_text(meta_tag["content"])
            if cleaned:
                return cleaned

    for selector in _SAPO_DOM_SELECTORS:
        for node in soup.select(selector):
            if isinstance(node, Tag) and not _is_inside_boilerplate_container(node):
                cleaned = normalize_inline_text(node.get_text(" ", strip=True))
                if cleaned:
                    return cleaned
    return ""


def extract_html_content(html: str, base_url: str) -> ExtractedHtml:
    """Extract clean title, sapo, visible text, publish date, and resolved links from HTML."""
    try:
        soup = BeautifulSoup(html, "lxml")
    except Exception:
        soup = BeautifulSoup(html, "html.parser")

    published_at: datetime | None = None
    for attr_name, attr_val in _PUBLISHED_META_SELECTORS:
        meta_tag = soup.find("meta", attrs={attr_name: attr_val})
        if meta_tag and meta_tag.get("content"):
            published_at = _parse_iso_datetime(str(meta_tag["content"]))
            if published_at is not None:
                break
    if published_at is None:
        time_tag = soup.find("time", attrs={"datetime": True})
        if time_tag:
            published_at = _parse_iso_datetime(str(time_tag["datetime"]))

    title_raw = ""
    if soup.title and soup.title.string:
        title_raw = " ".join(soup.title.get_text(" ", strip=True).split())
    if not title_raw:
        og_title = soup.find("meta", attrs={"property": "og:title"}) or soup.find(
            "meta", attrs={"name": "title"}
        )
        if og_title and og_title.get("content"):
            title_raw = " ".join(str(og_title["content"]).split())
    if not title_raw:
        h1 = soup.find("h1")
        if h1:
            title_raw = " ".join(h1.get_text(" ", strip=True).split())
    title_raw = unicodedata.normalize("NFC", title_raw)

    for tag in soup(_STRIP_TAGS):
        tag.decompose()
    for comment in soup.find_all(string=lambda text: isinstance(text, Comment)):
        comment.extract()

    sapo = _extract_sapo_from_soup(soup)

    canon_base_url = ""
    try:
        canon_base_url = canonicalize_url(base_url)
    except ValueError:
        canon_base_url = ""

    links_by_url: dict[str, ExtractedLink] = {}
    outlinks: list[ExtractedLink] = []
    seen_outlinks: set[tuple[str, str, str]] = set()

    for anchor in soup.find_all("a", href=True):
        href = str(anchor.get("href") or "").strip()
        if not href or href.lower().startswith(("mailto:", "javascript:", "tel:", "data:", "whatsapp:", "about:")):
            continue

        resolved = urljoin(base_url, href)
        text = _extract_anchor_text(anchor)
        in_boilerplate = _is_inside_boilerplate_container(anchor)
        extended_text = "" if in_boilerplate else _extract_anchor_extended_text(anchor, text)

        existing = links_by_url.get(resolved)
        if existing is None or (not existing.anchor_text and text) or (not existing.extended_text and extended_text):
            links_by_url[resolved] = ExtractedLink(
                url=resolved,
                anchor_text=text or (existing.anchor_text if existing else ""),
                extended_text=extended_text or (existing.extended_text if existing else ""),
            )

        if in_boilerplate:
            continue
        canon_target = safe_canonicalize_hust_url(resolved)
        if canon_target is None or (canon_base_url and canon_target == canon_base_url):
            continue
        out_sig = (canon_target, text.lower(), extended_text.lower())
        if out_sig in seen_outlinks:
            continue
        seen_outlinks.add(out_sig)
        outlinks.append(
            ExtractedLink(
                url=canon_target,
                anchor_text=text,
                extended_text=extended_text,
            )
        )

    root = soup.body if soup.body is not None else soup
    content_raw = " ".join(root.get_text(" ", strip=True).split())
    content_raw = unicodedata.normalize("NFC", content_raw)

    return ExtractedHtml(
        title_raw=title_raw,
        content_raw=content_raw,
        published_at=published_at,
        links=tuple(links_by_url.values()),
        sapo=sapo,
        outlinks=tuple(outlinks),
    )


class HustRequestFingerprinter:
    """Request fingerprinter preserving hash-routed SPA paths via url_utils.canonicalize_url."""

    @classmethod
    def from_crawler(cls, crawler: Crawler) -> Self:
        return cls()

    def fingerprint(self, request: Request) -> bytes:
        if request.meta.get("verbatim_url"):
            canon = request.url
        else:
            canon = canonicalize_url(request.url)

        hasher = hashlib.sha1()
        hasher.update(request.method.encode("ascii", errors="ignore"))
        hasher.update(b"\x00")
        hasher.update(canon.encode("utf-8"))
        hasher.update(b"\x00")
        hasher.update(request.body or b"")
        download_handler = request.meta.get("download_handler")
        if download_handler:
            hasher.update(b"\x00")
            hasher.update(str(download_handler).encode("utf-8"))
        return hasher.digest()


@implementer(IPolicyForHTTPS)
class HustClientContextFactory(_ScrapyClientContextFactory):
    """Per-domain TLS context factory for Scrapy.

    Verifies SSL certificates normally for all domains (with optional custom CA
    bundle support) and disables verification ONLY for domains explicitly
    configured in ``allow_insecure_ssl_domains``.
    """

    def __init__(
        self,
        method: int | None = SSL.SSLv23_METHOD,
        tls_verbose_logging: bool = False,
        tls_ciphers: str | None = None,
        *args: Any,
        allow_insecure_ssl_domains: Iterable[str] = (),
        custom_ca_bundle: str | None = None,
        verify_certificates: bool = True,
        tls_min_version: TLSVersion | None = None,
        tls_max_version: TLSVersion | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(
            method=method,
            tls_verbose_logging=tls_verbose_logging,
            tls_ciphers=tls_ciphers,
            *args,
            verify_certificates=verify_certificates,
            tls_min_version=tls_min_version,
            tls_max_version=tls_max_version,
            **kwargs,
        )
        self.allow_insecure_ssl_domains: frozenset[str] = frozenset(
            _coerce_domain_list(allow_insecure_ssl_domains)
        )
        cleaned_ca = (
            custom_ca_bundle.strip()
            if isinstance(custom_ca_bundle, str) and custom_ca_bundle.strip()
            else None
        )
        self.custom_ca_bundle: str | None = cleaned_ca
        self._custom_trust_root: Any = (
            _load_trust_root_from_pem(cleaned_ca) if cleaned_ca else None
        )

    @classmethod
    def from_crawler(
        cls,
        crawler: Crawler,
        method: int | None = SSL.SSLv23_METHOD,
        *args: Any,
        **kwargs: Any,
    ) -> Self:
        tls_verbose_logging = crawler.settings.getbool("DOWNLOADER_CLIENT_TLS_VERBOSE_LOGGING")
        tls_ciphers = crawler.settings["DOWNLOADER_CLIENT_TLS_CIPHERS"]
        tls_min_ver, tls_max_ver = _get_tls_version_limits(
            crawler.settings, _TWISTED_VERSION_MAP.__getitem__
        )
        if tls_min_ver or tls_max_ver:
            method = None

        raw_insecure = crawler.settings.get("ALLOW_INSECURE_SSL_DOMAINS")
        insecure_domains = _coerce_domain_list(raw_insecure)
        custom_ca_bundle = crawler.settings.get("CUSTOM_CA_BUNDLE")

        return cls(
            *args,
            method=method,
            tls_verbose_logging=tls_verbose_logging,
            tls_ciphers=tls_ciphers,
            allow_insecure_ssl_domains=insecure_domains,
            custom_ca_bundle=custom_ca_bundle,
            verify_certificates=True,
            tls_min_version=tls_min_ver,
            tls_max_version=tls_max_ver,
            **kwargs,
        )

    def is_insecure_domain(self, hostname: str) -> bool:
        """Return True iff hostname is explicitly configured for insecure TLS fallback."""
        host = hostname.strip().lower().rstrip(".")
        if not host:
            return False
        for pattern in self.allow_insecure_ssl_domains:
            if pattern.startswith("*."):
                suffix = pattern[2:]
                if host == suffix or host.endswith(f".{suffix}"):
                    return True
            elif host == pattern:
                return True
        return False

    def creatorForNetloc(self, hostname: bytes, port: int) -> ClientTLSOptions:
        host_str = hostname.decode("ascii", errors="ignore").lower()
        if self.is_insecure_domain(host_str):
            if TWISTED_TLS_NEW_IMPL:
                return _ScrapyClientTLSOptions26(
                    self._get_cert_options()._makeTLSConnection,
                    host_str,
                )
            return cast(
                "ClientTLSOptions",
                _ScrapyClientTLSOptions(
                    host_str,  # type: ignore[arg-type]
                    self._get_context(),  # type: ignore[arg-type]
                ),
            )

        creator = optionsForClientTLS(
            hostname=host_str,
            trustRoot=self._custom_trust_root,
            extraCertificateOptions=self._get_cert_options_kwargs(),
        )
        return cast("ClientTLSOptions", creator)


def _normalize_known_urls(
    known_urls: Mapping[str, KnownUrlState | Mapping[str, Any]] | None,
) -> dict[str, KnownUrlState]:
    normalized: dict[str, KnownUrlState] = {}
    if not known_urls:
        return normalized
    for raw_key, raw_state in known_urls.items():
        state = (
            raw_state
            if isinstance(raw_state, KnownUrlState)
            else KnownUrlState.from_mapping(raw_state, canonical_url=raw_key)
        )
        canon_key = canonicalize_url(state.canonical_url or raw_key)
        normalized[canon_key] = state
    return normalized


class HustSpider(scrapy.Spider):
    """Scrapy 2.13+ async spider with selective Playwright rendering and attachment prioritization."""

    name = "hust_crawler"

    def __init__(
        self,
        settings: CrawlerSettings | None = None,
        *,
        seeds: Sequence[str] | None = None,
        known_urls: Mapping[str, KnownUrlState | Mapping[str, Any]] | None = None,
        allow_hosts: Sequence[str] | None = None,
        enable_playwright: bool = True,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self.crawler_settings: CrawlerSettings = settings or CrawlerSettings.from_env()
        self.seed_urls: tuple[str, ...] = (
            tuple(seeds) if seeds is not None else self.crawler_settings.seed_urls
        )

        self.known_urls: dict[str, KnownUrlState] = _normalize_known_urls(known_urls)

        self.allow_hosts: frozenset[str] = frozenset(
            h.strip().lower() for h in (allow_hosts or ()) if h and h.strip()
        )
        self.allowed_domains: list[str] = ["hust.edu.vn", *sorted(self.allow_hosts)]
        self.spa_domains: frozenset[str] = frozenset(self.crawler_settings.spa_domains)
        self.insecure_ssl_domains: frozenset[str] = frozenset(
            self.crawler_settings.allow_insecure_ssl_domains
        )
        self.enable_playwright: bool = bool(enable_playwright)
        self.collected_items: list[CrawlItem] = []
        self.pages_crawled: int = 0

    @classmethod
    def from_crawler(cls, crawler: Crawler, *args: Any, **kwargs: Any) -> Self:
        spider = super().from_crawler(crawler, *args, **kwargs)
        crawler.signals.connect(spider._on_headers_received, signal=signals.headers_received)
        return spider

    def _on_headers_received(
        self,
        request: Request,
        headers: Mapping[Any, Any],
        body_length: int,
        spider: scrapy.Spider | None = None,
        **_: Any,
    ) -> None:
        active_spider = spider if spider is not None else self
        if (
            active_spider is not self
            or request.meta.get("is_robotstxt_request")
            or request.meta.get("dont_obey_robotstxt")
            or urlsplit(request.url).path == "/robots.txt"
            or _decode_header(headers, "Location") is not None
        ):
            return

        content_type = _decode_header(headers, "Content-Type")
        content_disposition = _decode_header(headers, "Content-Disposition")
        doc_type = detect_doc_type(
            request.url,
            content_type=content_type,
            content_disposition=content_disposition,
        )
        if doc_type is None:
            raise StopDownload(fail=False)

        if (
            doc_type in DOCUMENT_EXTENSIONS
            and isinstance(body_length, int)
            and body_length >= 0
            and body_length > self.crawler_settings.max_attachment_bytes
        ):
            logger.info(
                "Skipping oversized attachment (%d > %d bytes): %s",
                body_length,
                self.crawler_settings.max_attachment_bytes,
                request.url,
            )
            raise StopDownload(fail=False)

    def is_url_in_scope(self, url: str) -> bool:
        """Check whether URL belongs to hust.edu.vn / *.hust.edu.vn (or explicit test allow_hosts)."""
        if is_allowed_hust_url(url):
            return True
        if not self.allow_hosts:
            return False
        from urllib.parse import urlsplit

        try:
            parts = urlsplit(url.strip())
        except ValueError:
            return False
        if parts.scheme.lower() not in {"http", "https"} or not parts.netloc:
            return False
        host = (parts.hostname or "").lower().rstrip(".")
        return host in self.allow_hosts

    def _is_insecure_host(self, hostname: str) -> bool:
        host = hostname.strip().lower().rstrip(".")
        for pattern in self.insecure_ssl_domains:
            if pattern.startswith("*."):
                suffix = pattern[2:]
                if host == suffix or host.endswith(f".{suffix}"):
                    return True
            elif host == pattern:
                return True
        return False

    def _build_request(
        self,
        raw_url: str,
        *,
        priority: int | None = None,
        anchor_text: str = "",
        extended_text: str = "",
        force_playwright: bool | None = None,
        dont_filter: bool = False,
        include_conditional_headers: bool = True,
        extra_meta: Mapping[str, Any] | None = None,
    ) -> Request | None:
        if not self.is_url_in_scope(raw_url):
            return None

        canon_url = canonicalize_url(raw_url)
        doc_type = detect_doc_type(canon_url)
        if doc_type is None:
            return None

        is_attachment = doc_type in DOCUMENT_EXTENSIONS
        effective_priority = (
            priority
            if priority is not None
            else (ATTACHMENT_PRIORITY if is_attachment else HTML_PRIORITY)
        )

        host = extract_subdomain(canon_url)
        if not self.enable_playwright or is_attachment:
            use_playwright = False
        elif force_playwright is not None:
            use_playwright = force_playwright
        else:
            use_playwright = host in self.spa_domains

        headers: dict[str, str] = {}
        if include_conditional_headers:
            known = self.known_urls.get(canon_url)
            if known is not None:
                if known.etag:
                    headers["If-None-Match"] = known.etag
                if known.last_modified:
                    headers["If-Modified-Since"] = known.last_modified

        meta: dict[str, Any] = {
            "handle_httpstatus_all": True,
            "anchor_text": anchor_text,
            "extended_text": extended_text,
        }
        if is_attachment:
            meta["download_maxsize"] = self.crawler_settings.max_attachment_bytes

        if use_playwright:
            insecure = self._is_insecure_host(host)
            meta["playwright"] = True
            meta["playwright_context"] = "insecure" if insecure else "default"
            meta["playwright_context_kwargs"] = {"ignore_https_errors": insecure}

        if extra_meta:
            meta.update(extra_meta)

        return Request(
            url=canon_url,
            headers=headers,
            callback=self.parse,
            errback=self.handle_error,
            priority=effective_priority,
            dont_filter=dont_filter,
            meta=meta,
        )

    async def start(self) -> AsyncIterator[Request]:
        """Scrapy 2.13+ async entry point yielding in-scope canonical seed requests."""
        seen: set[str] = set()
        for raw_seed in self.seed_urls:
            if not raw_seed or not raw_seed.strip():
                continue
            if not self.is_url_in_scope(raw_seed):
                logger.warning("Skipping out-of-scope seed URL: %s", raw_seed)
                continue
            canon = canonicalize_url(raw_seed)
            if canon in seen:
                continue
            seen.add(canon)
            seed_doc_type = detect_doc_type(canon)
            seed_priority = (
                ATTACHMENT_PRIORITY
                if seed_doc_type in DOCUMENT_EXTENSIONS
                else SEED_PRIORITY
            )
            req = self._build_request(canon, priority=seed_priority, dont_filter=True)
            if req is not None:
                yield req

    def _emit(self, item: CrawlItem) -> CrawlItem:
        self.collected_items.append(item)
        return item

    def _yield_child_links(self, links: Sequence[ExtractedLink]) -> list[Request]:
        requests: list[Request] = []
        seen_canonical: set[str] = set()
        for link in links:
            if not self.is_url_in_scope(link.url):
                continue
            canon = canonicalize_url(link.url)
            if canon in seen_canonical:
                continue
            seen_canonical.add(canon)
            req = self._build_request(
                canon,
                anchor_text=link.anchor_text,
                extended_text=link.extended_text,
            )
            if req is not None:
                requests.append(req)
        return requests

    def parse(self, response: Response) -> Any:
        if "download_stopped" in response.flags:
            return
        if not self.is_url_in_scope(response.url):
            logger.warning("Dropping off-scope response after redirect: %s", response.url)
            return

        if not response.meta.get("playwright_retried") and not response.meta.get(
            "playwright_fallback_to_http"
        ):
            self.pages_crawled += 1

        canonical_url = canonicalize_url(response.url)
        doc_id = compute_doc_id(canonical_url)
        subdomain = extract_subdomain(canonical_url)
        etag = _decode_header(response.headers, "ETag", max_len=255)
        last_modified = _decode_header(response.headers, "Last-Modified", max_len=255)
        known = self.known_urls.get(canonical_url)

        if response.status == 304:
            yield self._emit(
                CrawlStatusEvent(
                    doc_id=doc_id,
                    canonical_url=canonical_url,
                    http_status=304,
                    etag=etag or (known.etag if known else None),
                    last_modified=last_modified or (known.last_modified if known else None),
                    event_type="not_modified",
                )
            )
            return

        if response.status in (404, 410):
            yield self._emit(
                CrawlStatusEvent(
                    doc_id=doc_id,
                    canonical_url=canonical_url,
                    http_status=response.status,
                    etag=etag,
                    last_modified=last_modified,
                    event_type="gone",
                )
            )
            return

        if 500 <= response.status < 600 or response.status in (408, 429):
            yield self._emit(
                CrawlStatusEvent(
                    doc_id=doc_id,
                    canonical_url=canonical_url,
                    http_status=response.status,
                    etag=etag,
                    last_modified=last_modified,
                    event_type="transient_failure",
                )
            )
            return

        if response.status < 200 or response.status >= 400:
            logger.info("Ignoring HTTP %s for %s", response.status, canonical_url)
            return

        content_type = _decode_header(response.headers, "Content-Type")
        content_disposition = _decode_header(response.headers, "Content-Disposition")
        doc_type = detect_doc_type(
            canonical_url,
            content_type=content_type,
            content_disposition=content_disposition,
        )
        if doc_type is None:
            return

        crawled_at = datetime.now(timezone.utc)

        if doc_type in DOCUMENT_EXTENSIONS:
            if len(response.body) > self.crawler_settings.max_attachment_bytes:
                logger.info(
                    "Skipping oversized attachment body (%d > %d bytes): %s",
                    len(response.body),
                    self.crawler_settings.max_attachment_bytes,
                    canonical_url,
                )
                return
            filename = extract_filename(canonical_url, content_disposition) or f"{doc_id[:12]}.{doc_type}"
            anchor_text = unicodedata.normalize(
                "NFC", str(response.meta.get("anchor_text") or "").strip()
            )
            extended_text = unicodedata.normalize(
                "NFC", str(response.meta.get("extended_text") or "").strip()
            )
            yield self._emit(
                AttachmentDownloadPayload(
                    doc_id=doc_id,
                    canonical_url=canonical_url,
                    subdomain=subdomain,
                    doc_type=doc_type,
                    filename=filename,
                    anchor_text=anchor_text,
                    raw_bytes=bytes(response.body),
                    etag=etag,
                    last_modified=last_modified,
                    http_status=response.status,
                    crawled_at=crawled_at,
                    extended_text=extended_text,
                )
            )
            return

        html_text = (
            response.text
            if isinstance(response, TextResponse)
            else response.body.decode("utf-8", errors="replace")
        )
        extracted = extract_html_content(html_text, base_url=canonical_url)
        outlinks = tuple(
            DocumentLinkPayload(
                target_url=link.url,
                target_doc_id=compute_doc_id(link.url),
                anchor_text=link.anchor_text,
                extended_text=link.extended_text,
            )
            for link in extracted.outlinks
        )
        payload = CrawledPagePayload(
            doc_id=doc_id,
            canonical_url=canonical_url,
            subdomain=subdomain,
            doc_type=doc_type,
            title_raw=extracted.title_raw,
            content_raw=extracted.content_raw,
            content_hash=compute_content_hash(extracted.title_raw, extracted.content_raw),
            etag=etag,
            last_modified=last_modified,
            http_status=response.status,
            published_at=extracted.published_at,
            crawled_at=crawled_at,
            sapo=extracted.sapo,
            outlinks=outlinks,
        )

        is_thin_static = len(extracted.content_raw.strip()) < PLAYWRIGHT_FALLBACK_MIN_CHARS
        already_rendered = bool(
            response.meta.get("playwright")
            or response.meta.get("playwright_retried")
            or response.meta.get("playwright_fallback_to_http")
        )
        if self.enable_playwright and is_thin_static and not already_rendered:
            retry_priority = response.request.priority if response.request else HTML_PRIORITY
            retry_req = self._build_request(
                canonical_url,
                priority=retry_priority,
                force_playwright=True,
                dont_filter=True,
                include_conditional_headers=False,
                extra_meta={
                    "playwright_retried": True,
                    "static_fallback_payload": payload,
                    "static_fallback_links": extracted.links,
                },
            )
            if retry_req is not None:
                yield retry_req
                return

        yield self._emit(payload)
        for child_req in self._yield_child_links(extracted.links):
            yield child_req

    def handle_error(self, failure: Failure) -> Any:
        if failure.check(IgnoreRequest):
            return

        request = getattr(failure, "request", None)
        if request is None:
            return

        if failure.check(DownloadCancelledError) and "download max size" in str(failure.value).lower():
            logger.info("Skipped oversized download: %s", request.url)
            return

        if request.meta.get("playwright_retried") and "static_fallback_payload" in request.meta:
            logger.warning(
                "Playwright fallback failed for %s (%s); keeping static HTML payload",
                request.url,
                failure.value,
            )
            fallback_payload: CrawledPagePayload = request.meta["static_fallback_payload"]
            fallback_links: Sequence[ExtractedLink] = request.meta.get("static_fallback_links") or ()
            yield self._emit(fallback_payload)
            for child_req in self._yield_child_links(fallback_links):
                yield child_req
            return

        if request.meta.get("playwright") and not request.meta.get("playwright_fallback_to_http"):
            logger.warning(
                "Playwright failed for SPA URL %s (%s); retrying once with plain HTTP",
                request.url,
                failure.value,
            )
            static_req = self._build_request(
                request.url,
                priority=request.priority,
                anchor_text=str(request.meta.get("anchor_text") or ""),
                force_playwright=False,
                dont_filter=True,
                include_conditional_headers=False,
                extra_meta={"playwright_fallback_to_http": True},
            )
            if static_req is not None:
                yield static_req
                return

        self.pages_crawled += 1
        canonical_url = canonicalize_url(request.url)
        doc_id = compute_doc_id(canonical_url)
        yield self._emit(
            CrawlStatusEvent(
                doc_id=doc_id,
                canonical_url=canonical_url,
                http_status=None,
                etag=None,
                last_modified=None,
                event_type="transient_failure",
            )
        )


class HustScopeDownloaderMiddleware:
    """Enforce URL domain scope before any HTTP request (including redirects) is sent."""

    def __init__(self, crawler: Crawler | None = None) -> None:
        self._crawler = crawler

    @classmethod
    def from_crawler(cls, crawler: Crawler) -> Self:
        return cls(crawler)

    def process_request(self, request: Request) -> None:
        spider = self._crawler.spider if self._crawler is not None else None
        if isinstance(spider, HustSpider) and not spider.is_url_in_scope(request.url):
            raise IgnoreRequest(f"Off-scope URL blocked: {request.url}")


def build_scrapy_settings(
    settings: CrawlerSettings,
    *,
    enable_playwright: bool = True,
    log_level: str = "WARNING",
) -> dict[str, Any]:
    """Build Scrapy settings dictionary honoring CrawlerSettings."""
    scrapy_settings: dict[str, Any] = {
        "BOT_NAME": "hust_crawler",
        "USER_AGENT": "HUSTSearchBot/1.0 (+https://hust.edu.vn)",
        "ROBOTSTXT_OBEY": True,
        "DEPTH_LIMIT": settings.max_depth,
        "DOWNLOAD_DELAY": settings.download_delay,
        "CONCURRENT_REQUESTS": settings.concurrent_requests,
        "CONCURRENT_REQUESTS_PER_DOMAIN": settings.concurrent_requests,
        "DOWNLOAD_TIMEOUT": 30,
        "RETRY_TIMES": 1,
        "HTTPERROR_ALLOW_ALL": True,
        "REDIRECT_ENABLED": True,
        "COOKIES_ENABLED": False,
        "TELNETCONSOLE_ENABLED": False,
        "LOG_LEVEL": log_level,
        "TWISTED_REACTOR": "twisted.internet.asyncioreactor.AsyncioSelectorReactor",
        "SCHEDULER_PRIORITY_QUEUE": "scrapy.pqueues.ScrapyPriorityQueue",
        "REQUEST_FINGERPRINTER_CLASS": "crawler_nlp.spider.HustRequestFingerprinter",
        "DOWNLOADER_CLIENTCONTEXTFACTORY": "crawler_nlp.spider.HustClientContextFactory",
        "DOWNLOADER_MIDDLEWARES": {
            "crawler_nlp.spider.HustScopeDownloaderMiddleware": 543,
        },
        "ALLOW_INSECURE_SSL_DOMAINS": list(settings.allow_insecure_ssl_domains),
        "CUSTOM_CA_BUNDLE": settings.custom_ca_bundle,
    }
    if settings.max_pages > 0:
        scrapy_settings["CLOSESPIDER_PAGECOUNT"] = settings.max_pages

    if enable_playwright:
        scrapy_settings["DOWNLOAD_HANDLERS"] = {
            "http": "scrapy_playwright.handler.ScrapyPlaywrightDownloadHandler",
            "https": "scrapy_playwright.handler.ScrapyPlaywrightDownloadHandler",
        }
        scrapy_settings["PLAYWRIGHT_BROWSER_TYPE"] = "chromium"
        scrapy_settings["PLAYWRIGHT_LAUNCH_OPTIONS"] = {"headless": True}
        scrapy_settings["PLAYWRIGHT_DEFAULT_NAVIGATION_TIMEOUT"] = 30000

    return scrapy_settings


def _run_spider_in_process(
    settings: CrawlerSettings,
    *,
    seeds: Sequence[str] | None = None,
    known_urls: Mapping[str, KnownUrlState | Mapping[str, Any]] | None = None,
    allow_hosts: Sequence[str] | None = None,
    enable_playwright: bool = True,
) -> tuple[list[CrawlItem], int]:
    """Run Scrapy CrawlerProcess once inside the current process (single-reactor safe)."""
    scrapy_settings = build_scrapy_settings(settings, enable_playwright=enable_playwright)
    process = CrawlerProcess(scrapy_settings, install_root_handler=False)
    crawler = process.create_crawler(HustSpider)

    collected: list[CrawlItem] = []

    def _on_item_scraped(item: Any, response: Any, spider: scrapy.Spider) -> None:
        collected.append(item)

    crawler.signals.connect(_on_item_scraped, signal=signals.item_scraped)
    process.crawl(
        crawler,
        settings=settings,
        seeds=seeds,
        known_urls=known_urls,
        allow_hosts=allow_hosts,
        enable_playwright=enable_playwright,
    )
    process.start()
    spider = cast("HustSpider | None", crawler.spider)
    pages_crawled = spider.pages_crawled if spider is not None else len(collected)
    if not collected and spider is not None and spider.collected_items:
        collected.extend(spider.collected_items)
    return collected, pages_crawled


def run_spider_collect(
    settings: CrawlerSettings,
    *,
    seeds: Sequence[str] | None = None,
    known_urls: Mapping[str, KnownUrlState | Mapping[str, Any]] | None = None,
    allow_hosts: Sequence[str] | None = None,
    enable_playwright: bool = True,
    timeout_seconds: float | None = None,
) -> tuple[list[CrawlItem], int]:
    """Execute a crawl cycle in an isolated Python subprocess so repeated runs never hit ReactorNotRestartable."""
    serialized_known: dict[str, dict[str, Any]] = {
        url_key: model.to_dict()
        for url_key, model in _normalize_known_urls(known_urls).items()
    }

    payload = {
        "settings": settings.to_dict(),
        "seeds": list(seeds) if seeds is not None else None,
        "known_urls": serialized_known,
        "allow_hosts": list(allow_hosts) if allow_hosts else [],
        "enable_playwright": bool(enable_playwright),
    }

    with tempfile.TemporaryDirectory(prefix="hust_spider_") as tmp_dir:
        tmp_path = Path(tmp_dir)
        in_path = tmp_path / "input.json"
        out_path = tmp_path / "output.json"
        in_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

        env = os.environ.copy()
        src_dir = str(Path(__file__).resolve().parents[1])
        existing_pypath = env.get("PYTHONPATH", "")
        if src_dir not in existing_pypath.split(os.pathsep):
            env["PYTHONPATH"] = (
                f"{src_dir}{os.pathsep}{existing_pypath}" if existing_pypath else src_dir
            )

        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "crawler_nlp.spider",
                "--worker-input",
                str(in_path),
                "--worker-output",
                str(out_path),
            ],
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_seconds,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"Spider subprocess failed with exit code {proc.returncode}: "
                f"{proc.stderr.strip() or proc.stdout.strip()}"
            )

        result_data = json.loads(out_path.read_text(encoding="utf-8"))
        items = [deserialize_crawl_item(entry) for entry in result_data.get("items", [])]
        pages_crawled = int(result_data.get("pages_crawled", 0))
        return items, pages_crawled


def _worker_cli(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="HUST Scrapy worker subprocess")
    parser.add_argument("--worker-input", type=Path, required=True)
    parser.add_argument("--worker-output", type=Path, required=True)
    args = parser.parse_args(argv)

    raw_input = json.loads(args.worker_input.read_text(encoding="utf-8"))
    settings = CrawlerSettings.from_dict(raw_input["settings"])
    seeds = raw_input.get("seeds")
    known_urls = raw_input.get("known_urls")
    allow_hosts = raw_input.get("allow_hosts")
    enable_playwright = bool(raw_input.get("enable_playwright", True))

    items, pages_crawled = _run_spider_in_process(
        settings,
        seeds=seeds,
        known_urls=known_urls,
        allow_hosts=allow_hosts,
        enable_playwright=enable_playwright,
    )
    output_payload = {
        "pages_crawled": pages_crawled,
        "items": [serialize_crawl_item(item) for item in items],
    }
    args.worker_output.write_text(
        json.dumps(output_payload, ensure_ascii=False),
        encoding="utf-8",
    )
    return 0


if __name__ == "__main__":
    sys.exit(_worker_cli())
