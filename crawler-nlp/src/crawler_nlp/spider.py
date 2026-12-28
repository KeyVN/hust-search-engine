from __future__ import annotations

import argparse
import hashlib
import html as html_lib
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import unicodedata
from collections.abc import AsyncIterator, Iterable, Iterator, Mapping, Sequence
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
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
    compute_content_hash,
    compute_doc_id,
    detect_doc_type,
    extract_filename,
    extract_subdomain,
    is_allowed_hust_url,
    is_crawler_trap,
    is_hub_url,
    is_moderation_blocked_url,
    is_ssl_certificate_error,
)

logger = logging.getLogger(__name__)

PLAYWRIGHT_FALLBACK_MIN_CHARS = 200
_ALLOWED_HTTP_STATUS_CODES: tuple[int, ...] = (304, *range(400, 600))
ATTACHMENT_PRIORITY = 10
SEED_PRIORITY = 5
HTML_PRIORITY = 0
_PEM_CERT_BLOCK_RE = re.compile(
    r"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----",
    re.DOTALL,
)
_STRIP_TAGS: tuple[str, ...] = ("script", "style", "noscript", "template")
_CONTENT_STRIP_TAGS: tuple[str, ...] = ("header", "nav", "footer", "aside", "form")
_BOILERPLATE_CONTAINER_TAGS: frozenset[str] = frozenset({"nav", "header", "footer", "aside"})
_BOILERPLATE_ARIA_ROLES: frozenset[str] = frozenset({"navigation", "banner", "contentinfo"})
_CONTENT_BOILERPLATE_ROLES: frozenset[str] = frozenset(
    {"navigation", "banner", "contentinfo", "search", "menu", "menubar", "complementary"}
)
_BOILERPLATE_ATTR_RE = re.compile(
    r"(?:^|[\s_-])(?:menu|navbar|nav-bar|navigation|breadcrumb|breadcrumbs|sidebar|side-bar|"
    r"searchform|search-form|searchbox|search-box|site-search|login|signin|sign-in|"
    r"skip-link|skip-to-content|skiplink|topbar|top-bar|site-header|site-footer|"
    r"page-header|page-footer|main-header|main-footer|main-nav|main-menu|footer|header|"
    r"related-news|related-posts|other-news|post-rating|article-rating)(?:$|[\s_-])",
    re.IGNORECASE,
)
_MAIN_CONTENT_SELECTORS: tuple[str, ...] = (
    "main",
    "article",
    "[role='main']",
    "#news-bodyhtml",
    ".bodytext",
    ".entry-content",
    ".post-content",
    ".page-content",
    ".content-detail",
    ".detail-content",
    ".article-content",
    ".news-content",
)
_LEADING_BOILERPLATE_RE = re.compile(
    r"^(?:skip\s+to\s+(?:main\s+)?content|toggle\s+navigation|nhập\s+từ\s+khóa\s+tìm\s+kiếm|đăng\s+nhập)[\s|»\-–—:•]*",
    re.IGNORECASE,
)
_TRAILING_BOILERPLATE_RE = re.compile(
    r"(?:\s*(?:đánh\s+giá\s+bài\s+viết(?:\s+xem\s+thêm)?|bài\s+viết\s+liên\s+quan|tin\s+liên\s+quan|các\s+tin\s+khác)\b[\s\S]*$|"
    r"\s*xem\s+thêm(?:\s*[:»…]|\s+\d{1,2}[/\-]\d{1,2}[/\-]\d{2,4}\b)[\s\S]*$|"
    r"\s*xem\s+thêm\s*[»….]*$)",
    re.IGNORECASE,
)
_MIN_MAIN_SELECTOR_CHARS = 60
_MIN_EXTRACTED_CONTENT_CHARS = 150
_SOFT_404_TITLE_RE = re.compile(
    r"(?:^\s*404\s*$|page\s+not\s+found|error\s+code\s*:\s*404|404\s+not\s+found|"
    r"không\s+tìm\s+thấy\s+trang|account\s+suspended|"
    r"apache\s+tomcat.*documentation\s+index)",
    re.IGNORECASE,
)
_SOFT_404_CONTENT_RE = re.compile(
    r"(?:page\s+not\s+found|error\s+code\s*:\s*404|404\s+not\s+found|"
    r"không\s+tìm\s+thấy\s+trang|account\s+suspended|"
    r"tên\s+miền\s+của\s+bạn\s+đã\s+được\s+trỏ\s+thành\s+công|"
    r"it\s+seems\s+we\s+can['’]t\s+find\s+what\s+you['’]re\s+looking\s+for)",
    re.IGNORECASE,
)
_JUNK_INFRA_CONTENT_RE = re.compile(
    r"(?:apache\s+tomcat.*documentation\s+index|"
    r"documentation\s+bundle\s+for\s+the\s+apache\s+tomcat)",
    re.IGNORECASE,
)
_SOFT_404_MAX_CONTENT_CHARS = 500
_VN_TZ = timezone(timedelta(hours=7))
_PUBLISHED_YEAR_MIN = 2000
_PUBLISHED_YEAR_MAX = 2030
_DMY_DATE_RE = re.compile(
    r"(?:(?P<h1_pre>\d{1,2}):(?P<m1_pre>\d{2})(?::(?P<s1_pre>\d{2}))?\s+)?"
    r"(?<!\d)(?P<day>\d{1,2})[/\-](?P<month>\d{1,2})[/\-](?P<year>20\d{2})(?!\d)"
    r"(?:[,\sT]+(?P<h2_post>\d{1,2}):(?P<m2_post>\d{2})(?::(?P<s2_post>\d{2}))?)?"
)
_PUBLISHED_DOM_SELECTORS: tuple[str, ...] = (
    ".time",
    ".date",
    ".post-date",
    ".entry-date",
    ".published",
    ".news-date",
    ".post-meta",
    ".article-date",
    ".created-date",
    ".meta-date",
    "[itemprop='datePublished']",
    "[itemprop='dateModified']",
)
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
    ("property", "og:updated_time"),
    ("name", "pubdate"),
    ("name", "publishdate"),
    ("name", "date"),
    ("itemprop", "datePublished"),
    ("itemprop", "dateModified"),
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
    dt = dt.astimezone(timezone.utc)
    if not (_PUBLISHED_YEAR_MIN <= dt.year <= _PUBLISHED_YEAR_MAX):
        return None
    return dt


