from __future__ import annotations

from typing import Any

import pytest

from crawler_nlp.config import (
    DEFAULT_ALLOW_INSECURE_SSL_DOMAINS,
    DEFAULT_SEED_URLS,
    DEFAULT_SPA_DOMAINS,
    CrawlerSettings,
)
from crawler_nlp.url_utils import (
    canonicalize_url,
    clean_filename_to_title,
    detect_doc_type,
    is_allowed_hust_url,
    is_crawler_trap,
    is_hub_url,
)


# ---------------------------------------------------------------------------
# 1. is_crawler_trap() tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        # Infinite calendar traps
        "https://hust.edu.vn/calendar/",
        "https://hust.edu.vn/calendar",
        "https://hust.edu.vn/vi/calendar/2027/01",
        "https://hust.edu.vn/events/month",
        "https://hust.edu.vn/events/month/2026-12/",
        "https://hust.edu.vn/vi/events/week/2026-12-07",
        "https://hust.edu.vn/events/day/2026-12-09",
        "https://hust.edu.vn/events/?tribe-bar-date=2026-12-09",
        "https://hust.edu.vn/events/?ical=1",
        "https://hust.edu.vn/events/?outlook-ical=1",
        "https://hust.edu.vn/?cal=2026-12",
        "https://hust.edu.vn/vi/lich-tuan/?week=2026-50",
        "https://hust.edu.vn/lich-tuan?date=2026-12-09",
        "https://hust.edu.vn/lich-tuan/?prev=1",
        "https://hust.edu.vn/lich-tuan/?next=1",
        "https://hust.edu.vn/events?month=12&year=2026",
        "https://hust.edu.vn/news?month=01&year=1989",
        "https://hust.edu.vn/news?day=15&year=2036",
        "https://hust.edu.vn/news?week=52&year=2050",
        "https://hust.edu.vn/news?month=2050-01",
        "https://hust.edu.vn/news?month=12&day=09",
        # Auth / login / register / admin / session traps
        "https://hust.edu.vn/login",
        "https://hust.edu.vn/signin",
        "https://hust.edu.vn/sign-in",
        "https://hust.edu.vn/logout",
        "https://hust.edu.vn/signout",
        "https://hust.edu.vn/register",
        "https://hust.edu.vn/signup",
        "https://hust.edu.vn/forgot-password",
        "https://hust.edu.vn/reset-password",
        "https://hust.edu.vn/user/login",
        "https://hust.edu.vn/user/register",
        "https://hust.edu.vn/wp-login.php",
        "https://hust.edu.vn/wp-admin",
        "https://hust.edu.vn/wp-admin/admin-ajax.php",
        "https://hust.edu.vn/oauth/authorize",
        "https://hust.edu.vn/sso/login",
        "https://hust.edu.vn/page?redirect=/home",
        "https://hust.edu.vn/page?ReturnUrl=%2Fdashboard",
        "https://hust.edu.vn/page?sessionid=abc123",
        "https://hust.edu.vn/page?JSESSIONID=XYZ987",
        "https://hust.edu.vn/page?phpsessid=deadbeef",
        "https://ctt-sis.hust.edu.vn/Account/Home;jsessionid=ABCDEF1234",
        "https://sv-ctt.hust.edu.vn/#/login?returnurl=/home",
        # Print / share / action traps
        "https://hust.edu.vn/vi/news/print/123",
        "https://hust.edu.vn/print/",
        "https://hust.edu.vn/share/",
        "https://hust.edu.vn/sharer.php?u=https://hust.edu.vn",
        "https://hust.edu.vn/vi/news/bai-viet.html?print=1",
        "https://hust.edu.vn/vi/news/bai-viet.html?share=facebook",
        "https://hust.edu.vn/vi/news/bai-viet.html?replytocom=42",
        "https://hust.edu.vn/vi/news/bai-viet.html?tmpl=component",
        "https://hust.edu.vn/vi/news/bai-viet.html?format=print",
        "https://hust.edu.vn/vi/news/bai-viet.html?view=print",
        "https://hust.edu.vn/wiki/index.php?action=print",
        "https://hust.edu.vn/wiki/index.php?action=edit",
        "https://hust.edu.vn/wiki/index.php?action=history",
        "https://hust.edu.vn/wiki/index.php?action=share",
        "https://hust.edu.vn/wiki/index.php?action=login",
        # Search / sort / filter / deep pagination / params / length traps
        "https://hust.edu.vn/tim-kiem?q=hoc+bong",
        "https://hust.edu.vn/?s=tuyen+sinh",
        "https://hust.edu.vn/find?search=cntt",
        "https://hust.edu.vn/find?keyword=ai",
        "https://hust.edu.vn/find?tukhoa=bk",
        "https://hust.edu.vn/news?sort=asc",
        "https://hust.edu.vn/news?orderby=date",
        "https://hust.edu.vn/news?filter=2026",
        "https://hust.edu.vn/news?facet=category",
        "https://hust.edu.vn/news?order=desc&dir=asc",
        "https://hust.edu.vn/news?order=title&limit=20",
        "https://hust.edu.vn/news?limit=25&per_page=25",
        "https://hust.edu.vn/news?page=101",
        "https://hust.edu.vn/news?paged=101",
        "https://hust.edu.vn/vi/news/page/101",
        "https://hust.edu.vn/vi/news/page/101/",
        "https://hust.edu.vn/news?offset=2001",
        "https://hust.edu.vn/news?start=2001",
        "https://hust.edu.vn/list?a=1&b=2&c=3&d=4&e=5&f=6",
        "https://hust.edu.vn/vi/news/" + ("a" * 500),
        # Repeating / deep paths
        "https://hust.edu.vn/vi/vi/vi/news",
        "https://hust.edu.vn/a/b/a/b/a",
        "https://hust.edu.vn/foo/bar/foo/bar",
        "https://hust.edu.vn/vi/foo/bar/foo/bar/baz",
        "https://hust.edu.vn/1/2/3/4/5/6/7/8/9/10/11",
        # Category / tag / author / archive / search / portal / default Tomcat docs
        "https://bkcs.hust.edu.vn/author/bkcs",
        "https://soict.hust.edu.vn/category/tin-tuc",
        "https://soict.hust.edu.vn/tag/ai",
        "https://hust.edu.vn/archive/2025",
        "https://libopac.hust.edu.vn/search",
        "https://libopac.hust.edu.vn/search*vie/X",
        "https://exam.soict.hust.edu.vn/course/index.php",
        "https://exam.soict.hust.edu.vn/course/index.php?categoryid=13",
        "https://congdoan-meta.hust.edu.vn/dang-ky-dich-vu",
        "https://congdoan-meta.hust.edu.vn/thong-tin-ca-nhan",
        "https://apcat.hust.edu.vn/?p=341",
        "https://csvc.hust.edu.vn/docs",
        "https://csvc.hust.edu.vn/docs/index.html",
    ],
)
def test_is_crawler_trap_blocks_known_traps(url: str) -> None:
    assert is_crawler_trap(url) is True


