from __future__ import annotations

import os
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

DEFAULT_SPA_DOMAINS: tuple[str, ...] = ("sv-ctt.hust.edu.vn",)
DEFAULT_ALLOW_INSECURE_SSL_DOMAINS: tuple[str, ...] = ("ts.hust.edu.vn",)
DEFAULT_SEED_URLS: tuple[str, ...] = (
    "https://hust.edu.vn/",
    "https://soict.hust.edu.vn/",
    "https://ts.hust.edu.vn/",
    "https://sv-ctt.hust.edu.vn/",
)


def _normalize_domains(value: str | Iterable[str]) -> tuple[str, ...]:
    if isinstance(value, str):
        items = value.split(",")
    else:
        items = list(value)
    return tuple(item.strip().lower() for item in items if item and item.strip())


def _normalize_urls(value: str | Iterable[str]) -> tuple[str, ...]:
    if isinstance(value, str):
        items = value.replace("\n", ",").split(",")
    else:
        items = list(value)
    return tuple(item.strip() for item in items if item and item.strip())


def _parse_int(raw: str | None, default: int, name: str) -> int:
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw.strip())
    except ValueError as exc:
        raise ValueError(f"Invalid integer for {name}: {raw!r}") from exc


def _parse_float(raw: str | None, default: float, name: str) -> float:
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw.strip())
    except ValueError as exc:
        raise ValueError(f"Invalid float for {name}: {raw!r}") from exc


def _parse_bool(raw: str | None, default: bool, name: str) -> bool:
    if raw is None or not raw.strip():
        return default
    lowered = raw.strip().lower()
    if lowered in {"1", "true", "yes", "on"}:
        return True
    if lowered in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"Invalid boolean for {name}: {raw!r}")


def _dict_int(data: Mapping[str, Any], key: str, default: int) -> int:
    val = data.get(key, default)
    return default if val is None else int(val)


def _dict_bool(data: Mapping[str, Any], key: str, default: bool) -> bool:
    val = data.get(key, default)
    if val is None:
        return default
    if isinstance(val, str):
        return _parse_bool(val, default, key)
    return bool(val)