def _parse_published_datetime(raw: str | None) -> datetime | None:
    if not raw:
        return None
    iso_dt = _parse_iso_datetime(raw)
    if iso_dt is not None:
        return iso_dt
    match = _DMY_DATE_RE.search(raw)
    if match is None:
        return None
    day = int(match.group("day"))
    month = int(match.group("month"))
    year = int(match.group("year"))
    if not (_PUBLISHED_YEAR_MIN <= year <= _PUBLISHED_YEAR_MAX):
        return None
    hour_str = match.group("h2_post") or match.group("h1_pre")
    min_str = match.group("m2_post") or match.group("m1_pre")
    sec_str = match.group("s2_post") or match.group("s1_pre")
    hour = int(hour_str) if hour_str is not None else 0
    minute = int(min_str) if min_str is not None else 0
    second = int(sec_str) if sec_str is not None else 0
    try:
        dt = datetime(year, month, day, hour, minute, second, tzinfo=_VN_TZ)
    except ValueError:
        return None
    return dt.astimezone(timezone.utc)


def _extract_json_ld_published_at(soup: BeautifulSoup) -> datetime | None:
    def _walk(obj: Any, key: str) -> datetime | None:
        if isinstance(obj, Mapping):
            val = obj.get(key)
            if isinstance(val, str):
                parsed = _parse_published_datetime(val)
                if parsed is not None:
                    return parsed
            for child in obj.values():
                parsed = _walk(child, key)
                if parsed is not None:
                    return parsed
        elif isinstance(obj, list):
            for item in obj:
                parsed = _walk(item, key)
                if parsed is not None:
                    return parsed
        return None

    scripts = soup.find_all("script", attrs={"type": re.compile(r"application/ld\+json", re.IGNORECASE)})
    parsed_docs: list[Any] = []
    for script in scripts:
        raw_text = script.string or script.get_text()
        if not raw_text or not raw_text.strip():
            continue
        try:
            parsed_docs.append(json.loads(raw_text))
        except (ValueError, TypeError):
            continue

    for key in ("datePublished", "dateModified"):
        for doc in parsed_docs:
            dt = _walk(doc, key)
            if dt is not None:
                return dt
    return None


def _resolve_origin_url(response: Response) -> str:
    req = getattr(response, "request", None)
    if req is not None:
        meta_origin = req.meta.get("origin_url")
        if meta_origin and str(meta_origin).strip():
            return str(meta_origin).strip()
        redirect_urls = req.meta.get("redirect_urls")
        if redirect_urls and isinstance(redirect_urls, (list, tuple)) and redirect_urls[0]:
            return str(redirect_urls[0]).strip()
    return str(response.url).strip()


def _resolve_request_origin_url(request: Request, fallback_url: str) -> str:
    meta_origin = request.meta.get("origin_url")
    if meta_origin and str(meta_origin).strip():
        return str(meta_origin).strip()
    redirect_urls = request.meta.get("redirect_urls")
    if redirect_urls and isinstance(redirect_urls, (list, tuple)) and redirect_urls[0]:
        return str(redirect_urls[0]).strip()
    return fallback_url


def _is_undefined_url(url: str) -> bool:
    try:
        path = urlsplit(url).path.rstrip("/").lower()
    except ValueError:
        return False
    return path.endswith("/undefined")


def _is_soft_404(title_raw: str, content_raw: str) -> bool:
    if title_raw and _SOFT_404_TITLE_RE.search(title_raw):
        return True
    if content_raw and _JUNK_INFRA_CONTENT_RE.search(content_raw):
        return True
    if content_raw and len(content_raw) < _SOFT_404_MAX_CONTENT_CHARS and _SOFT_404_CONTENT_RE.search(content_raw):
        return True
    return False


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


def _matches_domain_pattern(host: str, patterns: Iterable[str]) -> bool:
    for pattern in patterns:
        if pattern.startswith("*."):
            suffix = pattern[2:]
            if host == suffix or host.endswith(f".{suffix}"):
                return True
        elif host == pattern:
            return True
    return False


@dataclass(frozen=True, slots=True)
class SpooledAttachment:
    """Disk-spooled attachment metadata whose raw bytes live on disk."""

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
    origin_url: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.spool_path, Path):
            object.__setattr__(self, "spool_path", Path(self.spool_path))

    def read_bytes(self) -> bytes:
        """Read raw attachment bytes from the spooled file on disk."""
        return self.spool_path.read_bytes()

    def to_payload(self) -> AttachmentDownloadPayload:
        """Load raw bytes from disk and build an AttachmentDownloadPayload."""
        return AttachmentDownloadPayload(
            doc_id=self.doc_id,
            canonical_url=self.canonical_url,
            subdomain=self.subdomain,
            doc_type=self.doc_type,
            filename=self.filename,
            anchor_text=self.anchor_text,
            raw_bytes=self.read_bytes(),
            etag=self.etag,
            last_modified=self.last_modified,
            http_status=self.http_status,
            crawled_at=self.crawled_at,
            extended_text=self.extended_text,
            origin_url=self.origin_url,
        )


@dataclass(frozen=True, slots=True)
class SpiderStreamResult:
    """Result descriptor returned by run_spider_stream."""

    jsonl_path: Path
    spool_dir: Path
    pages_crawled: int
    items_count: int


def should_abort_playwright_request(request: Any) -> bool:
    """Abort non-content Playwright asset requests (images, media, fonts)."""
    raw_type = getattr(request, "resource_type", None) or ""
    return str(raw_type).strip().lower() in {"image", "media", "font"}


def _format_utc_iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.isoformat()


