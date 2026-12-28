from __future__ import annotations

import base64
import inspect
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Literal, TypeAlias

CrawlEventType: TypeAlias = Literal["not_modified", "gone", "transient_failure", "skipped"]
VALID_CRAWL_EVENT_TYPES: frozenset[str] = frozenset(
    {"not_modified", "gone", "transient_failure", "skipped"}
)


def call_with_supported_kwargs(
    fn: Callable[..., Any],
    *args: Any,
    **kwargs: Any,
) -> Any:
    """Call `fn` forwarding only keyword arguments accepted by its signature."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return fn(*args, **kwargs)
    params = sig.parameters
    if any(param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values()):
        return fn(*args, **kwargs)
    supported = {key: value for key, value in kwargs.items() if key in params}
    return fn(*args, **supported)


def increment_doc_type(counts: dict[str, int], doc_type: str) -> None:
    """Increment document type counter dictionary in place."""
    counts[doc_type] = counts.get(doc_type, 0) + 1


def extract_known_doc_ids(known_urls: Mapping[str, Any]) -> set[str]:
    """Collect normalized doc_id values from a known_urls mapping."""
    doc_ids: set[str] = set()
    for state in known_urls.values():
        raw_id = state.get("doc_id") if isinstance(state, Mapping) else getattr(state, "doc_id", None)
        if raw_id:
            cleaned = str(raw_id).strip()
            if cleaned:
                doc_ids.add(cleaned)
    return doc_ids


def _format_dt(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat()


def _parse_dt(raw: str | None) -> datetime | None:
    if not raw:
        return None
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


@dataclass(frozen=True, slots=True)
class KnownUrlState:
    """Previously crawled URL state loaded from PostgreSQL for conditional requests."""

    doc_id: str
    canonical_url: str
    etag: str | None = None
    last_modified: str | None = None
    content_hash: str | None = None
    consecutive_failures: int = 0
    sync_status: str = "SYNCED"

    @classmethod
    def from_mapping(
        cls,
        data: Mapping[str, Any],
        *,
        canonical_url: str | None = None,
    ) -> KnownUrlState:
        """Build KnownUrlState from a database row mapping or serialized dict."""
        if "canonical_url" in data and data["canonical_url"] is not None:
            resolved_url = str(data["canonical_url"]).strip()
        elif canonical_url is not None:
            resolved_url = canonical_url.strip()
        else:
            raise KeyError("canonical_url")

        if not resolved_url:
            raise ValueError("canonical_url must not be empty")

        return cls(
            doc_id=str(data["doc_id"]).strip(),
            canonical_url=resolved_url,
            etag=data.get("etag"),
            last_modified=data.get("last_modified"),
            content_hash=(
                str(data["content_hash"]).strip()
                if data.get("content_hash") is not None
                else None
            ),
            consecutive_failures=int(data.get("consecutive_failures") or 0),
            sync_status=str(data.get("sync_status") or "SYNCED"),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "doc_id": self.doc_id,
            "canonical_url": self.canonical_url,
            "etag": self.etag,
            "last_modified": self.last_modified,
            "content_hash": self.content_hash,
            "consecutive_failures": self.consecutive_failures,
            "sync_status": self.sync_status,
        }


@dataclass(frozen=True, slots=True)
class DocumentLinkPayload:
    """Canonical outgoing link extracted from a crawled page."""

    target_url: str
    target_doc_id: str
    anchor_text: str = ""
    extended_text: str = ""


@dataclass(frozen=True, slots=True)
class CrawledPagePayload:
    """Extracted HTML (or text) page ready for PostgreSQL upsert and tokenization."""

    doc_id: str
    canonical_url: str
    subdomain: str
    doc_type: str
    title_raw: str
    content_raw: str
    content_hash: str
    etag: str | None = None
    last_modified: str | None = None
    http_status: int = 200
    published_at: datetime | None = None
    crawled_at: datetime | None = None
    sapo: str = ""
    outlinks: tuple[DocumentLinkPayload, ...] = ()
    origin_url: str | None = None
    external_outlinks: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class AttachmentDownloadPayload:
    """Downloaded attachment bytes queued for Apache Tika extraction (Ticket 03)."""

    doc_id: str
    canonical_url: str
    subdomain: str
    doc_type: str
    filename: str
    anchor_text: str
    raw_bytes: bytes
    etag: str | None = None
    last_modified: str | None = None
    http_status: int = 200
    crawled_at: datetime | None = None
    extended_text: str = ""
    origin_url: str | None = None


@dataclass(frozen=True, slots=True)
class CrawlStatusEvent:
    """Non-content crawl outcome emitted for 304, 404/410, or transient failures."""

    doc_id: str
    canonical_url: str
    http_status: int | None = None
    etag: str | None = None
    last_modified: str | None = None
    event_type: CrawlEventType = "transient_failure"
    origin_url: str | None = None
    skip_reason: str | None = None

    def __post_init__(self) -> None:
        if self.event_type not in VALID_CRAWL_EVENT_TYPES:
            raise ValueError(
                f"Invalid event_type={self.event_type!r}; "
                f"expected one of {sorted(VALID_CRAWL_EVENT_TYPES)}"
            )


CrawlItem: TypeAlias = CrawledPagePayload | AttachmentDownloadPayload | CrawlStatusEvent


def serialize_crawl_item(item: CrawlItem) -> dict[str, Any]:
    """Convert a CrawlItem dataclass into a JSON-serializable dictionary."""
    if isinstance(item, CrawledPagePayload):
        return {
            "kind": "page",
            "doc_id": item.doc_id,
            "canonical_url": item.canonical_url,
            "subdomain": item.subdomain,
            "doc_type": item.doc_type,
            "title_raw": item.title_raw,
            "content_raw": item.content_raw,
            "content_hash": item.content_hash,
            "etag": item.etag,
            "last_modified": item.last_modified,
            "http_status": item.http_status,
            "published_at": _format_dt(item.published_at),
            "crawled_at": _format_dt(item.crawled_at),
            "sapo": item.sapo,
            "outlinks": [
                {
                    "target_url": link.target_url,
                    "target_doc_id": link.target_doc_id,
                    "anchor_text": link.anchor_text,
                    "extended_text": link.extended_text,
                }
                for link in item.outlinks
            ],
            "origin_url": item.origin_url,
            "external_outlinks": list(item.external_outlinks),
        }
    if isinstance(item, AttachmentDownloadPayload):
        return {
            "kind": "attachment",
            "doc_id": item.doc_id,
            "canonical_url": item.canonical_url,
            "subdomain": item.subdomain,
            "doc_type": item.doc_type,
            "filename": item.filename,
            "anchor_text": item.anchor_text,
            "raw_bytes_b64": base64.b64encode(item.raw_bytes).decode("ascii"),
            "etag": item.etag,
            "last_modified": item.last_modified,
            "http_status": item.http_status,
            "crawled_at": _format_dt(item.crawled_at),
            "extended_text": item.extended_text,
            "origin_url": item.origin_url,
        }
    if isinstance(item, CrawlStatusEvent):
        return {
            "kind": "status_event",
            "doc_id": item.doc_id,
            "canonical_url": item.canonical_url,
            "http_status": item.http_status,
            "etag": item.etag,
            "last_modified": item.last_modified,
            "event_type": item.event_type,
            "origin_url": item.origin_url,
            "skip_reason": item.skip_reason,
        }
    raise TypeError(f"Unsupported crawl item type: {type(item)!r}")


def deserialize_crawl_item(data: Mapping[str, Any]) -> CrawlItem:
    """Reconstruct a CrawlItem dataclass from a dictionary created by serialize_crawl_item."""
    kind = data.get("kind")
    if kind == "page":
        raw_outlinks = data.get("outlinks") or ()
        parsed_outlinks = tuple(
            DocumentLinkPayload(
                target_url=str(link["target_url"]),
                target_doc_id=str(link["target_doc_id"]),
                anchor_text=str(link.get("anchor_text") or ""),
                extended_text=str(link.get("extended_text") or ""),
            )
            for link in raw_outlinks
            if isinstance(link, Mapping) and link.get("target_url") and link.get("target_doc_id")
        )
        return CrawledPagePayload(
            doc_id=str(data["doc_id"]),
            canonical_url=str(data["canonical_url"]),
            subdomain=str(data["subdomain"]),
            doc_type=str(data["doc_type"]),
            title_raw=str(data["title_raw"]),
            content_raw=str(data["content_raw"]),
            content_hash=str(data["content_hash"]),
            etag=data.get("etag"),
            last_modified=data.get("last_modified"),
            http_status=int(data["http_status"]),
            published_at=_parse_dt(data.get("published_at")),
            crawled_at=_parse_dt(data.get("crawled_at")),
            sapo=str(data.get("sapo") or ""),
            outlinks=parsed_outlinks,
            origin_url=data.get("origin_url"),
            external_outlinks=tuple(
                str(u).strip()
                for u in (data.get("external_outlinks") or ())
                if isinstance(u, str) and u.strip()
            ),
        )
    if kind == "attachment":
        return AttachmentDownloadPayload(
            doc_id=str(data["doc_id"]),
            canonical_url=str(data["canonical_url"]),
            subdomain=str(data["subdomain"]),
            doc_type=str(data["doc_type"]),
            filename=str(data["filename"]),
            anchor_text=str(data["anchor_text"]),
            raw_bytes=base64.b64decode(data["raw_bytes_b64"]),
            etag=data.get("etag"),
            last_modified=data.get("last_modified"),
            http_status=int(data["http_status"]),
            crawled_at=_parse_dt(data.get("crawled_at")),
            extended_text=str(data.get("extended_text") or ""),
            origin_url=data.get("origin_url"),
        )
    if kind == "status_event":
        return CrawlStatusEvent(
            doc_id=str(data["doc_id"]),
            canonical_url=str(data["canonical_url"]),
            http_status=int(data["http_status"]) if data.get("http_status") is not None else None,
            etag=data.get("etag"),
            last_modified=data.get("last_modified"),
            event_type=data["event_type"],
            origin_url=data.get("origin_url"),
            skip_reason=data.get("skip_reason"),
        )
    raise ValueError(f"Unknown serialized crawl item kind: {kind!r}")
