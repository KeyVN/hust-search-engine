from __future__ import annotations

import hashlib
import posixpath
import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote, unquote, urlsplit

import httpx

SUPPORTED_ATTACHMENT_TYPES: frozenset[str] = frozenset(
    {"pdf", "docx", "doc", "xlsx", "pptx", "txt"}
)
DEFAULT_MAX_ATTACHMENT_BYTES: int = 30 * 1024 * 1024  # 30 MB

_MEDIA_EXTENSIONS: frozenset[str] = frozenset(
    {
        # Images
        "jpg",
        "jpeg",
        "png",
        "gif",
        "webp",
        "svg",
        "bmp",
        "ico",
        "tiff",
        "tif",
        "avif",
        "heic",
        "heif",
        # Video
        "mp4",
        "avi",
        "mov",
        "wmv",
        "flv",
        "mkv",
        "webm",
        "m4v",
        "mpeg",
        "mpg",
        "3gp",
        # Audio
        "mp3",
        "wav",
        "ogg",
        "aac",
        "flac",
        "m4a",
        "wma",
        "opus",
        "mid",
        "midi",
    }
)

_UNSUPPORTED_ASSET_EXTENSIONS: frozenset[str] = frozenset(
    {
        "css",
        "js",
        "mjs",
        "map",
        "woff",
        "woff2",
        "ttf",
        "otf",
        "eot",
        "zip",
        "rar",
        "7z",
        "tar",
        "gz",
        "bz2",
        "xz",
        "exe",
        "msi",
        "dmg",
        "apk",
        "iso",
        "bin",
    }
)

_MIME_TO_DOC_TYPE: dict[str, str] = {
    "application/pdf": "pdf",
    "application/x-pdf": "pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
    "application/msword": "doc",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "xlsx",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": "pptx",
    "text/plain": "txt",
}

_UNSUPPORTED_MIME_TYPES: frozenset[str] = frozenset(
    {
        "text/html",
        "application/xhtml+xml",
        "text/css",
        "text/javascript",
        "application/javascript",
        "application/x-javascript",
        "application/zip",
        "application/x-zip-compressed",
        "application/x-rar-compressed",
        "application/vnd.rar",
        "application/x-7z-compressed",
        "application/x-tar",
        "application/gzip",
        "application/x-msdownload",
    }
)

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


def _normalize_inline_text(value: str) -> str:
    collapsed = re.sub(r"\s+", " ", value).strip()
    return unicodedata.normalize("NFC", collapsed)


def _normalize_mime_type(content_type: str | None) -> str:
    if not content_type:
        return ""
    return content_type.split(";", 1)[0].strip().lower()


def _extract_filename(url_or_filename: str) -> str:
    raw = (url_or_filename or "").strip()
    if not raw:
        return ""

    # Guard against Windows drive letters like "C:\..." being misread as URL schemes.
    if "://" in raw or raw.startswith("//"):
        path = urlsplit(raw).path
    else:
        path = raw

    decoded = unquote(path).replace("\\", "/").rstrip("/")
    if not decoded:
        return ""
    return decoded.rsplit("/", 1)[-1].strip()


def _extract_extension(url_or_filename: str) -> str:
    filename = _extract_filename(url_or_filename)
    if not filename:
        return ""
    _, ext = posixpath.splitext(filename)
    return ext.lstrip(".").lower()


def _parse_content_disposition_filename(content_disposition: str | None) -> str | None:
    if not content_disposition:
        return None

    rfc5987 = re.search(
        r"filename\*\s*=\s*(?:UTF-8|utf-8)''([^;]+)",
        content_disposition,
    )
    if rfc5987:
        decoded = unquote(rfc5987.group(1).strip().strip('"'))
        return _extract_filename(decoded) or None

    quoted = re.search(r'filename\s*=\s*"([^"]+)"', content_disposition, flags=re.IGNORECASE)
    if quoted:
        return _extract_filename(quoted.group(1)) or None

    bare = re.search(r"filename\s*=\s*([^;\s]+)", content_disposition, flags=re.IGNORECASE)
    if bare:
        return _extract_filename(bare.group(1)) or None

    return None


def _build_content_disposition(filename: str) -> str | None:
    cleaned = _extract_filename(filename).replace("\r", "").replace("\n", "").replace('"', "")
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


