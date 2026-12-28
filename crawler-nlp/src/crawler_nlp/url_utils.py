from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
import hashlib
import re
import ssl
import unicodedata
from typing import Any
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


def compute_content_hash(title_raw: str, content_raw: str) -> str:
    """Compute SHA-256 content_hash shared across spider, ingest_json, and tika_client."""
    return hashlib.sha256(f"{title_raw}\n{content_raw}".encode("utf-8")).hexdigest()


def extract_filename(url_or_filename: str, content_disposition: str | None = None) -> str | None:
    """Extract sanitized filename from Content-Disposition header, URL path, or local path."""
    disp_name = extract_filename_from_disposition(content_disposition)
    if disp_name:
        return disp_name
    raw = (url_or_filename or "").strip()
    if not raw:
        return None
    # Guard against Windows drive letters like "C:\..." being misread as URL schemes.
    path = urlsplit(raw).path if ("://" in raw or raw.startswith("//")) else raw
    decoded = unquote(path).replace("\\", "/").strip().rstrip("/")
    if not decoded:
        return None
    return decoded.rsplit("/", 1)[-1].strip() or None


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


_TRAP_MAX_URL_LENGTH = 512
_TRAP_MAX_QUERY_PARAMS = 6
_TRAP_MAX_PATH_DEPTH = 10
_TRAP_MAX_SEGMENT_REPEAT = 3
_TRAP_MAX_PAGE_NUMBER = 100
_TRAP_MAX_OFFSET = 2000
_TRAP_YEAR_MIN = 1990
_TRAP_YEAR_MAX = 2035

_TRAP_EVENTS_VIEW_SEGMENTS: frozenset[str] = frozenset({"month", "week", "day"})
_TRAP_CALENDAR_QUERY_KEYS: frozenset[str] = frozenset(
    {"tribe-bar-date", "ical", "outlook-ical", "cal"}
)
_TRAP_LICH_TUAN_JUMP_KEYS: frozenset[str] = frozenset({"week", "date", "prev", "next"})
_TRAP_CALENDAR_YMD_KEYS: frozenset[str] = frozenset({"month", "day", "week"})
_TRAP_CALENDAR_CONTEXT_SEGMENTS: frozenset[str] = frozenset(
    {
        "calendar",
        "events",
        "event",
        "lich",
        "lich-tuan",
        "lich-cong-tac",
        "schedule",
        "timetable",
        "agenda",
    }
)
_TRAP_AUTH_SEGMENTS: frozenset[str] = frozenset(
    {
        "login",
        "signin",
        "sign-in",
        "logout",
        "signout",
        "sign-out",
        "register",
        "signup",
        "sign-up",
        "forgot-password",
        "reset-password",
        "wp-login.php",
        "wp-admin",
        "oauth",
        "oauth2",
        "sso",
    }
)
_TRAP_AUTH_SCRIPT_STEMS: frozenset[str] = frozenset(
    {
        "login",
        "signin",
        "sign-in",
        "logout",
        "signout",
        "sign-out",
        "register",
        "signup",
        "sign-up",
        "forgot-password",
        "reset-password",
        "wp-login",
    }
)
_TRAP_AUTH_QUERY_KEYS: frozenset[str] = frozenset(
    {"redirect", "returnurl", "sessionid", "jsessionid", "phpsessid"}
)
_TRAP_PRINT_SHARE_SEGMENTS: frozenset[str] = frozenset({"print", "share", "sharer.php"})
_TRAP_PRINT_SHARE_SCRIPT_STEMS: frozenset[str] = frozenset({"print", "share", "sharer"})
_TRAP_PRINT_SHARE_QUERY_KEYS: frozenset[str] = frozenset({"print", "share", "replytocom"})
_TRAP_SEARCH_QUERY_KEYS: frozenset[str] = frozenset({"q", "s", "search", "keyword", "tukhoa"})
_TRAP_JUNK_PATH_SEGMENTS: frozenset[str] = frozenset(
    {
        "author",
        "category",
        "tag",
        "archive",
        "search",
        "dang-ky-dich-vu",
        "thong-tin-ca-nhan",
    }
)
_TRAP_JUNK_QUERY_KEYS: frozenset[str] = frozenset({"categoryid"})
_HUB_PATHS: frozenset[str] = frozenset(
    {"", "/", "/vi", "/vi/", "/en", "/en/", "/index.html", "/index.php"}
)
_TRAP_SORT_FILTER_STRICT_KEYS: frozenset[str] = frozenset({"sort", "orderby", "filter", "facet"})
_TRAP_SORT_FILTER_GROUP_KEYS: frozenset[str] = frozenset(
    {"sort", "order", "orderby", "dir", "filter", "facet", "limit", "per_page"}
)
_TRAP_ACTION_VALUES: frozenset[str] = frozenset({"print", "edit", "history", "share", "login"})
_TRAP_AUTH_SCRIPT_EXTS: frozenset[str] = frozenset(
    {"php", "asp", "aspx", "jsp", "shtml", "html", "htm"}
)
_TRAP_PRINT_SCRIPT_EXTS: frozenset[str] = frozenset({"php", "asp", "aspx", "jsp"})
_TRAP_MATRIX_SESSION_MARKERS: tuple[str, ...] = (";jsessionid=", ";phpsessid=", ";sessionid=")
_TRAP_INT_RE = re.compile(r"^[+-]?\d+$")
_TRAP_DIGITS_RE = re.compile(r"^\d+$")
_TRAP_YEAR_RE = re.compile(r"(?<!\d)(\d{4})(?!\d)")


