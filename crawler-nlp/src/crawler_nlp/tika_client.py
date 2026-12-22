from __future__ import annotations

import posixpath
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


def resolve_attachment_title(
    dc_title: str | None,
    anchor_text: str | None,
    filename_or_url: str,
) -> str:
    """Resolve attachment title in strict priority: dc:title -> anchor_text -> cleaned filename."""
    for candidate in (dc_title, anchor_text):
        if isinstance(candidate, str):
            normalized = normalize_inline_text(candidate)
            if normalized:
                return normalized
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
        return TikaRawResult(
            text=_extract_tika_text(first),
            n_pages=_parse_tika_int(first.get("xmpTPg:NPages")),
            dc_title=_parse_tika_str(first.get("dc:title")),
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