def _spool_attachment_to_disk(
    item: AttachmentDownloadPayload,
    spool_dir: Path,
) -> SpooledAttachment:
    """Persist attachment bytes directly to disk under spool_dir without base64."""
    spool_dir.mkdir(parents=True, exist_ok=True)
    safe_doc_id = re.sub(r"[^a-zA-Z0-9_-]+", "", item.doc_id) or compute_doc_id(item.canonical_url)
    safe_ext = re.sub(r"[^a-zA-Z0-9]+", "", item.doc_type) or "bin"
    spool_path = spool_dir / f"{safe_doc_id}.{safe_ext}"
    spool_path.write_bytes(item.raw_bytes)
    return SpooledAttachment(
        doc_id=item.doc_id,
        canonical_url=item.canonical_url,
        subdomain=item.subdomain,
        doc_type=item.doc_type,
        filename=item.filename,
        anchor_text=item.anchor_text,
        spool_path=spool_path,
        etag=item.etag,
        last_modified=item.last_modified,
        http_status=item.http_status,
        crawled_at=item.crawled_at,
        extended_text=item.extended_text,
        origin_url=item.origin_url,
    )


def _serialize_spooled_record(item: Any, spool_dir: Path) -> dict[str, Any]:
    if isinstance(item, AttachmentDownloadPayload):
        spooled = _spool_attachment_to_disk(item, spool_dir)
    elif isinstance(item, SpooledAttachment):
        spooled = item
    else:
        return serialize_crawl_item(item)

    return {
        "kind": "attachment_spool",
        "doc_id": spooled.doc_id,
        "canonical_url": spooled.canonical_url,
        "subdomain": spooled.subdomain,
        "doc_type": spooled.doc_type,
        "filename": spooled.filename,
        "anchor_text": spooled.anchor_text,
        "spool_path": str(spooled.spool_path),
        "etag": spooled.etag,
        "last_modified": spooled.last_modified,
        "http_status": spooled.http_status,
        "crawled_at": _format_utc_iso(spooled.crawled_at),
        "extended_text": spooled.extended_text,
        "origin_url": spooled.origin_url,
    }


def iter_spooled_items(
    jsonl_path: Path | str,
    *,
    load_attachment_bytes: bool = False,
) -> Iterator[CrawlItem | SpooledAttachment]:
    """Stream deserialized crawl items from a JSONL file produced by the spider."""
    path = Path(jsonl_path)
    with path.open("r", encoding="utf-8") as fh:
        for raw_line in fh:
            line = raw_line.strip()
            if not line:
                continue
            data = json.loads(line)
            kind = data.get("kind")
            if kind in ("page", "status_event"):
                yield deserialize_crawl_item(data)
            elif kind == "attachment_spool":
                spooled = SpooledAttachment(
                    doc_id=str(data["doc_id"]),
                    canonical_url=str(data["canonical_url"]),
                    subdomain=str(data["subdomain"]),
                    doc_type=str(data["doc_type"]),
                    filename=str(data["filename"]),
                    anchor_text=str(data["anchor_text"]),
                    spool_path=Path(data["spool_path"]),
                    etag=data.get("etag"),
                    last_modified=data.get("last_modified"),
                    http_status=int(data["http_status"]),
                    crawled_at=_parse_iso_datetime(data.get("crawled_at")),
                    extended_text=str(data.get("extended_text") or ""),
                    origin_url=data.get("origin_url"),
                )
                yield spooled.to_payload() if load_attachment_bytes else spooled
            elif kind == "attachment":
                yield deserialize_crawl_item(data)
            else:
                raise ValueError(f"Unknown spooled crawl item kind: {kind!r}")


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
    external_outlinks: tuple[str, ...] = ()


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


def _is_content_boilerplate_node(tag: Tag) -> bool:
    if not isinstance(tag, Tag) or tag.attrs is None:
        return False
    tag_name = (tag.name or "").lower()
    if tag_name in {"html", "body", "main", "article"}:
        return False
    if tag_name in _CONTENT_STRIP_TAGS:
        return True
    raw_role = tag.get("role")
    if raw_role:
        roles = {part.strip().lower() for part in str(raw_role).split() if part.strip()}
        if roles & _CONTENT_BOILERPLATE_ROLES:
            return True
    class_attr = tag.get("class")
    class_str = " ".join(str(c) for c in class_attr) if isinstance(class_attr, list) else str(class_attr or "")
    id_str = str(tag.get("id") or "")
    combined = f"{class_str} {id_str}".strip()
    if not combined or not _BOILERPLATE_ATTR_RE.search(combined):
        return False
    # Never delete a wrapper that contains the main article/content block.
    for selector in _MAIN_CONTENT_SELECTORS:
        try:
            if tag.select_one(selector) is not None:
                return False
        except Exception:
            continue
    return True


def _strip_leading_boilerplate(text: str) -> str:
    cleaned = text.strip()
    while True:
        updated = _LEADING_BOILERPLATE_RE.sub("", cleaned, count=1).strip()
        if updated == cleaned:
            return cleaned
        cleaned = updated


def _strip_trailing_boilerplate(text: str) -> str:
    cleaned = text.strip()
    if not cleaned:
        return ""
    return _TRAILING_BOILERPLATE_RE.sub("", cleaned).strip()


def _extract_main_text(soup: BeautifulSoup) -> str:
    best_main = ""
    for selector in _MAIN_CONTENT_SELECTORS:
        for node in soup.select(selector):
            if not isinstance(node, Tag) or node.decomposed or node.attrs is None:
                continue
            candidate = " ".join(node.get_text(" ", strip=True).split())
            if len(candidate) >= _MIN_MAIN_SELECTOR_CHARS and len(candidate) > len(best_main):
                best_main = candidate
    if best_main:
        return best_main
    root = soup.body if soup.body is not None else soup
    return " ".join(root.get_text(" ", strip=True).split())


