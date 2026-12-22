from __future__ import annotations

import posixpath
import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote

import httpx

from crawler_nlp.link_processing import normalize_inline_text
from crawler_nlp.url_utils import (
    DOCUMENT_EXTENSIONS,
    clean_filename_to_title,
    compute_content_hash,
    extract_filename,
)

SUPPORTED_ATTACHMENT_TYPES: frozenset[str] = DOCUMENT_EXTENSIONS
DEFAULT_MAX_ATTACHMENT_BYTES: int = 30 * 1024 * 1024  # 30 MB

_CREATED_DATE_KEYS: tuple[str, ...] = (
    "dcterms:created",
    "Creation-Date",
    "meta:creation-date",
)

_MIN_SCANNED_CHARS = 100
_MIN_MULTIPAGE_SCAN_PAGES = 3
_MIN_CHARS_PER_PAGE = 50


class TikaExtractionError(Exception):
    """Raised when Apache Tika fails to extract content from a document."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True, slots=True)
class TikaRawResult:
    text: str
    n_pages: int | None
    dc_title: str | None
    published_at: datetime | None
    metadata: dict[str, Any]


@dataclass(frozen=True, slots=True)
class TikaExtractedDocument:
    doc_type: str
    title_raw: str
    content_raw: str
    content_hash: str
    is_scanned: bool
    n_pages: int | None
    published_at: datetime | None


def _build_content_disposition(filename: str) -> str | None:
    cleaned = (extract_filename(filename) or "").replace("\r", "").replace("\n", "").replace('"', "")
    if not cleaned:
        return None

    try:
        cleaned.encode("ascii")
        return f'attachment; filename="{cleaned}"'
    except UnicodeEncodeError:
        ascii_fallback = (
            unicodedata.normalize(
                "NFKD",
                cleaned.replace("đ", "d").replace("Đ", "D"),
            )
            .encode("ascii", "ignore")
            .decode("ascii")
            .strip()
        )
        if not ascii_fallback or ascii_fallback.startswith("."):
            ext = posixpath.splitext(cleaned)[1]
            ascii_fallback = f"attachment{ext}" if ext else "attachment"
        encoded_utf8 = quote(cleaned, safe="")
        return f'attachment; filename="{ascii_fallback}"; filename*=UTF-8\'\'{encoded_utf8}'


_TITLE_METADATA_KEYS: tuple[str, ...] = (
    "dc:title",
    "title",
    "pdf:docinfo:title",
)

_GENERIC_ANCHOR_EXACT: frozenset[str] = frozenset(
    {
        "tại đây",
        "xem tại đây",
        "xem chi tiết",
        "chi tiết",
        "download",
        "tải về",
        "tải xuống",
        "link",
        "click here",
        "here",
        "xem thêm",
        "file đính kèm",
    }
)
_GENERIC_ANCHOR_SUFFIX_RE = re.compile(
    r"(?:xem\s+tại\s+đây|tại\s+đây)[\s.!?:;…]*$",
    re.IGNORECASE,
)
_ADMIN_HEADER_EXACT: frozenset[str] = frozenset(
    {
        "bộ giáo dục và đào tạo",
        "cộng hòa xã hội chủ nghĩa việt nam",
        "cộng hoà xã hội chủ nghĩa việt nam",
        "độc lập tự do hạnh phúc",
        "đại học bách khoa hà nội",
        "trường đại học bách khoa hà nội",
    }
)
_ADMIN_HEADER_PREFIX_RE = re.compile(
    r"^(?:số\s*[:/]|hà\s+nội\s*,?\s*ngày|ha\s+noi\s*,?\s*ngay|ngày\s+\d+\s+tháng\s+\d+\s+năm\s+\d+)",
    re.IGNORECASE,
)
_ADMIN_TITLE_LABELS: frozenset[str] = frozenset(
    {
        "thông báo",
        "quyết định",
        "kế hoạch",
        "hướng dẫn",
        "quy chế",
        "quy định",
        "công văn",
    }
)
_GENERIC_TITLE_VALUES: frozenset[str] = frozenset(
    {
        "untitled",
        "document",
        "document1",
        "microsoft word",
        "microsoft excel",
        "microsoft powerpoint",
        "powerpoint presentation",
        "presentation",
        "presentation1",
        "slide",
        "slide 1",
        "new document",
        "new presentation",
        "workbook",
        "book1",
        "sheet1",
        "none",
        "null",
        "no title",
        "default",
    }
)
_GENERIC_TITLE_RE = re.compile(
    r"^(?:"
    r"microsoft\s+(?:word|excel|powerpoint)(?:\s*[-–—:].*)?|"
    r"(?:slide|page|sheet|book|document|presentation|untitled)\s*#?\d+|"
    r"(?:tmp|temp)[_\-]?[a-z0-9._-]*|"
    r"~\$.*|"
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}(?:\.[a-z0-9]{1,5})?|"
    r"[0-9a-f]{16,}(?:\.[a-z0-9]{1,5})?|"
    r"(?:doc|file|scan|img|image|att|attachment)[_\-]?\d+(?:\.[a-z0-9]{1,5})?"
    r")$",
    re.IGNORECASE,
)


def _is_meaningful_title(text: str | None) -> bool:
    if not text or not isinstance(text, str):
        return False
    normalized = normalize_inline_text(text)
    if not normalized or len(normalized) < 3:
        return False
    if normalized.casefold() in _GENERIC_TITLE_VALUES:
        return False
    if _GENERIC_TITLE_RE.fullmatch(normalized):
        return False
    return True


def _is_generic_anchor_text(text: str | None) -> bool:
    if not text or not isinstance(text, str):
        return True
    normalized = normalize_inline_text(text)
    if not normalized:
        return True
    stripped = normalized.strip(" .!?:;…-–—()[]").casefold()
    if stripped in _GENERIC_ANCHOR_EXACT:
        return True
    if _GENERIC_ANCHOR_SUFFIX_RE.search(normalized):
        return True
    return False


def _is_admin_boilerplate_line(line: str) -> bool:
    lowered = line.casefold()
    if _ADMIN_HEADER_PREFIX_RE.match(lowered):
        return True
    cleaned_alpha = re.sub(r"[\s\-–—_.,:;/\\|*•]+", " ", lowered).strip()
    if cleaned_alpha in _ADMIN_HEADER_EXACT:
        return True
    # Pure punctuation, separators, or page numbers like "1", "- 2 -"
    if not re.search(r"[a-zA-ZÀ-ỹ]", line):
        return True
    return False


def _extract_title_from_tika_text(content_text: str | None) -> str | None:
    if not content_text or not isinstance(content_text, str):
        return None
    meaningful_lines: list[str] = []
    for raw_line in content_text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = normalize_inline_text(raw_line)
        if len(line) < 6:
            continue
        if _is_admin_boilerplate_line(line):
            continue
        if not _is_meaningful_title(line):
            continue
        meaningful_lines.append(line)
        if len(meaningful_lines) >= 2:
            break
    if not meaningful_lines:
        return None
    first = meaningful_lines[0]
    first_key = first.strip(" .!?:;…-–—").casefold()
    if first_key in _ADMIN_TITLE_LABELS and len(meaningful_lines) >= 2:
        label = first.rstrip(" .!?:;…-–—")
        return f"{label}: {meaningful_lines[1]}"[:200]
    return first[:200]


def resolve_attachment_title(
    dc_title: str | None,
    anchor_text: str | None,
    filename_or_url: str,
    *,
    content_text: str | None = None,
) -> str:
    """Resolve attachment title preferring metadata, specific anchor text, Tika heading, then fallback."""
    if _is_meaningful_title(dc_title):
        return normalize_inline_text(str(dc_title))

    normalized_anchor = normalize_inline_text(anchor_text) if isinstance(anchor_text, str) else ""
    if normalized_anchor and not _is_generic_anchor_text(normalized_anchor):
        return normalized_anchor

    heading_from_text = _extract_title_from_tika_text(content_text)
    if heading_from_text:
        return heading_from_text

    if normalized_anchor:
        return normalized_anchor

    return clean_filename_to_title(filename_or_url)


def is_scanned_pdf(text: str, n_pages: int | None) -> bool:
    """Detect Scanned Document when extracted PDF text falls below density thresholds."""
    non_ws_chars = sum(1 for ch in (text or "") if not ch.isspace())
    if non_ws_chars < _MIN_SCANNED_CHARS:
        return True
    if (
        n_pages is not None
        and n_pages >= _MIN_MULTIPAGE_SCAN_PAGES
        and (non_ws_chars / n_pages) < _MIN_CHARS_PER_PAGE
    ):
        return True
    return False


def build_scanned_fallback_content(
    *,
    filename_or_url: str,
    title: str,
    anchor_text: str | None,
) -> str:
    """Build non-empty fallback text from title, anchor text, and filename metadata."""
    raw_filename = extract_filename(filename_or_url) or ""
    cleaned_filename = clean_filename_to_title(filename_or_url)

    parts: list[str] = []
    seen: set[str] = set()
    for candidate in (title, anchor_text or "", cleaned_filename, raw_filename):
        normalized = normalize_inline_text(candidate)
        if not normalized:
            continue
        key = normalized.casefold()
        if key not in seen:
            seen.add(key)
            parts.append(normalized)

    if not parts:
        fallback = normalize_inline_text(filename_or_url)
        return fallback or "Tài liệu đính kèm"

    return "\n".join(parts)


def _parse_tika_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float):
        return int(value) if value.is_integer() and value >= 0 else None
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None
        try:
            parsed = int(stripped)
        except ValueError:
            return None
        return parsed if parsed >= 0 else None
    if isinstance(value, (list, tuple)):
        for item in value:
            parsed = _parse_tika_int(item)
            if parsed is not None:
                return parsed
        return None
    return None


def _parse_tika_str(value: Any) -> str | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        normalized = normalize_inline_text(value)
        return normalized or None
    if isinstance(value, (list, tuple)):
        for item in value:
            parsed = _parse_tika_str(item)
            if parsed is not None:
                return parsed
        return None
    return None


def _parse_single_iso_utc(raw_value: Any) -> datetime | None:
    if not isinstance(raw_value, str):
        return None
    text = raw_value.strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text)
    except (ValueError, TypeError, OverflowError):
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _parse_tika_datetime(metadata: dict[str, Any]) -> datetime | None:
    for key in _CREATED_DATE_KEYS:
        raw_val = metadata.get(key)
        if raw_val is None:
            continue
        candidates = raw_val if isinstance(raw_val, (list, tuple)) else (raw_val,)
        for item in candidates:
            parsed = _parse_single_iso_utc(item)
            if parsed is not None:
                return parsed
    return None


def _extract_tika_text(metadata: dict[str, Any]) -> str:
    raw = metadata.get("X-TIKA:content")
    if raw is None:
        return ""
    if isinstance(raw, (list, tuple)):
        text = "\n".join(item for item in raw if isinstance(item, str))
    elif isinstance(raw, str):
        text = raw
    else:
        text = str(raw)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return unicodedata.normalize("NFC", text).strip()


class TikaClient:
    """Thin HTTP client for Apache Tika Server /rmeta/text endpoint."""

    def __init__(
        self,
        base_url: str = "http://tika:9998",
        timeout_seconds: float = 30.0,
        client: httpx.Client | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self._owns_client = client is None
        self._client = client or httpx.Client(timeout=timeout_seconds)

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> TikaClient:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def extract(
        self,
        raw_bytes: bytes,
        *,
        filename: str | None = None,
        content_type: str | None = None,
        content_disposition: str | None = None,
    ) -> TikaRawResult:
        """Send raw attachment bytes to PUT /rmeta/text and parse first metadata entry."""
        endpoint = f"{self.base_url}/rmeta/text"
        headers: dict[str, str] = {"Accept": "application/json"}

        if content_type and content_type.strip():
            headers["Content-Type"] = content_type.strip()

        if content_disposition and content_disposition.strip():
            headers["Content-Disposition"] = content_disposition.strip()
        elif filename:
            disp = _build_content_disposition(filename)
            if disp:
                headers["Content-Disposition"] = disp

        try:
            response = self._client.put(endpoint, headers=headers, content=raw_bytes)
        except httpx.TimeoutException as exc:
            raise TikaExtractionError(
                f"Tika extraction timed out calling {endpoint}: {exc}"
            ) from exc
        except httpx.HTTPError as exc:
            raise TikaExtractionError(
                f"Tika HTTP transport error calling {endpoint}: {exc}"
            ) from exc

        if response.status_code >= 400:
            raise TikaExtractionError(
                f"Tika returned HTTP {response.status_code} for {endpoint}",
                status_code=response.status_code,
            )

        try:
            payload = response.json()
        except ValueError as exc:
            raise TikaExtractionError(
                f"Invalid JSON returned by Tika {endpoint}: {exc}"
            ) from exc

        if not isinstance(payload, list) or not payload or not isinstance(payload[0], dict):
            raise TikaExtractionError(
                f"Unexpected Tika /rmeta/text payload from {endpoint}: expected non-empty JSON list"
            )

        first = payload[0]
        resolved_title: str | None = None
        for key in _TITLE_METADATA_KEYS:
            candidate = _parse_tika_str(first.get(key))
            if _is_meaningful_title(candidate):
                resolved_title = candidate
                break
        return TikaRawResult(
            text=_extract_tika_text(first),
            n_pages=_parse_tika_int(first.get("xmpTPg:NPages")),
            dc_title=resolved_title,
            published_at=_parse_tika_datetime(first),
            metadata=first,
        )


def extract_attachment_document(
    client: TikaClient,
    *,
    raw_bytes: bytes,
    doc_type: str,
    url_or_filename: str,
    anchor_text: str | None = None,
    content_type: str | None = None,
) -> TikaExtractedDocument:
    """Extract an attachment document via Tika and apply scanned-PDF detection & fallback."""
    normalized_type = doc_type.strip().lower().lstrip(".")
    if normalized_type not in SUPPORTED_ATTACHMENT_TYPES:
        raise ValueError(f"Unsupported attachment doc_type: {doc_type!r}")

    filename = extract_filename(url_or_filename) or ""
    tika_result = client.extract(
        raw_bytes,
        filename=filename or None,
        content_type=content_type,
    )

    title_raw = resolve_attachment_title(
        tika_result.dc_title,
        anchor_text,
        url_or_filename,
        content_text=tika_result.text,
    )
    if not title_raw:
        title_raw = normalize_inline_text(url_or_filename) or f"Tài liệu {normalized_type.upper()}"

    is_scanned = False
    if normalized_type == "pdf" and is_scanned_pdf(tika_result.text, tika_result.n_pages):
        is_scanned = True
        content_raw = build_scanned_fallback_content(
            filename_or_url=url_or_filename,
            title=title_raw,
            anchor_text=anchor_text,
        )
    else:
        content_raw = tika_result.text.strip()
        if not content_raw:
            content_raw = build_scanned_fallback_content(
                filename_or_url=url_or_filename,
                title=title_raw,
                anchor_text=anchor_text,
            )

    # Hash format matches crawler_nlp.ingest_json.prepare_document.
    content_hash = compute_content_hash(title_raw, content_raw)

    return TikaExtractedDocument(
        doc_type=normalized_type,
        title_raw=title_raw,
        content_raw=content_raw,
        content_hash=content_hash,
        is_scanned=is_scanned,
        n_pages=tika_result.n_pages,
        published_at=tika_result.published_at,
    )