@pytest.mark.parametrize(
    "url",
    [
        "https://hust.edu.vn/",
        "https://hust.edu.vn/vi/news/2026/12/thong-bao.html",
        "https://soict.hust.edu.vn/uploads/2026/05/quyet_dinh.pdf",
        "https://hust.edu.vn/vi/events/2026/12/hoi-thao-ai.html",
        "https://hust.edu.vn/vi/lich-tuan/",
        "https://hust.edu.vn/vi/news?page=2",
        "https://hust.edu.vn/vi/news?page=100",
        "https://hust.edu.vn/vi/news/page/2",
        "https://hust.edu.vn/vi/news?offset=2000",
        "https://hust.edu.vn/vi/news?start=2000",
        "https://hust.edu.vn/vi/news?limit=20",
        "https://hust.edu.vn/vi/news?month=12&year=2026",
        "https://sv-ctt.hust.edu.vn/#/thong-bao?id=5",
        "https://hust.edu.vn/download?id=12",
        "https://hust.edu.vn/sitemap.xml",
        "sitemap.xml",
        "?page=2",
        "https://hust.edu.vn/vi/news/login-guide.html",
        "https://hust.edu.vn/vi/news/share-hoc-bong.html",
        "https://hust.edu.vn/files/print.pdf",
        "https://hust.edu.vn/vi/docs?format=pdf&action=view",
        "https://hust.edu.vn/list?a=1&b=2&c=3&d=4&e=5",
        "https://hust.edu.vn/tin-tuc/tin-tuc/bai-viet.html",
        "https://hust.edu.vn/1/2/3/4/5/6/7/8/9/10",
        "https://csvc.hust.edu.vn/",
        "https://act.hust.edu.vn/en/research/research-products/abc-30.html",
    ],
)
def test_is_crawler_trap_allows_valid_hust_urls(url: str) -> None:
    assert is_crawler_trap(url) is False


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://hust.edu.vn", True),
        ("https://hust.edu.vn/", True),
        ("https://fed.hust.edu.vn/vi", True),
        ("https://fed.hust.edu.vn/vi/", True),
        ("https://act.hust.edu.vn/en", True),
        ("https://act.hust.edu.vn/en/", True),
        ("https://ts.hust.edu.vn/index.html", True),
        ("https://ts.hust.edu.vn/index.php", True),
        ("https://ts.hust.edu.vn/?p=341", False),
        ("https://sv-ctt.hust.edu.vn/#/thong-bao", False),
        ("https://soict.hust.edu.vn/vi/news/bai-viet-1.html", False),
        ("https://hust.edu.vn/uploads/quy-dinh.pdf", False),
        ("", False),
    ],
)
def test_is_hub_url(url: str, expected: bool) -> None:
    assert is_hub_url(url) is expected