def extract_html_content(html: str, base_url: str) -> ExtractedHtml:
    """Extract clean title, sapo, visible text, publish date, and resolved links from HTML."""
    try:
        soup = BeautifulSoup(html, "lxml")
    except Exception:
        soup = BeautifulSoup(html, "html.parser")

    published_at: datetime | None = _extract_json_ld_published_at(soup)
    if published_at is None:
        for attr_name, attr_val in _PUBLISHED_META_SELECTORS:
            meta_tag = soup.find("meta", attrs={attr_name: re.compile(f"^{re.escape(attr_val)}$", re.IGNORECASE)})
            if meta_tag and meta_tag.get("content"):
                published_at = _parse_published_datetime(str(meta_tag["content"]))
                if published_at is not None:
                    break
    if published_at is None:
        for time_tag in soup.find_all("time"):
            dt_attr = time_tag.get("datetime")
            if dt_attr:
                published_at = _parse_published_datetime(str(dt_attr))
                if published_at is not None:
                    break
            published_at = _parse_published_datetime(time_tag.get_text(" ", strip=True))
            if published_at is not None:
                break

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
    title_raw = unicodedata.normalize("NFC", " ".join(html_lib.unescape(title_raw).split()))

    for tag in soup(_STRIP_TAGS):
        tag.decompose()
    for comment in soup.find_all(string=lambda text: isinstance(text, Comment)):
        comment.extract()

    if published_at is None:
        for selector in _PUBLISHED_DOM_SELECTORS:
            for node in soup.select(selector):
                if isinstance(node, Tag) and not _is_inside_boilerplate_container(node):
                    published_at = _parse_published_datetime(node.get_text(" ", strip=True))
                    if published_at is not None:
                        break
            if published_at is not None:
                break

    canon_base_url = ""
    try:
        canon_base_url = canonicalize_url(base_url)
    except ValueError:
        canon_base_url = ""

    links_by_url: dict[str, ExtractedLink] = {}
    outlinks: list[ExtractedLink] = []
    seen_outlinks: set[tuple[str, str, str]] = set()
    external_outlinks: list[str] = []
    seen_external: set[str] = set()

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
        if canon_target is None:
            if resolved.lower().startswith(("http://", "https://")):
                ext_key = resolved.lower()
                if ext_key not in seen_external:
                    seen_external.add(ext_key)
                    external_outlinks.append(resolved)
            continue
        if canon_base_url and canon_target == canon_base_url:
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

    # Strip boilerplate containers/sections before extracting sapo and main body content.
    nodes_to_decompose = [
        node for node in list(soup.find_all(True)) if _is_content_boilerplate_node(node)
    ]
    for node in nodes_to_decompose:
        if not node.decomposed and node.parent is not None:
            node.decompose()

    sapo = _extract_sapo_from_soup(soup)
    if sapo:
        sapo = _strip_trailing_boilerplate(
            _strip_leading_boilerplate(" ".join(html_lib.unescape(sapo).split()))
        )
        sapo = unicodedata.normalize("NFC", sapo)
    else:
        sapo = ""

    raw_text = _extract_main_text(soup)
    raw_text = html_lib.unescape(raw_text)
    raw_text = _strip_trailing_boilerplate(_strip_leading_boilerplate(" ".join(raw_text.split())))
    content_raw = unicodedata.normalize("NFC", raw_text)

    return ExtractedHtml(
        title_raw=title_raw,
        content_raw=content_raw,
        published_at=published_at,
        links=tuple(links_by_url.values()),
        sapo=sapo,
        outlinks=tuple(outlinks),
        external_outlinks=tuple(external_outlinks),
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
        self.dynamic_insecure_domains: set[str] = set()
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

    def add_insecure_domain(self, hostname: str) -> None:
        """Dynamically allow insecure TLS fallback for a single hostname at runtime."""
        host = hostname.strip().lower().rstrip(".")
        if host:
            self.dynamic_insecure_domains.add(host)

    def is_insecure_domain(self, hostname: str) -> bool:
        """Return True iff hostname is explicitly or dynamically marked for insecure TLS."""
        host = hostname.strip().lower().rstrip(".")
        if not host:
            return False
        if host in self.dynamic_insecure_domains:
            return True
        return _matches_domain_pattern(host, self.allow_insecure_ssl_domains)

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
        collect_in_memory: bool = True,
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
        self.allow_insecure_ssl_fallback_hust: bool = bool(
            getattr(self.crawler_settings, "allow_insecure_ssl_fallback_hust", True)
        )
        self.max_pages_per_subdomain: int = max(
            0, int(getattr(self.crawler_settings, "max_pages_per_subdomain", 0))
        )
        self.enable_playwright: bool = bool(enable_playwright)
        self.collect_in_memory: bool = bool(collect_in_memory)
        self.collected_items: list[CrawlItem] = []
        self.pages_crawled: int = 0
        self._subdomain_page_counts: dict[str, int] = {}
        self._auto_insecure_domains: set[str] = set()
        self._context_factory: Any = None

    @staticmethod
    def _find_context_factory(crawler: Any) -> Any:
        if crawler is None:
            return None
        try:
            engine = getattr(crawler, "engine", None)
        except (AttributeError, RuntimeError):
            engine = None
        if engine is None:
            return None
        try:
            downloader = getattr(engine, "downloader", None)
        except (AttributeError, RuntimeError):
            downloader = None
        if downloader is None:
            return None
        direct = getattr(downloader, "contextFactory", None)
        if direct is not None:
            return direct
        handlers = getattr(downloader, "handlers", None)
        loaded = getattr(handlers, "_handlers", None)
        if isinstance(loaded, Mapping):
            for scheme in ("https", "http"):
                handler = loaded.get(scheme)
                if handler is None:
                    continue
                cf = getattr(handler, "_contextFactory", None) or getattr(
                    handler, "contextFactory", None
                )
                if cf is not None:
                    return cf
        return None

    def _resolve_context_factory(self) -> Any:
        if self._context_factory is not None:
            return self._context_factory
        crawler = getattr(self, "crawler", None)
        found = self._find_context_factory(crawler)
        if found is not None:
            self._context_factory = found
        return found

    def _on_spider_opened(self, spider: scrapy.Spider | None = None, **_: Any) -> None:
        if spider is not None and spider is not self:
            return
        self._resolve_context_factory()

    @classmethod
    def from_crawler(cls, crawler: Crawler, *args: Any, **kwargs: Any) -> Self:
        spider = super().from_crawler(crawler, *args, **kwargs)
        if "settings" not in kwargs and "ALLOW_INSECURE_SSL_FALLBACK_HUST" in crawler.settings:
            spider.allow_insecure_ssl_fallback_hust = crawler.settings.getbool(
                "ALLOW_INSECURE_SSL_FALLBACK_HUST",
                spider.allow_insecure_ssl_fallback_hust,
            )
        spider._context_factory = spider._find_context_factory(crawler)
        crawler.signals.connect(spider._on_headers_received, signal=signals.headers_received)
        crawler.signals.connect(spider._on_spider_opened, signal=signals.spider_opened)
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
        if not host:
            return False
        if host in self._auto_insecure_domains:
            return True
        return _matches_domain_pattern(host, self.insecure_ssl_domains)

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
        if is_crawler_trap(canon_url):
            return None
        doc_type = detect_doc_type(canon_url)
        if doc_type is None:
            return None

        host = extract_subdomain(canon_url)
        if (
            not dont_filter
            and self.max_pages_per_subdomain > 0
            and self._subdomain_page_counts.get(host, 0) >= self.max_pages_per_subdomain
        ):
            return None

        is_attachment = doc_type in DOCUMENT_EXTENSIONS
        effective_priority = (
            priority
            if priority is not None
            else (ATTACHMENT_PRIORITY if is_attachment else HTML_PRIORITY)
        )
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
            "handle_httpstatus_list": list(_ALLOWED_HTTP_STATUS_CODES),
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
            if is_crawler_trap(canon):
                logger.info("Skipping crawler trap seed URL: %s", canon)
                continue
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
        if self.collect_in_memory:
            self.collected_items.append(item)
        return item

    def _yield_child_links(self, links: Sequence[ExtractedLink]) -> list[Request]:
        requests: list[Request] = []
        seen_canonical: set[str] = set()
        for link in links:
            if not self.is_url_in_scope(link.url):
                continue
            canon = canonicalize_url(link.url)
            if is_crawler_trap(canon):
                continue
            blocked, mod_reason = is_moderation_blocked_url(canon, link.anchor_text)
            if blocked:
                logger.info("Skipping moderation-blocked child link %s (%s)", canon, mod_reason)
                continue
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

    def _emit_skipped(
        self,
        *,
        doc_id: str,
        canonical_url: str,
        skip_reason: str,
        origin_url: str | None = None,
        http_status: int | None = None,
        etag: str | None = None,
        last_modified: str | None = None,
    ) -> CrawlStatusEvent:
        return self._emit(
            CrawlStatusEvent(
                doc_id=doc_id,
                canonical_url=canonical_url,
                http_status=http_status,
                etag=etag,
                last_modified=last_modified,
                event_type="skipped",
                origin_url=origin_url,
                skip_reason=skip_reason,
            )
        )

    def parse(self, response: Response) -> Any:
        canonical_url = canonicalize_url(response.url)
        origin_url = _resolve_origin_url(response)
        doc_id = compute_doc_id(canonical_url)
        subdomain = extract_subdomain(canonical_url)

        if "download_stopped" in response.flags:
            yield self._emit_skipped(
                doc_id=doc_id,
                canonical_url=canonical_url,
                origin_url=origin_url,
                http_status=response.status,
                skip_reason="download_stopped",
            )
            return
        if not self.is_url_in_scope(response.url):
            logger.warning("Dropping off-scope response after redirect: %s", response.url)
            yield self._emit_skipped(
                doc_id=doc_id,
                canonical_url=canonical_url,
                origin_url=origin_url,
                http_status=response.status,
                skip_reason="off_scope_redirect",
            )
            return

        mod_blocked, mod_reason = is_moderation_blocked_url(
            canonical_url,
            str(response.meta.get("anchor_text") or ""),
        )
        if mod_blocked or "moderation_blocked" in response.flags:
            effective_reason = mod_reason or "url_blocked"
            logger.info("Skipping moderation-blocked URL: %s (%s)", canonical_url, effective_reason)
            yield self._emit_skipped(
                doc_id=doc_id,
                canonical_url=canonical_url,
                origin_url=origin_url,
                http_status=None if "moderation_blocked" in response.flags else response.status,
                skip_reason=f"moderation_blocked:{effective_reason}",
            )
            return

        if not response.meta.get("playwright_retried") and not response.meta.get(
            "playwright_fallback_to_http"
        ):
            self.pages_crawled += 1
            if subdomain:
                self._subdomain_page_counts[subdomain] = (
                    self._subdomain_page_counts.get(subdomain, 0) + 1
                )
        etag = _decode_header(response.headers, "ETag", max_len=255)
        last_modified = _decode_header(response.headers, "Last-Modified", max_len=255)
        known = self.known_urls.get(canonical_url)

        if is_crawler_trap(canonical_url):
            logger.info("Skipping crawler trap URL after redirect: %s", canonical_url)
            yield self._emit_skipped(
                doc_id=doc_id,
                canonical_url=canonical_url,
                origin_url=origin_url,
                http_status=response.status,
                etag=etag,
                last_modified=last_modified,
                skip_reason="crawler_trap",
            )
            return

        if response.status == 304:
            yield self._emit(
                CrawlStatusEvent(
                    doc_id=doc_id,
                    canonical_url=canonical_url,
                    http_status=304,
                    etag=etag or (known.etag if known else None),
                    last_modified=last_modified or (known.last_modified if known else None),
                    event_type="not_modified",
                    origin_url=origin_url,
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
                    origin_url=origin_url,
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
                    origin_url=origin_url,
                )
            )
            return

        if response.status < 200 or response.status >= 300:
            logger.info("Ignoring non-2xx HTTP %s for %s", response.status, canonical_url)
            yield self._emit_skipped(
                doc_id=doc_id,
                canonical_url=canonical_url,
                origin_url=origin_url,
                http_status=response.status,
                etag=etag,
                last_modified=last_modified,
                skip_reason=f"non_2xx_http_{response.status}",
            )
            return

        content_type = _decode_header(response.headers, "Content-Type")
        content_disposition = _decode_header(response.headers, "Content-Disposition")
        doc_type = detect_doc_type(
            canonical_url,
            content_type=content_type,
            content_disposition=content_disposition,
        )
        if doc_type is None:
            yield self._emit_skipped(
                doc_id=doc_id,
                canonical_url=canonical_url,
                origin_url=origin_url,
                http_status=response.status,
                etag=etag,
                last_modified=last_modified,
                skip_reason="unsupported_doc_type",
            )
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
                yield self._emit_skipped(
                    doc_id=doc_id,
                    canonical_url=canonical_url,
                    origin_url=origin_url,
                    http_status=response.status,
                    etag=etag,
                    last_modified=last_modified,
                    skip_reason="oversized_attachment",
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
                    origin_url=origin_url,
                )
            )
            return

        if _is_undefined_url(canonical_url) or _is_undefined_url(origin_url):
            logger.info("Dropping /undefined URL: %s", canonical_url)
            yield self._emit_skipped(
                doc_id=doc_id,
                canonical_url=canonical_url,
                origin_url=origin_url,
                http_status=response.status,
                etag=etag,
                last_modified=last_modified,
                skip_reason="undefined_url",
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
            origin_url=origin_url,
            external_outlinks=extracted.external_outlinks,
        )

        is_spa_domain = subdomain in self.spa_domains
        is_thin_static = len(extracted.content_raw.strip()) < PLAYWRIGHT_FALLBACK_MIN_CHARS
        already_rendered = bool(
            response.meta.get("playwright")
            or response.meta.get("playwright_retried")
            or response.meta.get("playwright_fallback_to_http")
        )
        if self.enable_playwright and is_spa_domain and is_thin_static and not already_rendered:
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
                    "origin_url": origin_url,
                },
            )
            if retry_req is not None:
                yield retry_req
                return

        if _is_soft_404(extracted.title_raw, extracted.content_raw):
            logger.info("Dropping soft-404 page: %s (title=%r)", canonical_url, extracted.title_raw)
            yield self._emit_skipped(
                doc_id=doc_id,
                canonical_url=canonical_url,
                origin_url=origin_url,
                http_status=response.status,
                etag=etag,
                last_modified=last_modified,
                skip_reason="soft_404",
            )
            return

        if len(extracted.content_raw.strip()) < _MIN_EXTRACTED_CONTENT_CHARS:
            logger.info(
                "Dropping thin/empty HTML page (%d chars): %s",
                len(extracted.content_raw.strip()),
                canonical_url,
            )
            yield self._emit_skipped(
                doc_id=doc_id,
                canonical_url=canonical_url,
                origin_url=origin_url,
                http_status=response.status,
                etag=etag,
                last_modified=last_modified,
                skip_reason="thin_content",
            )
            if is_hub_url(canonical_url) and self.crawler_settings.max_depth != 0:
                for child_req in self._yield_child_links(extracted.links):
                    yield child_req
            return

        yield self._emit(payload)
        if self.crawler_settings.max_depth != 0:
            for child_req in self._yield_child_links(extracted.links):
                yield child_req

    def handle_error(self, failure: Failure) -> Any:
        request = getattr(failure, "request", None)
        if failure.check(IgnoreRequest):
            if request is None:
                return
            if request.meta.get("is_robotstxt_request") or urlsplit(request.url).path == "/robots.txt":
                return
            err_text = str(failure.value).lower()
            if "robots" in err_text:
                skip_reason = "robots_txt"
            elif "off-scope" in err_text:
                skip_reason = "off_scope_redirect"
            else:
                skip_reason = "ignore_request"
            canonical_url = canonicalize_url(request.url)
            origin_url = _resolve_request_origin_url(request, canonical_url)
            yield self._emit_skipped(
                doc_id=compute_doc_id(canonical_url),
                canonical_url=canonical_url,
                origin_url=origin_url,
                skip_reason=skip_reason,
            )
            return

        if request is None:
            return

        if failure.check(DownloadCancelledError) and "download max size" in str(failure.value).lower():
            logger.info("Skipped oversized download: %s", request.url)
            return

        if (
            self.allow_insecure_ssl_fallback_hust
            and not request.meta.get("ssl_fallback_retried")
            and is_allowed_hust_url(request.url)
            and is_ssl_certificate_error(failure)
        ):
            host = extract_subdomain(request.url)
            if host:
                self._auto_insecure_domains.add(host)
                context_factory = self._resolve_context_factory()
                if context_factory is not None and hasattr(
                    context_factory, "add_insecure_domain"
                ):
                    context_factory.add_insecure_domain(host)
                logger.warning(
                    "TLS verification failed for HUST host %s (%s); retrying once with controlled insecure SSL fallback",
                    host,
                    failure.value,
                )
                retry_meta = dict(request.meta)
                retry_meta["ssl_fallback_retried"] = True
                retry_meta["handle_httpstatus_list"] = list(_ALLOWED_HTTP_STATUS_CODES)
                retry_meta.pop("handle_httpstatus_all", None)
                if retry_meta.get("playwright"):
                    retry_meta["playwright_context"] = "insecure"
                    ctx_kwargs = dict(retry_meta.get("playwright_context_kwargs") or {})
                    ctx_kwargs["ignore_https_errors"] = True
                    retry_meta["playwright_context_kwargs"] = ctx_kwargs
                yield request.replace(
                    callback=request.callback or self.parse,
                    errback=request.errback or self.handle_error,
                    dont_filter=True,
                    meta=retry_meta,
                )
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
        origin_url = _resolve_request_origin_url(request, canonical_url)
        doc_id = compute_doc_id(canonical_url)
        yield self._emit(
            CrawlStatusEvent(
                doc_id=doc_id,
                canonical_url=canonical_url,
                http_status=None,
                etag=None,
                last_modified=None,
                event_type="transient_failure",
                origin_url=origin_url,
            )
        )


