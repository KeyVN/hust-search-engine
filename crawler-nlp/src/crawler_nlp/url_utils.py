from __future__ import annotations

import hashlib
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

HASH_ROUTED_SPA_HOSTS: frozenset[str] = frozenset({"sv-ctt.hust.edu.vn"})
_TRACKING_EXACT_PARAMS: frozenset[str] = frozenset({"fbclid", "gclid"})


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