def test_is_crawler_trap_length_boundary() -> None:
    base = "https://hust.edu.vn/p/"
    exact_512 = base + ("x" * (512 - len(base)))
    over_512 = base + ("x" * (513 - len(base)))
    assert len(exact_512) == 512
    assert len(over_512) == 513
    assert is_crawler_trap(exact_512) is False
    assert is_crawler_trap(over_512) is True


def test_is_crawler_trap_handles_empty_and_malformed_urls_safely() -> None:
    malformed_inputs: list[Any] = [
        "",
        "   ",
        None,
        12345,
        "http://[::1",
        "https://[invalid-ipv6/path",
        "https://hust.edu.vn:notaport/vi/news",
    ]
    for bad in malformed_inputs:
        result = is_crawler_trap(bad)
        assert result is False


def test_existing_url_utils_behavior_unchanged() -> None:
    assert (
        canonicalize_url("HTTPS://HUST.EDU.VN:443/vi/news/?utm_source=fb&b=2&a=1")
        == "https://hust.edu.vn/vi/news?a=1&b=2"
    )
    assert is_allowed_hust_url("https://soict.hust.edu.vn/uploads/2026/05/quyet_dinh.pdf")
    assert detect_doc_type("https://soict.hust.edu.vn/uploads/2026/05/quyet_dinh.pdf") == "pdf"
    assert clean_filename_to_title("quyet_dinh_2026.pdf") == "quyet dinh 2026"


# ---------------------------------------------------------------------------
# 2. CrawlerSettings extension tests
# ---------------------------------------------------------------------------


def test_crawler_settings_preserves_legacy_defaults_and_adds_new_defaults() -> None:
    settings = CrawlerSettings()
    # 15 legacy defaults
    assert settings.max_pages == 5000
    assert settings.max_depth == 4
    assert settings.download_delay == 1.0
    assert settings.concurrent_requests == 8
    assert settings.tika_base_url == "http://tika:9998"
    assert settings.tika_timeout_seconds == 30.0
    assert settings.max_attachment_bytes == 31457280
    assert settings.search_service_base_url == "http://search-service:8080"
    assert settings.internal_api_key == "changeme_internal_api_key"
    assert settings.spa_domains == DEFAULT_SPA_DOMAINS
    assert settings.allow_insecure_ssl_domains == DEFAULT_ALLOW_INSECURE_SSL_DOMAINS
    assert settings.custom_ca_bundle is None
    assert settings.seed_urls == DEFAULT_SEED_URLS
    assert settings.crawl_interval_minutes == 360
    assert settings.enable_scheduler is False

    # 7 new defaults
    assert settings.global_concurrent_requests == 32
    assert settings.per_domain_concurrent_requests == 3
    assert settings.max_pages_per_subdomain == 500
    assert settings.crawl_workers == 4
    assert settings.tika_concurrency == 6
    assert settings.wave_size == 400
    assert settings.allow_insecure_ssl_fallback_hust is True