class HustScopeDownloaderMiddleware:
    """Enforce URL domain scope before any HTTP request (including redirects) is sent."""

    def __init__(self, crawler: Crawler | None = None) -> None:
        self._crawler = crawler

    @classmethod
    def from_crawler(cls, crawler: Crawler) -> Self:
        return cls(crawler)

    def process_request(self, request: Request) -> Response | None:
        spider = self._crawler.spider if self._crawler is not None else None
        scope_fn = getattr(spider, "is_url_in_scope", None)
        if callable(scope_fn) and not scope_fn(request.url):
            # Return synthetic empty response so Scrapy sends zero network traffic
            # and routes directly to HustSpider.parse() to emit skipped(off_scope_redirect).
            return Response(url=request.url, status=204, body=b"", request=request)
        if not request.meta.get("is_robotstxt_request") and urlsplit(request.url).path != "/robots.txt":
            blocked, _ = is_moderation_blocked_url(
                request.url,
                str(request.meta.get("anchor_text") or ""),
            )
            if blocked:
                return Response(
                    url=request.url,
                    status=204,
                    body=b"",
                    request=request,
                    flags=["moderation_blocked"],
                )
        return None


def build_scrapy_settings(
    settings: CrawlerSettings,
    *,
    enable_playwright: bool = True,
    log_level: str = "WARNING",
) -> dict[str, Any]:
    """Build Scrapy settings dictionary honoring CrawlerSettings."""
    global_concurrent = max(
        1,
        int(
            getattr(
                settings,
                "global_concurrent_requests",
                32 if settings.concurrent_requests == 8 else settings.concurrent_requests,
            )
        ),
    )
    per_domain_concurrent = max(
        1,
        int(getattr(settings, "per_domain_concurrent_requests", 3)),
    )
    allow_ssl_fallback = bool(
        getattr(settings, "allow_insecure_ssl_fallback_hust", True)
    )
    autothrottle_start_delay = max(0.25, float(settings.download_delay))

    scrapy_settings: dict[str, Any] = {
        "BOT_NAME": "hust_crawler",
        "USER_AGENT": "HUSTSearchBot/1.0 (+https://hust.edu.vn)",
        "ROBOTSTXT_OBEY": True,
        "DEPTH_LIMIT": settings.max_depth,
        "DOWNLOAD_DELAY": settings.download_delay,
        "CONCURRENT_REQUESTS": global_concurrent,
        "CONCURRENT_REQUESTS_PER_DOMAIN": per_domain_concurrent,
        "AUTOTHROTTLE_ENABLED": True,
        "AUTOTHROTTLE_START_DELAY": autothrottle_start_delay,
        "AUTOTHROTTLE_MAX_DELAY": 10.0,
        "AUTOTHROTTLE_TARGET_CONCURRENCY": float(per_domain_concurrent),
        "DOWNLOAD_TIMEOUT": 15,
        "RETRY_TIMES": 1,
        "HTTPERROR_ALLOWED_CODES": list(_ALLOWED_HTTP_STATUS_CODES),
        "REDIRECT_ENABLED": True,
        "COOKIES_ENABLED": False,
        "TELNETCONSOLE_ENABLED": False,
        "LOG_LEVEL": log_level,
        "TWISTED_REACTOR": "twisted.internet.asyncioreactor.AsyncioSelectorReactor",
        "SCHEDULER_PRIORITY_QUEUE": "scrapy.pqueues.DownloaderAwarePriorityQueue",
        "REQUEST_FINGERPRINTER_CLASS": "crawler_nlp.spider.HustRequestFingerprinter",
        "DOWNLOADER_CLIENTCONTEXTFACTORY": "crawler_nlp.spider.HustClientContextFactory",
        "DOWNLOADER_MIDDLEWARES": {
            "crawler_nlp.spider.HustScopeDownloaderMiddleware": 40,
        },
        "ALLOW_INSECURE_SSL_DOMAINS": list(settings.allow_insecure_ssl_domains),
        "ALLOW_INSECURE_SSL_FALLBACK_HUST": allow_ssl_fallback,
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
        scrapy_settings["PLAYWRIGHT_MAX_CONTEXTS"] = 1
        scrapy_settings["PLAYWRIGHT_MAX_PAGES_PER_CONTEXT"] = 2
        scrapy_settings["PLAYWRIGHT_LAUNCH_OPTIONS"] = {
            "headless": True,
            "args": ["--disable-dev-shm-usage", "--no-sandbox"],
        }
        scrapy_settings["PLAYWRIGHT_DEFAULT_NAVIGATION_TIMEOUT"] = 18000
        scrapy_settings["PLAYWRIGHT_ABORT_REQUEST"] = (
            "crawler_nlp.spider.should_abort_playwright_request"
        )

    return scrapy_settings


def _execute_spider_in_process(
    settings: CrawlerSettings,
    *,
    seeds: Sequence[str] | None = None,
    known_urls: Mapping[str, KnownUrlState | Mapping[str, Any]] | None = None,
    allow_hosts: Sequence[str] | None = None,
    enable_playwright: bool = True,
    jsonl_output_path: Path | None = None,
    attachment_spool_dir: Path | None = None,
) -> tuple[list[CrawlItem], int, int]:
    """Run Scrapy CrawlerProcess once inside the current process (single-reactor safe)."""
    scrapy_settings = build_scrapy_settings(settings, enable_playwright=enable_playwright)
    process = CrawlerProcess(scrapy_settings, install_root_handler=False)
    crawler = process.create_crawler(HustSpider)

    collected: list[CrawlItem] = []
    items_count = 0

    with ExitStack() as stack:
        if jsonl_output_path is not None:
            jsonl_path = Path(jsonl_output_path)
            jsonl_path.parent.mkdir(parents=True, exist_ok=True)
            spool_dir = (
                Path(attachment_spool_dir)
                if attachment_spool_dir is not None
                else jsonl_path.parent / "spool"
            )
            spool_dir.mkdir(parents=True, exist_ok=True)
            jsonl_fh = stack.enter_context(jsonl_path.open("w", encoding="utf-8"))

            def _on_item_scraped(item: Any, response: Any, spider: scrapy.Spider) -> None:
                nonlocal items_count
                record = _serialize_spooled_record(item, spool_dir)
                jsonl_fh.write(json.dumps(record, ensure_ascii=False) + "\n")
                jsonl_fh.flush()
                items_count += 1

            collect_in_memory = False
        else:
            def _on_item_scraped(item: Any, response: Any, spider: scrapy.Spider) -> None:
                nonlocal items_count
                collected.append(item)
                items_count += 1

            collect_in_memory = True

        crawler.signals.connect(_on_item_scraped, signal=signals.item_scraped)
        process.crawl(
            crawler,
            settings=settings,
            seeds=seeds,
            known_urls=known_urls,
            allow_hosts=allow_hosts,
            enable_playwright=enable_playwright,
            collect_in_memory=collect_in_memory,
        )
        process.start()

    spider = cast("HustSpider | None", crawler.spider)
    pages_crawled = spider.pages_crawled if spider is not None else (
        items_count if jsonl_output_path is not None else len(collected)
    )
    if jsonl_output_path is None and not collected and spider is not None and spider.collected_items:
        collected.extend(spider.collected_items)
        items_count = len(collected)
    return collected, pages_crawled, items_count


def run_spider_stream(
    settings: CrawlerSettings,
    *,
    output_dir: Path,
    seeds: Sequence[str] | None = None,
    known_urls: Mapping[str, KnownUrlState | Mapping[str, Any]] | None = None,
    allow_hosts: Sequence[str] | None = None,
    enable_playwright: bool = True,
    timeout_seconds: float | None = None,
) -> SpiderStreamResult:
    """Execute a crawl cycle in a subprocess streaming JSONL and disk-spooled attachments."""
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    jsonl_path = out_dir / "items.jsonl"
    spool_dir = out_dir / "spool"
    spool_dir.mkdir(parents=True, exist_ok=True)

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

    with tempfile.TemporaryDirectory(prefix="hust_spider_ipc_") as ipc_dir:
        ipc_path = Path(ipc_dir)
        in_path = ipc_path / "input.json"
        meta_path = ipc_path / "meta.json"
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
                "--worker-jsonl",
                str(jsonl_path),
                "--spool-dir",
                str(spool_dir),
                "--worker-output",
                str(meta_path),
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

        meta_data = json.loads(meta_path.read_text(encoding="utf-8"))
        return SpiderStreamResult(
            jsonl_path=jsonl_path,
            spool_dir=spool_dir,
            pages_crawled=int(meta_data.get("pages_crawled", 0)),
            items_count=int(meta_data.get("items_count", 0)),
        )


def run_spider_collect(
    settings: CrawlerSettings,
    *,
    seeds: Sequence[str] | None = None,
    known_urls: Mapping[str, KnownUrlState | Mapping[str, Any]] | None = None,
    allow_hosts: Sequence[str] | None = None,
    enable_playwright: bool = True,
    timeout_seconds: float | None = None,
) -> tuple[list[CrawlItem], int]:
    """Execute a crawl cycle via streaming + disk spool and materialize items for callers."""
    with tempfile.TemporaryDirectory(prefix="hust_spider_") as tmp_dir:
        stream_result = run_spider_stream(
            settings,
            output_dir=Path(tmp_dir),
            seeds=seeds,
            known_urls=known_urls,
            allow_hosts=allow_hosts,
            enable_playwright=enable_playwright,
            timeout_seconds=timeout_seconds,
        )
        items = list(
            iter_spooled_items(
                stream_result.jsonl_path,
                load_attachment_bytes=True,
            )
        )
        return cast("list[CrawlItem]", items), stream_result.pages_crawled


def _worker_cli(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="HUST Scrapy worker subprocess")
    parser.add_argument("--worker-input", type=Path, required=True)
    parser.add_argument("--worker-output", type=Path, required=False, default=None)
    parser.add_argument("--worker-jsonl", type=Path, required=False, default=None)
    parser.add_argument("--spool-dir", type=Path, required=False, default=None)
    args = parser.parse_args(argv)

    if args.worker_output is None and args.worker_jsonl is None:
        parser.error("Either --worker-output or --worker-jsonl must be provided.")

    raw_input = json.loads(args.worker_input.read_text(encoding="utf-8"))
    settings = CrawlerSettings.from_dict(raw_input["settings"])
    seeds = raw_input.get("seeds")
    known_urls = raw_input.get("known_urls")
    allow_hosts = raw_input.get("allow_hosts")
    enable_playwright = bool(raw_input.get("enable_playwright", True))

    if args.worker_jsonl is not None:
        _, pages_crawled, items_count = _execute_spider_in_process(
            settings,
            seeds=seeds,
            known_urls=known_urls,
            allow_hosts=allow_hosts,
            enable_playwright=enable_playwright,
            jsonl_output_path=args.worker_jsonl,
            attachment_spool_dir=args.spool_dir,
        )
        if args.worker_output is not None:
            args.worker_output.parent.mkdir(parents=True, exist_ok=True)
            args.worker_output.write_text(
                json.dumps(
                    {
                        "pages_crawled": pages_crawled,
                        "items_count": items_count,
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
        return 0

    items, pages_crawled, _ = _execute_spider_in_process(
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
    assert args.worker_output is not None
    args.worker_output.parent.mkdir(parents=True, exist_ok=True)
    args.worker_output.write_text(
        json.dumps(output_payload, ensure_ascii=False),
        encoding="utf-8",
    )
    return 0


if __name__ == "__main__":
    sys.exit(_worker_cli())