@dataclass(frozen=True, slots=True)
class CrawlerSettings:
    """Configuration for the HUST Scrapy/Playwright crawler and sync scheduler."""

    max_pages: int = 5000
    max_depth: int = 4
    download_delay: float = 1.0
    concurrent_requests: int = 8
    tika_base_url: str = "http://tika:9998"
    tika_timeout_seconds: float = 30.0
    max_attachment_bytes: int = 31457280
    search_service_base_url: str = "http://search-service:8080"
    internal_api_key: str = "changeme_internal_api_key"
    spa_domains: tuple[str, ...] = DEFAULT_SPA_DOMAINS
    allow_insecure_ssl_domains: tuple[str, ...] = DEFAULT_ALLOW_INSECURE_SSL_DOMAINS
    custom_ca_bundle: str | None = None
    seed_urls: tuple[str, ...] = DEFAULT_SEED_URLS
    crawl_interval_minutes: int = 360
    enable_scheduler: bool = False
    global_concurrent_requests: int = 32
    per_domain_concurrent_requests: int = 3
    max_pages_per_subdomain: int = 500
    crawl_workers: int = 4
    tika_concurrency: int = 6
    wave_size: int = 400
    allow_insecure_ssl_fallback_hust: bool = True

    def __post_init__(self) -> None:
        object.__setattr__(self, "spa_domains", _normalize_domains(self.spa_domains))
        object.__setattr__(
            self,
            "allow_insecure_ssl_domains",
            _normalize_domains(self.allow_insecure_ssl_domains),
        )
        object.__setattr__(self, "seed_urls", _normalize_urls(self.seed_urls))
        if self.custom_ca_bundle is not None:
            cleaned = self.custom_ca_bundle.strip()
            object.__setattr__(self, "custom_ca_bundle", cleaned or None)

        for field_name, min_value in (
            ("global_concurrent_requests", 1),
            ("per_domain_concurrent_requests", 1),
            ("max_pages_per_subdomain", 0),
            ("crawl_workers", 1),
            ("tika_concurrency", 1),
            ("wave_size", 1),
        ):
            value = getattr(self, field_name)
            if value < min_value:
                raise ValueError(f"{field_name} must be >= {min_value}, got {value}")

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> CrawlerSettings:
        """Load CrawlerSettings from environment variables (or an injected mapping)."""
        source = os.environ if env is None else env

        if "SPA_DOMAINS" in source:
            spa_domains = _normalize_domains(source["SPA_DOMAINS"])
        else:
            spa_domains = DEFAULT_SPA_DOMAINS

        if "ALLOW_INSECURE_SSL_DOMAINS" in source:
            insecure_domains = _normalize_domains(source["ALLOW_INSECURE_SSL_DOMAINS"])
        else:
            insecure_domains = DEFAULT_ALLOW_INSECURE_SSL_DOMAINS

        raw_seeds = source.get("CRAWL_SEED_URLS")
        seed_urls = _normalize_urls(raw_seeds) if raw_seeds and raw_seeds.strip() else DEFAULT_SEED_URLS

        raw_ca = source.get("CUSTOM_CA_BUNDLE")
        custom_ca_bundle = raw_ca.strip() if raw_ca and raw_ca.strip() else None

        tika_url = (source.get("TIKA_BASE_URL") or "").strip() or "http://tika:9998"
        search_url = (
            (source.get("SEARCH_SERVICE_BASE_URL") or "").strip()
            or "http://search-service:8080"
        )
        api_key = (
            (source.get("INTERNAL_API_KEY") or "").strip()
            or "changeme_internal_api_key"
        )

        return cls(
            max_pages=_parse_int(source.get("MAX_PAGES"), 5000, "MAX_PAGES"),
            max_depth=_parse_int(source.get("MAX_DEPTH"), 4, "MAX_DEPTH"),
            download_delay=_parse_float(
                source.get("DOWNLOAD_DELAY"), 1.0, "DOWNLOAD_DELAY"
            ),
            concurrent_requests=_parse_int(
                source.get("CONCURRENT_REQUESTS"), 8, "CONCURRENT_REQUESTS"
            ),
            tika_base_url=tika_url,
            tika_timeout_seconds=_parse_float(
                source.get("TIKA_TIMEOUT_SECONDS"), 30.0, "TIKA_TIMEOUT_SECONDS"
            ),
            max_attachment_bytes=_parse_int(
                source.get("MAX_ATTACHMENT_BYTES"), 31457280, "MAX_ATTACHMENT_BYTES"
            ),
            search_service_base_url=search_url,
            internal_api_key=api_key,
            spa_domains=spa_domains,
            allow_insecure_ssl_domains=insecure_domains,
            custom_ca_bundle=custom_ca_bundle,
            seed_urls=seed_urls,
            crawl_interval_minutes=_parse_int(
                source.get("CRAWL_INTERVAL_MINUTES"), 360, "CRAWL_INTERVAL_MINUTES"
            ),
            enable_scheduler=_parse_bool(
                source.get("ENABLE_SCHEDULER"), False, "ENABLE_SCHEDULER"
            ),
            global_concurrent_requests=_parse_int(
                source.get("GLOBAL_CONCURRENT_REQUESTS"),
                32,
                "GLOBAL_CONCURRENT_REQUESTS",
            ),
            per_domain_concurrent_requests=_parse_int(
                source.get("PER_DOMAIN_CONCURRENT_REQUESTS"),
                3,
                "PER_DOMAIN_CONCURRENT_REQUESTS",
            ),
            max_pages_per_subdomain=_parse_int(
                source.get("MAX_PAGES_PER_SUBDOMAIN"),
                500,
                "MAX_PAGES_PER_SUBDOMAIN",
            ),
            crawl_workers=_parse_int(
                source.get("CRAWL_WORKERS"), 4, "CRAWL_WORKERS"
            ),
            tika_concurrency=_parse_int(
                source.get("TIKA_CONCURRENCY"), 6, "TIKA_CONCURRENCY"
            ),
            wave_size=_parse_int(
                source.get("WAVE_SIZE"), 400, "WAVE_SIZE"
            ),
            allow_insecure_ssl_fallback_hust=_parse_bool(
                source.get("ALLOW_INSECURE_SSL_FALLBACK_HUST"),
                True,
                "ALLOW_INSECURE_SSL_FALLBACK_HUST",
            ),
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize settings into a JSON-compatible dictionary."""
        return {
            "max_pages": self.max_pages,
            "max_depth": self.max_depth,
            "download_delay": self.download_delay,
            "concurrent_requests": self.concurrent_requests,
            "tika_base_url": self.tika_base_url,
            "tika_timeout_seconds": self.tika_timeout_seconds,
            "max_attachment_bytes": self.max_attachment_bytes,
            "search_service_base_url": self.search_service_base_url,
            "internal_api_key": self.internal_api_key,
            "spa_domains": list(self.spa_domains),
            "allow_insecure_ssl_domains": list(self.allow_insecure_ssl_domains),
            "custom_ca_bundle": self.custom_ca_bundle,
            "seed_urls": list(self.seed_urls),
            "crawl_interval_minutes": self.crawl_interval_minutes,
            "enable_scheduler": self.enable_scheduler,
            "global_concurrent_requests": self.global_concurrent_requests,
            "per_domain_concurrent_requests": self.per_domain_concurrent_requests,
            "max_pages_per_subdomain": self.max_pages_per_subdomain,
            "crawl_workers": self.crawl_workers,
            "tika_concurrency": self.tika_concurrency,
            "wave_size": self.wave_size,
            "allow_insecure_ssl_fallback_hust": self.allow_insecure_ssl_fallback_hust,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CrawlerSettings:
        """Reconstruct CrawlerSettings from a dictionary created by to_dict()."""
        return cls(
            max_pages=int(data["max_pages"]),
            max_depth=int(data["max_depth"]),
            download_delay=float(data["download_delay"]),
            concurrent_requests=int(data["concurrent_requests"]),
            tika_base_url=str(data["tika_base_url"]),
            tika_timeout_seconds=float(data["tika_timeout_seconds"]),
            max_attachment_bytes=int(data["max_attachment_bytes"]),
            search_service_base_url=str(data["search_service_base_url"]),
            internal_api_key=str(data["internal_api_key"]),
            spa_domains=tuple(data.get("spa_domains") or ()),
            allow_insecure_ssl_domains=tuple(data.get("allow_insecure_ssl_domains") or ()),
            custom_ca_bundle=data.get("custom_ca_bundle"),
            seed_urls=tuple(data.get("seed_urls") or ()),
            crawl_interval_minutes=int(data["crawl_interval_minutes"]),
            enable_scheduler=bool(data["enable_scheduler"]),
            global_concurrent_requests=_dict_int(data, "global_concurrent_requests", 32),
            per_domain_concurrent_requests=_dict_int(data, "per_domain_concurrent_requests", 3),
            max_pages_per_subdomain=_dict_int(data, "max_pages_per_subdomain", 500),
            crawl_workers=_dict_int(data, "crawl_workers", 4),
            tika_concurrency=_dict_int(data, "tika_concurrency", 6),
            wave_size=_dict_int(data, "wave_size", 400),
            allow_insecure_ssl_fallback_hust=_dict_bool(
                data, "allow_insecure_ssl_fallback_hust", True
            ),
        )