def test_crawler_settings_from_env_and_to_dict_roundtrip_new_fields() -> None:
    env_defaults = CrawlerSettings.from_env({})
    assert env_defaults == CrawlerSettings()

    custom = CrawlerSettings.from_env(
        {
            "CONCURRENT_REQUESTS": "8",
            "GLOBAL_CONCURRENT_REQUESTS": "48",
            "PER_DOMAIN_CONCURRENT_REQUESTS": "5",
            "MAX_PAGES_PER_SUBDOMAIN": "0",
            "CRAWL_WORKERS": "6",
            "TIKA_CONCURRENCY": "8",
            "WAVE_SIZE": "600",
            "ALLOW_INSECURE_SSL_FALLBACK_HUST": "false",
        }
    )
    assert custom.concurrent_requests == 8
    assert custom.global_concurrent_requests == 48
    assert custom.per_domain_concurrent_requests == 5
    assert custom.max_pages_per_subdomain == 0
    assert custom.crawl_workers == 6
    assert custom.tika_concurrency == 8
    assert custom.wave_size == 600
    assert custom.allow_insecure_ssl_fallback_hust is False

    serialized = custom.to_dict()
    assert serialized["global_concurrent_requests"] == 48
    assert serialized["per_domain_concurrent_requests"] == 5
    assert serialized["max_pages_per_subdomain"] == 0
    assert serialized["crawl_workers"] == 6
    assert serialized["tika_concurrency"] == 8
    assert serialized["wave_size"] == 600
    assert serialized["allow_insecure_ssl_fallback_hust"] is False

    reconstructed = CrawlerSettings.from_dict(serialized)
    assert reconstructed == custom


def test_crawler_settings_from_dict_backward_compatible_with_legacy_dict() -> None:
    legacy_dict = {
        "max_pages": 2000,
        "max_depth": 3,
        "download_delay": 0.5,
        "concurrent_requests": 8,
        "tika_base_url": "http://localhost:9998",
        "tika_timeout_seconds": 20.0,
        "max_attachment_bytes": 10485760,
        "search_service_base_url": "http://localhost:8080",
        "internal_api_key": "legacy-key",
        "spa_domains": ["sv-ctt.hust.edu.vn"],
        "allow_insecure_ssl_domains": ["ts.hust.edu.vn"],
        "custom_ca_bundle": None,
        "seed_urls": ["https://hust.edu.vn/"],
        "crawl_interval_minutes": 180,
        "enable_scheduler": True,
    }
    restored = CrawlerSettings.from_dict(legacy_dict)
    assert restored.max_pages == 2000
    assert restored.concurrent_requests == 8
    assert restored.enable_scheduler is True
    assert restored.global_concurrent_requests == 32
    assert restored.per_domain_concurrent_requests == 3
    assert restored.max_pages_per_subdomain == 500
    assert restored.crawl_workers == 4
    assert restored.tika_concurrency == 6
    assert restored.wave_size == 400
    assert restored.allow_insecure_ssl_fallback_hust is True


@pytest.mark.parametrize(
    "kwargs",
    [
        {"global_concurrent_requests": 0},
        {"per_domain_concurrent_requests": 0},
        {"max_pages_per_subdomain": -1},
        {"crawl_workers": 0},
        {"tika_concurrency": 0},
        {"wave_size": 0},
    ],
)
def test_crawler_settings_post_init_validation(kwargs: dict[str, int]) -> None:
    with pytest.raises(ValueError):
        CrawlerSettings(**kwargs)  # type: ignore[arg-type]


def test_crawler_settings_from_env_invalid_values() -> None:
    with pytest.raises(ValueError):
        CrawlerSettings.from_env({"GLOBAL_CONCURRENT_REQUESTS": "0"})
    with pytest.raises(ValueError):
        CrawlerSettings.from_env({"MAX_PAGES_PER_SUBDOMAIN": "-5"})
    with pytest.raises(ValueError):
        CrawlerSettings.from_env({"ALLOW_INSECURE_SSL_FALLBACK_HUST": "maybe"})
    with pytest.raises(ValueError):
        CrawlerSettings.from_env({"CRAWL_WORKERS": "abc"})
