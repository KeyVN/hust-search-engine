from __future__ import annotations

import hashlib
import re
import unicodedata
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit

HASH_ROUTED_SPA_HOSTS: frozenset[str] = frozenset({"sv-ctt.hust.edu.vn"})
_TRACKING_EXACT_PARAMS: frozenset[str] = frozenset({"fbclid", "gclid"})

DOCUMENT_EXTENSIONS: frozenset[str] = frozenset({"pdf", "docx", "doc", "xlsx", "pptx", "txt"})
MEDIA_EXTENSIONS: frozenset[str] = frozenset(
    {
        # Images
        "jpg",
        "jpeg",
        "png",
        "gif",
        "webp",
        "svg",
        "ico",
        "bmp",
        "tiff",
        "tif",
        "avif",
        "heic",
        # Video
        "mp4",
        "webm",
        "avi",
        "mov",
        "mkv",
        "flv",
        "wmv",
        "m4v",
        # Audio
        "mp3",
        "wav",
        "ogg",
        "aac",
        "flac",
        "m4a",
        "wma",
        # Fonts
        "woff",
        "woff2",
        "ttf",
        "otf",
        "eot",
        # Static CSS/JS
        "css",
        "js",
        "mjs",
        "cjs",
        "map",
        # Archives
        "zip",
        "rar",
        "7z",
        "tar",
        "gz",
        "bz2",
        "xz",
        "tgz",
    }
)

_OOXML_EXTENSIONS: frozenset[str] = frozenset({"docx", "xlsx", "pptx"})
_HTML_MIME_TYPES: frozenset[str] = frozenset({"text/html", "application/xhtml+xml"})
_MIME_TO_DOC_TYPE: dict[str, str] = {
    "application/pdf": "pdf",
    "application/x-pdf": "pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
    "application/msword": "doc",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "xlsx",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": "pptx",
    "text/plain": "txt",
}
_BINARY_FALLBACK_MIME_TYPES: frozenset[str] = frozenset(
    {
        "application/octet-stream",
        "binary/octet-stream",
        "application/x-download",
        "application/force-download",
    }
)
_MEDIA_MIME_PREFIXES: tuple[str, ...] = ("image/", "video/", "audio/", "font/")
_STATIC_OR_ARCHIVE_MIME_TYPES: frozenset[str] = frozenset(
    {
        "text/css",
        "text/javascript",
        "application/javascript",
        "application/x-javascript",
        "application/ecmascript",
        "application/vnd.ms-fontobject",
        "application/x-font-ttf",
        "application/x-font-woff",
        "application/font-woff",
        "application/font-woff2",
        "application/x-rar-compressed",
        "application/vnd.rar",
        "application/x-7z-compressed",
        "application/gzip",
        "application/x-gzip",
        "application/x-tar",
        "application/x-bzip2",
    }
)
_FILENAME_STAR_RE = re.compile(r"filename\*\s*=\s*([^']*)''([^;]+)", re.IGNORECASE)
_FILENAME_RE = re.compile(r'filename\s*=\s*(?:"([^"]+)"|([^;\s]+))', re.IGNORECASE)
_HTML_LIKE_EXTENSIONS: frozenset[str] = frozenset(
    {"html", "htm", "xhtml", "php", "asp", "aspx", "jsp", "shtml"}
)


def _is_tracking_param(key: str) -> bool:
    lowered = key.lower()
    return lowered.startswith("utm_") or lowered in _TRACKING_EXACT_PARAMS


def canonicalize_url(raw_url: str) -> str:
    """Normalize URL according to HUST Search Engine spec.

    - Lowercase scheme and hostname, drop default ports (:80 / :443).
    - Strip #fragment (except hash-routed SPA paths #/... on known SPA hosts).
    - Drop tracking query parameters (utm_*, fbclid, gclid) and sort remaining params.
    - Normalize trailing slash (strip on non-root paths; keep '/' for root path).
    """
    cleaned = raw_url.strip()
    parts = urlsplit(cleaned)

    scheme = parts.scheme.lower()
    hostname = (parts.hostname or "").lower()
    port = parts.port

    if not hostname:
        netloc = parts.netloc.lower()
    elif (scheme == "http" and port == 80) or (scheme == "https" and port == 443) or port is None:
        netloc = hostname
    else:
        netloc = f"{hostname}:{port}"

    path = parts.path or "/"
    if len(path) > 1:
        path = path.rstrip("/")
        if not path:
            path = "/"

    filtered_params = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if not _is_tracking_param(k)
    ]
    filtered_params.sort(key=lambda item: (item[0], item[1]))
    query = urlencode(filtered_params, doseq=True)

    fragment = ""
    if hostname in HASH_ROUTED_SPA_HOSTS and parts.fragment.startswith("/"):
        frag_path, sep, frag_query = parts.fragment.partition("?")
        if sep:
            frag_params = [
                (k, v)
                for k, v in parse_qsl(frag_query, keep_blank_values=True)
                if not _is_tracking_param(k)
            ]
            frag_params.sort(key=lambda item: (item[0], item[1]))
            clean_frag_query = urlencode(frag_params, doseq=True)
            fragment = f"{frag_path}?{clean_frag_query}" if clean_frag_query else frag_path
        else:
            fragment = frag_path

    return urlunsplit((scheme, netloc, path, query, fragment))


def compute_doc_id(canonical_url: str) -> str:
    """Compute 64-char hex SHA-256 doc_id from a canonical URL."""
    return hashlib.sha256(canonical_url.encode("utf-8")).hexdigest()