def _parse_trap_int(raw_value: str) -> int | None:
    stripped = raw_value.strip()
    if not _TRAP_INT_RE.fullmatch(stripped):
        return None
    try:
        return int(stripped)
    except ValueError:
        return None


def _has_abnormal_year_in_query(query_values: dict[str, list[str]]) -> bool:
    for key in ("year", "yr", "nam"):
        for val in query_values.get(key, ()):
            parsed = _parse_trap_int(val)
            if parsed is not None and (parsed < _TRAP_YEAR_MIN or parsed > _TRAP_YEAR_MAX):
                return True

    if any(k in query_values for k in _TRAP_CALENDAR_YMD_KEYS) or "date" in query_values:
        for key in ("month", "day", "week", "date"):
            for val in query_values.get(key, ()):
                for match in _TRAP_YEAR_RE.finditer(val):
                    year = int(match.group(1))
                    if year < _TRAP_YEAR_MIN or year > _TRAP_YEAR_MAX:
                        return True
    return False


def _has_repeating_segments(segments: list[str]) -> bool:
    if not segments:
        return False
    if max(Counter(segments).values()) >= _TRAP_MAX_SEGMENT_REPEAT:
        return True
    n = len(segments)
    for block_len in range(2, n // 2 + 1):
        for idx in range(0, n - 2 * block_len + 1):
            if segments[idx : idx + block_len] == segments[idx + block_len : idx + 2 * block_len]:
                return True
    return False


def _is_trap_path_and_query(path: str, query: str) -> bool:
    path_lower = path.lower()
    if any(marker in path_lower for marker in _TRAP_MATRIX_SESSION_MARKERS):
        return True
    if "tribe-bar-date" in path_lower or "outlook-ical" in path_lower:
        return True

    segments = [unquote(seg).strip().lower() for seg in path.split("/") if seg.strip()]
    if segments and segments[-1] in {"undefined", "release-notes.txt"}:
        return True
    if len(segments) > _TRAP_MAX_PATH_DEPTH:
        return True
    if _has_repeating_segments(segments):
        return True

    for idx, seg in enumerate(segments):
        if seg == "calendar":
            return True
        if seg in _TRAP_AUTH_SEGMENTS or seg in _TRAP_PRINT_SHARE_SEGMENTS:
            return True
        if seg in _TRAP_JUNK_PATH_SEGMENTS or seg.startswith("search*"):
            return True
        if "." in seg:
            stem, ext = seg.rsplit(".", 1)
            if ext in _TRAP_AUTH_SCRIPT_EXTS and stem in _TRAP_AUTH_SCRIPT_STEMS:
                return True
            if ext in _TRAP_PRINT_SCRIPT_EXTS and stem in _TRAP_PRINT_SHARE_SCRIPT_STEMS:
                return True

        if idx + 1 < len(segments):
            nxt = segments[idx + 1]
            if seg == "events" and nxt in _TRAP_EVENTS_VIEW_SEGMENTS:
                return True
            if seg == "course" and nxt == "index.php":
                return True
            if seg in {"page", "paged"} and _TRAP_DIGITS_RE.fullmatch(nxt):
                if int(nxt) > _TRAP_MAX_PAGE_NUMBER:
                    return True

    query_pairs = parse_qsl(query, keep_blank_values=True)
    if len(query_pairs) >= _TRAP_MAX_QUERY_PARAMS:
        return True

    query_values: dict[str, list[str]] = {}
    for raw_k, raw_v in query_pairs:
        key = raw_k.strip().lower()
        query_values.setdefault(key, []).append(raw_v)

    query_keys = set(query_values.keys())

    if query_keys & _TRAP_CALENDAR_QUERY_KEYS:
        return True
    if "lich-tuan" in segments and (query_keys & _TRAP_LICH_TUAN_JUMP_KEYS):
        return True
    if _has_abnormal_year_in_query(query_values):
        return True
    if query_keys & _TRAP_CALENDAR_YMD_KEYS:
        has_calendar_ctx = (
            any(seg in _TRAP_CALENDAR_CONTEXT_SEGMENTS or seg.startswith("lich-") for seg in segments)
            or bool(query_keys & {"date", "prev", "next"})
            or ("day" in query_keys and bool(query_keys & {"month", "year", "yr"}))
        )
        if has_calendar_ctx:
            return True

    if query_keys & _TRAP_AUTH_QUERY_KEYS:
        return True
    if query_keys & _TRAP_PRINT_SHARE_QUERY_KEYS:
        return True

    if any(v.strip().lower() == "component" for v in query_values.get("tmpl", ())):
        return True
    if any(v.strip().lower() == "print" for v in query_values.get("format", ())):
        return True
    if any(v.strip().lower() == "print" for v in query_values.get("view", ())):
        return True
    if any(v.strip().lower() in _TRAP_ACTION_VALUES for v in query_values.get("action", ())):
        return True

    if query_keys & _TRAP_SEARCH_QUERY_KEYS:
        return True
    if query_keys & _TRAP_JUNK_QUERY_KEYS:
        return True
    if (not segments or segments == ["index.php"]) and "p" in query_keys:
        return True
    if query_keys & _TRAP_SORT_FILTER_STRICT_KEYS:
        return True
    if len(query_keys & _TRAP_SORT_FILTER_GROUP_KEYS) >= 2:
        return True

    for key in ("page", "paged"):
        for val in query_values.get(key, ()):
            parsed = _parse_trap_int(val)
            if parsed is not None and parsed > _TRAP_MAX_PAGE_NUMBER:
                return True

    for key in ("offset", "start"):
        for val in query_values.get(key, ()):
            parsed = _parse_trap_int(val)
            if parsed is not None and parsed > _TRAP_MAX_OFFSET:
                return True

    return False


_SSL_ERROR_MARKERS: tuple[str, ...] = (
    "certificate_verify_failed",
    "certificate verify failed",
    "unable to get local issuer certificate",
    "self-signed certificate",
    "self signed certificate",
    "certificate has expired",
    "unable to verify the first certificate",
    "err_cert_authority_invalid",
    "err_cert_invalid",
    "err_cert_common_name_invalid",
    "err_cert_date_invalid",
    "[ssl:",
    "ssl: ",
    "sslerror",
    "tls handshake",
    "tlsv1",
    "tlsv1 alert",
)


def is_ssl_certificate_error(exc: Any) -> bool:
    """Return True when an exception or Twisted Failure chain represents a TLS/cert failure."""
    queue: list[Any] = [exc]
    seen: set[int] = set()
    while queue:
        current = queue.pop(0)
        if current is None:
            continue
        obj_id = id(current)
        if obj_id in seen:
            continue
        seen.add(obj_id)

        if type(current).__name__ == "Failure" and hasattr(current, "value"):
            queue.append(current.value)
            continue

        if isinstance(current, (ssl.SSLCertVerificationError, ssl.SSLError)):
            return True
        if type(current).__module__.startswith("OpenSSL.SSL"):
            return True

        msg = " ".join(f"{type(current).__name__}: {current}".lower().split())
        if any(marker in msg for marker in _SSL_ERROR_MARKERS):
            return True
        if "ssl" in msg and "certificate" in msg:
            return True

        reasons = getattr(current, "reasons", None)
        if isinstance(reasons, Iterable) and not isinstance(reasons, (str, bytes)):
            queue.extend(reasons)
        cause = getattr(current, "__cause__", None)
        if cause is not None:
            queue.append(cause)
        context = getattr(current, "__context__", None)
        if context is not None:
            queue.append(context)
    return False


_TECHNICAL_SUBDOMAIN_TOKENS: frozenset[str] = frozenset(
    {
        "api",
        "mail",
        "webmail",
        "sso",
        "auth",
        "login",
        "vpn",
        "ftp",
        "cpanel",
        "dns",
        "smtp",
        "pop",
        "pop3",
        "imap",
        "gitlab",
        "jenkins",
        "monitor",
        "grafana",
        "prometheus",
        "kibana",
        "staging",
        "dev",
        "test",
        "demo",
        "cdn",
        "static",
        "proxy",
        "gateway",
        "autodiscover",
        "mta",
        "mx",
        "crl",
        "uat",
        "status",
    }
)
_TECHNICAL_SUBDOMAIN_LABEL_RE = re.compile(r"^(?:ns|mx|pop|smtp)\d+$")
_TECHNICAL_SUBDOMAIN_EXACT_LABELS: frozenset[str] = frozenset({"credentials-manager"})


def is_technical_subdomain(hostname: str) -> bool:
    """Return True when a *.hust.edu.vn hostname carries technical/non-content labels.

    Matches strictly by dot-separated label or hyphen-separated token so valid
    institutional names containing substrings (e.g. 'contest', 'demographics')
    are never mistakenly excluded. Does not block 'cms'.
    """
    if not hostname or not isinstance(hostname, str):
        return False
    host = hostname.strip().lower().rstrip(".")
    if not host.endswith(".hust.edu.vn"):
        return False
    prefix = host[: -len(".hust.edu.vn")]
    if not prefix:
        return False
    for label in prefix.split("."):
        if not label:
            continue
        if label in _TECHNICAL_SUBDOMAIN_EXACT_LABELS or _TECHNICAL_SUBDOMAIN_LABEL_RE.fullmatch(label):
            return True
        if label in _TECHNICAL_SUBDOMAIN_TOKENS:
            return True
        for token in label.split("-"):
            if token in _TECHNICAL_SUBDOMAIN_TOKENS or _TECHNICAL_SUBDOMAIN_LABEL_RE.fullmatch(token):
                return True
    return False


def is_hub_url(url: str) -> bool:
    """Return True when URL points to a root/homepage hub path without query or SPA route."""
    if not url or not isinstance(url, str):
        return False
    cleaned = url.strip()
    if not cleaned:
        return False
    try:
        parts = urlsplit(cleaned)
    except ValueError:
        return False
    if parts.query or parts.fragment.startswith("/"):
        return False
    return (parts.path or "").lower() in _HUB_PATHS


def is_crawler_trap(url: str) -> bool:
    """Return True if URL matches known infinite crawler trap patterns.

    Handles empty/malformed URLs safely without raising exceptions.
    """
    if not url or not isinstance(url, str):
        return False
    cleaned = url.strip()
    if not cleaned:
        return False
    try:
        parts = urlsplit(cleaned)
        hostname = (parts.hostname or "").lower().rstrip(".")
    except ValueError:
        return False

    if len(cleaned) > _TRAP_MAX_URL_LENGTH:
        return True

    if is_technical_subdomain(hostname):
        return True

    if hostname == "csvc.hust.edu.vn":
        path_lower = (parts.path or "").lower()
        if path_lower == "/docs" or path_lower.startswith("/docs/"):
            return True

    if _is_trap_path_and_query(parts.path, parts.query):
        return True

    if hostname in HASH_ROUTED_SPA_HOSTS and parts.fragment.startswith("/"):
        frag_path, _, frag_query = parts.fragment.partition("?")
        if _is_trap_path_and_query(frag_path, frag_query):
            return True

    return False


def is_moderation_blocked_url(url: str, anchor_text: str = "") -> tuple[bool, str | None]:
    """Return (blocked, primary_reason) using Tier-1 content moderation URL rules."""
    if not url or not isinstance(url, str):
        return False, None
    from crawler_nlp.content_moderator import check_url_moderation

    result = check_url_moderation(url, anchor_text)
    if result.is_blocked:
        return True, result.primary_reason
    return False, None