def detect_attachment_type(
    url: str,
    *,
    content_type: str | None = None,
    content_disposition: str | None = None,
) -> str | None:
    """Detect supported attachment doc_type ('pdf'|'docx'|'doc'|'xlsx'|'pptx'|'txt') or None."""
    mime = _normalize_mime_type(content_type)
    if mime:
        if mime.startswith(("image/", "video/", "audio/", "font/")) or mime in _UNSUPPORTED_MIME_TYPES:
            return None
        if mime in _MIME_TO_DOC_TYPE:
            return _MIME_TO_DOC_TYPE[mime]

    disp_filename = _parse_content_disposition_filename(content_disposition)
    if disp_filename:
        disp_ext = _extract_extension(disp_filename)
        if disp_ext in SUPPORTED_ATTACHMENT_TYPES:
            return disp_ext
        if disp_ext in _MEDIA_EXTENSIONS or disp_ext in _UNSUPPORTED_ASSET_EXTENSIONS:
            return None

    url_ext = _extract_extension(url)
    if url_ext in SUPPORTED_ATTACHMENT_TYPES:
        return url_ext
    return None


def should_skip_attachment(
    url: str,
    *,
    content_length: int | None = None,
    content_type: str | None = None,
    max_bytes: int = DEFAULT_MAX_ATTACHMENT_BYTES,
) -> tuple[bool, str | None]:
    """Return (True, reason) for media/unsupported assets or oversized files, else (False, None)."""
    if max_bytes <= 0:
        raise ValueError(f"max_bytes must be positive, got {max_bytes}")

    mime = _normalize_mime_type(content_type)
    if mime:
        if mime.startswith(("image/", "video/", "audio/")):
            return True, f"media content-type: {mime}"
        if mime.startswith("font/") or mime in _UNSUPPORTED_MIME_TYPES:
            return True, f"unsupported content-type: {mime}"

    ext = _extract_extension(url)
    if ext in _MEDIA_EXTENSIONS:
        return True, f"media extension: .{ext}"
    if ext in _UNSUPPORTED_ASSET_EXTENSIONS:
        return True, f"unsupported extension: .{ext}"

    if content_length is not None and content_length > max_bytes:
        return True, f"content_length {content_length} exceeds max_bytes {max_bytes}"

    return False, None


def clean_filename_to_title(url_or_filename: str) -> str:
    """Decode URL/path, drop directory and extension, and normalize '-'/'_' to spaces."""
    filename = _extract_filename(url_or_filename)
    if not filename:
        return ""
    stem, _ = posixpath.splitext(filename)
    spaced = re.sub(r"[-_]+", " ", stem)
    return _normalize_inline_text(spaced)


def resolve_attachment_title(
    dc_title: str | None,
    anchor_text: str | None,
    filename_or_url: str,
) -> str:
    """Resolve attachment title in strict priority: dc:title -> anchor_text -> cleaned filename."""
    for candidate in (dc_title, anchor_text):
        if isinstance(candidate, str):
            normalized = _normalize_inline_text(candidate)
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
    raw_filename = _extract_filename(filename_or_url)
    cleaned_filename = clean_filename_to_title(filename_or_url)

    parts: list[str] = []
    seen: set[str] = set()
    for candidate in (title, anchor_text or "", cleaned_filename, raw_filename):
        normalized = _normalize_inline_text(candidate)
        if not normalized:
            continue
        key = normalized.casefold()
        if key not in seen:
            seen.add(key)
            parts.append(normalized)

    if not parts:
        fallback = _normalize_inline_text(filename_or_url)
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
        normalized = _normalize_inline_text(value)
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

    filename = _extract_filename(url_or_filename)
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
        title_raw = _normalize_inline_text(url_or_filename) or f"Tài liệu {normalized_type.upper()}"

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
    content_hash = hashlib.sha256(
        f"{title_raw}\n{content_raw}".encode("utf-8")
    ).hexdigest()

    return TikaExtractedDocument(
        doc_type=normalized_type,
        title_raw=title_raw,
        content_raw=content_raw,
        content_hash=content_hash,
        is_scanned=is_scanned,
        n_pages=tika_result.n_pages,
        published_at=tika_result.published_at,
    )