def extract_subdomain(canonical_url: str) -> str:
    """Extract lowercase hostname/subdomain from URL."""
    return (urlsplit(canonical_url).hostname or "").lower()


def is_allowed_hust_url(url: str) -> bool:
    """Return True iff URL uses http/https and targets hust.edu.vn or *.hust.edu.vn."""
    if not url or not isinstance(url, str):
        return False
    cleaned = url.strip()
    if not cleaned:
        return False
    try:
        parts = urlsplit(cleaned)
    except ValueError:
        return False

    scheme = parts.scheme.lower()
    if scheme not in {"http", "https"} or not parts.netloc:
        return False

    hostname = (parts.hostname or "").lower().rstrip(".")
    if not hostname or hostname.startswith(".") or ".." in hostname:
        return False

    return hostname == "hust.edu.vn" or hostname.endswith(".hust.edu.vn")


def _extract_extension(path_or_filename: str | None) -> str:
    if not path_or_filename:
        return ""
    segment = unquote(path_or_filename).strip().rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
    if not segment or "." not in segment:
        return ""
    ext = segment.rsplit(".", 1)[-1].strip().lower()
    return ext if ext.isalnum() else ""


def extract_filename_from_disposition(content_disposition: str | None) -> str | None:
    """Extract sanitized filename from a Content-Disposition HTTP header."""
    if not content_disposition:
        return None

    star_match = _FILENAME_STAR_RE.search(content_disposition)
    if star_match:
        charset = star_match.group(1).strip() or "utf-8"
        raw_val = star_match.group(2).strip().strip('"')
        try:
            decoded = unquote(raw_val, encoding=charset, errors="replace")
        except LookupError:
            decoded = unquote(raw_val)
        name = decoded.strip().rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
        if name:
            return name

    plain_match = _FILENAME_RE.search(content_disposition)
    if plain_match:
        raw_val = (plain_match.group(1) or plain_match.group(2) or "").strip()
        decoded = unquote(raw_val)
        name = decoded.strip().rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
        if name:
            return name

    return None


def extract_filename(url: str, content_disposition: str | None = None) -> str | None:
    """Extract filename from Content-Disposition header or URL path."""
    disp_name = extract_filename_from_disposition(content_disposition)
    if disp_name:
        return disp_name
    path = urlsplit(url).path
    segment = unquote(path).strip().rstrip("/").rsplit("/", 1)[-1]
    return segment or None


def detect_doc_type(
    url: str,
    content_type: str | None = None,
    content_disposition: str | None = None,
) -> str | None:
    """Detect HUST document type ('pdf'|'docx'|'doc'|'xlsx'|'pptx'|'txt'|'html') or None for media/static assets."""
    url_ext = _extract_extension(urlsplit(url).path)
    disp_name = extract_filename_from_disposition(content_disposition)
    disp_ext = _extract_extension(disp_name)

    mime = content_type.split(";", 1)[0].strip().lower() if content_type else ""
    if mime:
        if mime in _HTML_MIME_TYPES:
            return "html"

        if mime in _MIME_TO_DOC_TYPE:
            mapped = _MIME_TO_DOC_TYPE[mime]
            if mapped == "txt" and (url_ext in MEDIA_EXTENSIONS or disp_ext in MEDIA_EXTENSIONS):
                return None
            return mapped

        if mime.startswith(_MEDIA_MIME_PREFIXES) or mime in _STATIC_OR_ARCHIVE_MIME_TYPES:
            return None

        if mime == "application/zip":
            if disp_ext in _OOXML_EXTENSIONS:
                return disp_ext
            if url_ext in _OOXML_EXTENSIONS:
                return url_ext
            return None

        if mime in _BINARY_FALLBACK_MIME_TYPES:
            if disp_ext in DOCUMENT_EXTENSIONS:
                return disp_ext
            if url_ext in DOCUMENT_EXTENSIONS:
                return url_ext
            return None

        if disp_ext in DOCUMENT_EXTENSIONS:
            return disp_ext
        if url_ext in DOCUMENT_EXTENSIONS:
            return url_ext
        return None

    if disp_ext in MEDIA_EXTENSIONS:
        return None
    if disp_ext in DOCUMENT_EXTENSIONS:
        return disp_ext

    if url_ext in MEDIA_EXTENSIONS:
        return None
    if url_ext in DOCUMENT_EXTENSIONS:
        return url_ext

    return "html"


def clean_filename_to_title(url_or_filename: str) -> str:
    """Convert a URL path or filename into a clean, human-readable title string."""
    if not url_or_filename or not isinstance(url_or_filename, str):
        return ""

    raw = url_or_filename.strip()
    if not raw:
        return ""

    if "://" in raw or raw.startswith("/"):
        path = urlsplit(raw).path
        segment = path.rstrip("/").rsplit("/", 1)[-1]
    else:
        segment = raw.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]

    decoded = unicodedata.normalize("NFC", unquote(segment)).strip()
    if not decoded:
        return ""

    if "." in decoded:
        stem, ext = decoded.rsplit(".", 1)
        ext_lower = ext.strip().lower()
        if stem and (
            ext_lower in DOCUMENT_EXTENSIONS
            or ext_lower in MEDIA_EXTENSIONS
            or ext_lower in _HTML_LIKE_EXTENSIONS
        ):
            decoded = stem

    cleaned = re.sub(r"[_-]+", " ", decoded)
    cleaned = " ".join(cleaned.split())
    return cleaned
