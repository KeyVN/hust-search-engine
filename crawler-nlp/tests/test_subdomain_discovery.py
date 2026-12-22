from __future__ import annotations

import asyncio
import json
import re
import sqlite3
import ssl
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Iterator

import httpx
import pytest

import crawler_nlp.subdomain_discovery as sd
from crawler_nlp.subdomain_discovery import (
    CERTSPOTTER_QUERY_URL,
    CRTSH_QUERY_URL,
    HUST_KNOWN_SUBDOMAINS,
    DiscoveredSubdomain,
    discover_subdomains,
    fetch_crtsh_subdomains,
    fetch_crtsh_subdomains_async,
    is_private_or_internal_ip,
    is_valid_hust_subdomain,
    load_db_subdomains,
    probe_subdomains,
    save_discovered_subdomains,
)

_TIMESTAMP_COLUMNS = frozenset({"last_probed_at", "created_at", "updated_at"})
_SQL_PARAM_RE = re.compile(r"%s")
_ALTER_ADD_COL_RE = re.compile(
    r"^\s*ALTER\s+TABLE\s+([A-Za-z_][A-Za-z0-9_]*)\s+ADD\s+COLUMN\s+IF\s+NOT\s+EXISTS\s+([A-Za-z_][A-Za-z0-9_]*)\s+(.+?)\s*;?\s*$",
    re.IGNORECASE,
)


class UndefinedTable(Exception):
    """Test double mimicking psycopg.errors.UndefinedTable."""


class FakePostgresCursor:
    """SQLite-backed cursor emulating psycopg3 parameter and timestamp conventions."""

    def __init__(self, conn: FakePostgresConnection) -> None:
        self._conn = conn
        self._cursor = conn._sqlite.cursor()

    def __enter__(self) -> FakePostgresCursor:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self._cursor.close()

    def _convert_param(self, value: Any) -> Any:
        if isinstance(value, datetime):
            return value.isoformat()
        return value

    def _translate_sql(self, sql: str, params: Any = None) -> tuple[str, tuple[Any, ...]]:
        alter_match = _ALTER_ADD_COL_RE.match(sql)
        if alter_match:
            table_name, col_name, col_def = alter_match.groups()
            existing_cols = {
                row[1]
                for row in self._conn._sqlite.execute(f"PRAGMA table_info({table_name})").fetchall()
            }
            if col_name in existing_cols:
                return "SELECT 1", ()
            return f"ALTER TABLE {table_name} ADD COLUMN {col_name} {col_def}", ()

        translated = sql.replace("DEFAULT NOW()", "DEFAULT CURRENT_TIMESTAMP")
        translated = translated.replace("NOW()", f"'{self._conn._next_now_iso()}'")
        if params is None:
            return translated, ()
        param_list = list(params)
        converted = tuple(self._convert_param(p) for p in param_list)
        translated = _SQL_PARAM_RE.sub("?", translated)
        return translated, converted

    def execute(self, sql: str, params: Any = None) -> FakePostgresCursor:
        translated_sql, converted_params = self._translate_sql(sql, params)
        self._cursor.execute(translated_sql, converted_params)
        return self

    def executemany(self, sql: str, seq_of_params: list[Any]) -> FakePostgresCursor:
        for params in seq_of_params:
            self.execute(sql, params)
        return self

    def _decode_row(self, row: tuple[Any, ...] | None) -> tuple[Any, ...] | None:
        if row is None:
            return None
        col_names = [desc[0] for desc in (self._cursor.description or ())]
        decoded: list[Any] = []
        for col_name, value in zip(col_names, row):
            if col_name in _TIMESTAMP_COLUMNS and isinstance(value, str):
                decoded.append(datetime.fromisoformat(value))
            elif col_name in {"is_alive", "requires_insecure_ssl", "is_spa", "has_sitemap"} and value is not None:
                decoded.append(bool(value))
            else:
                decoded.append(value)
        return tuple(decoded)

    def fetchone(self) -> tuple[Any, ...] | None:
        return self._decode_row(self._cursor.fetchone())

    def fetchall(self) -> list[tuple[Any, ...]]:
        return [
            self._decode_row(row)  # type: ignore[misc]
            for row in self._cursor.fetchall()
        ]


class FakePostgresConnection:
    """In-memory SQLite DB with configurable table subset for testing missing-table safety."""

    def __init__(
        self,
        *,
        create_crawled_documents: bool = True,
        create_document_links: bool = True,
        create_discovered_subdomains: bool = True,
    ) -> None:
        self._sqlite = sqlite3.connect(":memory:")
        self._clock = datetime(2026, 12, 9, 0, 0, 0, tzinfo=timezone.utc)
        self.commit_count = 0
        self.closed = False
        self._init_schema(
            create_crawled_documents=create_crawled_documents,
            create_document_links=create_document_links,
            create_discovered_subdomains=create_discovered_subdomains,
        )

    def _next_now_iso(self) -> str:
        self._clock += timedelta(microseconds=1)
        return self._clock.isoformat()

    def _init_schema(
        self,
        *,
        create_crawled_documents: bool,
        create_document_links: bool,
        create_discovered_subdomains: bool,
    ) -> None:
        if create_crawled_documents:
            self._sqlite.execute(
                """
                CREATE TABLE crawled_documents (
                    doc_id TEXT PRIMARY KEY,
                    canonical_url TEXT UNIQUE NOT NULL,
                    subdomain TEXT NOT NULL
                )
                """
            )
        if create_document_links:
            self._sqlite.execute(
                """
                CREATE TABLE document_links (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source_doc_id TEXT NOT NULL,
                    target_url TEXT NOT NULL
                )
                """
            )
        if create_discovered_subdomains:
            self._sqlite.execute(
                """
                CREATE TABLE discovered_subdomains (
                    subdomain VARCHAR(255) PRIMARY KEY,
                    base_url TEXT NOT NULL,
                    discovery_source VARCHAR(64) NOT NULL,
                    is_alive BOOLEAN NOT NULL DEFAULT TRUE,
                    http_status INT,
                    requires_insecure_ssl BOOLEAN NOT NULL DEFAULT FALSE,
                    is_spa BOOLEAN NOT NULL DEFAULT FALSE,
                    has_sitemap BOOLEAN NOT NULL DEFAULT FALSE,
                    last_probed_at TIMESTAMPTZ,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
        self._sqlite.commit()

    def cursor(self) -> FakePostgresCursor:
        return FakePostgresCursor(self)

    def commit(self) -> None:
        self.commit_count += 1
        self._sqlite.commit()

    def rollback(self) -> None:
        self._sqlite.rollback()

    def close(self) -> None:
        self.closed = True


def test_known_subdomains_seed_completeness_and_validity() -> None:
    expected_seeds = {
        "hust.edu.vn",
        "www.hust.edu.vn",
        "ts.hust.edu.vn",
        "sv-ctt.hust.edu.vn",
        "ctt.hust.edu.vn",
        "ctt-sis.hust.edu.vn",
        "qldt.hust.edu.vn",
        "lms.hust.edu.vn",
        "courses.hust.edu.vn",
        "elearning.hust.edu.vn",
        "soict.hust.edu.vn",
        "sme.hust.edu.vn",
        "seee.hust.edu.vn",
        "scls.hust.edu.vn",
        "smse.hust.edu.vn",
        "sem.hust.edu.vn",
        "fpt.hust.edu.vn",
        "fed.hust.edu.vn",
        "fami.hust.edu.vn",
        "sep.hust.edu.vn",
        "fl.hust.edu.vn",
        "sofl.hust.edu.vn",
        "sami.hust.edu.vn",
        "see.hust.edu.vn",
        "sbft.hust.edu.vn",
        "sce.hust.edu.vn",
        "itep.hust.edu.vn",
        "sie.hust.edu.vn",
        "sis.hust.edu.vn",
        "ctsv.hust.edu.vn",
        "dt.hust.edu.vn",
        "daotao.hust.edu.vn",
        "sdh.hust.edu.vn",
        "qlkh.hust.edu.vn",
        "htdn.hust.edu.vn",
        "htqt.hust.edu.vn",
        "tccb.hust.edu.vn",
        "khtc.hust.edu.vn",
        "csvc.hust.edu.vn",
        "ccpr.hust.edu.vn",
        "bkjobs.hust.edu.vn",
        "career.hust.edu.vn",
        "act.hust.edu.vn",
        "inest.hust.edu.vn",
        "cns.hust.edu.vn",
        "cri.hust.edu.vn",
        "oisp.hust.edu.vn",
        "library.hust.edu.vn",
        "dlib.hust.edu.vn",
        "elibs.hust.edu.vn",
        "jsit.hust.edu.vn",
        "jse.hust.edu.vn",
        "journal.hust.edu.vn",
        "bk-holdings.hust.edu.vn",
        "bkholdings.hust.edu.vn",
        "alumni.hust.edu.vn",
        "research.hust.edu.vn",
        "news.hust.edu.vn",
        "portal.hust.edu.vn",
        "doan.hust.edu.vn",
        "congdoan.hust.edu.vn",
        "ict.hust.edu.vn",
        "fintech.hust.edu.vn",
        "csv.hust.edu.vn",
        "bkoffice.hust.edu.vn",
        "bksign.hust.edu.vn",
        "tsa.hust.edu.vn",
        "ctt-daotao.hust.edu.vn",
        "svbk.hust.edu.vn",
        "e.hust.edu.vn",
        "asso.hust.edu.vn",
        "ts-hn.hust.edu.vn",
        "work.hust.edu.vn",
    }
    assert isinstance(HUST_KNOWN_SUBDOMAINS, tuple)
    assert len(HUST_KNOWN_SUBDOMAINS) == len(set(HUST_KNOWN_SUBDOMAINS))
    assert expected_seeds.issubset(set(HUST_KNOWN_SUBDOMAINS))
    assert all(is_valid_hust_subdomain(host) for host in HUST_KNOWN_SUBDOMAINS)


@pytest.mark.parametrize(
    ("hostname", "expected"),
    [
        ("hust.edu.vn", True),
        ("soict.hust.edu.vn", True),
        ("a.b.soict.hust.edu.vn", True),
        ("SV-CTT.HUST.EDU.VN.", True),
        ("  library.hust.edu.vn  ", True),
        ("*.hust.edu.vn", False),
        ("*.soict.hust.edu.vn", False),
        ("*.*.hust.edu.vn", False),
        ("", False),
        ("   ", False),
        (".hust.edu.vn", False),
        ("bad..hust.edu.vn", False),
        ("-bad.hust.edu.vn", False),
        ("bad-.hust.edu.vn", False),
        ("evil-hust.edu.vn", False),
        ("hust.edu.vn.evil.com", False),
        ("google.com", False),
        ("https://soict.hust.edu.vn", False),
        ("soict.hust.edu.vn:443", False),
        ("admin@soict.hust.edu.vn", False),
        ("_acme-challenge.hust.edu.vn", False),
    ],
)
def test_is_valid_hust_subdomain(hostname: str, expected: bool) -> None:
    assert is_valid_hust_subdomain(hostname) is expected


@pytest.mark.parametrize(
    ("ip_str", "expected"),
    [
        ("127.0.0.1", True),
        ("127.0.1.1", True),
        ("10.0.0.1", True),
        ("172.16.0.1", True),
        ("172.31.255.254", True),
        ("192.168.1.1", True),
        ("169.254.169.254", True),
        ("224.0.0.1", True),
        ("0.0.0.0", True),
        ("240.0.0.1", True),
        ("255.255.255.255", True),
        ("100.64.0.1", True),
        ("::1", True),
        ("::", True),
        ("fe80::1", True),
        ("fc00::1", True),
        ("ff02::1", True),
        ("::ffff:127.0.0.1", True),
        ("::ffff:10.0.0.5", True),
        ("", True),
        ("not-an-ip", True),
        ("202.191.56.60", False),
        ("8.8.8.8", False),
        ("1.1.1.1", False),
        ("2001:df0:2fc::1", False),
    ],
)
def test_is_private_or_internal_ip(ip_str: str, expected: bool) -> None:
    assert is_private_or_internal_ip(ip_str) is expected


def test_fetch_crtsh_subdomains_sync_and_async_parse_multiline_and_wildcards() -> None:
    seen_urls: list[str] = []
    payload = [
        {
            "common_name": "*.oisp.hust.edu.vn",
            "name_value": "soict.hust.edu.vn\n*.lms.hust.edu.vn\n*.*.bad.hust.edu.vn\nevil.com\nhttps://bad.url",
        },
        {
            "common_name": "MAIL.HUST.EDU.VN.",
            "name_value": "*.hust.edu.vn\nuser@hust.edu.vn\n_dmarc.hust.edu.vn\nhust.edu.vn.attacker.com",
        },
        "unexpected-non-dict-row",
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        return httpx.Response(200, json=payload)

    with httpx.Client(transport=httpx.MockTransport(handler)) as sync_client:
        sync_result = fetch_crtsh_subdomains(client=sync_client)

    async def _run_async() -> set[str]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as async_client:
            return await fetch_crtsh_subdomains_async(client=async_client)

    async_result = asyncio.run(_run_async())

    expected = {
        "hust.edu.vn",
        "oisp.hust.edu.vn",
        "soict.hust.edu.vn",
        "lms.hust.edu.vn",
    }
    assert sync_result == expected
    assert async_result == expected
    assert "mail.hust.edu.vn" not in sync_result
    assert seen_urls == [CRTSH_QUERY_URL, CRTSH_QUERY_URL]


@pytest.mark.parametrize("mode", ["timeout", "http_500", "invalid_json", "non_list_json"])
def test_fetch_crtsh_subdomains_failures_return_empty_set(
    mode: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sd.time, "sleep", lambda _s: None)

    async def _no_sleep(_s: float) -> None:
        return None

    monkeypatch.setattr(sd.asyncio, "sleep", _no_sleep)

    def handler(request: httpx.Request) -> httpx.Response:
        if mode == "timeout":
            raise httpx.ReadTimeout("crt.sh timed out", request=request)
        if mode == "http_500":
            return httpx.Response(503, text="Service Unavailable")
        if mode == "invalid_json":
            return httpx.Response(200, content=b"{invalid json")
        return httpx.Response(200, json={"status": "error"})

    with httpx.Client(transport=httpx.MockTransport(handler)) as sync_client:
        assert fetch_crtsh_subdomains(timeout_seconds=1.0, client=sync_client) == set()

    async def _run_async() -> set[str]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as async_client:
            return await fetch_crtsh_subdomains_async(timeout_seconds=1.0, client=async_client)

    assert asyncio.run(_run_async()) == set()


def test_fetch_crtsh_retries_and_falls_back_to_certspotter_on_502(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sync_sleeps: list[float] = []
    async_sleeps: list[float] = []
    monkeypatch.setattr(sd.time, "sleep", lambda s: sync_sleeps.append(s))

    async def _fake_async_sleep(s: float) -> None:
        async_sleeps.append(s)

    monkeypatch.setattr(sd.asyncio, "sleep", _fake_async_sleep)

    calls: list[str] = []
    certspotter_payload = [
        {"dns_names": ["*.fintech.hust.edu.vn", "csv.hust.edu.vn", "evil.example.com"]},
        {"dns_names": ["fintech.hust.edu.vn", "TSA.HUST.EDU.VN.", "*.*.bad.hust.edu.vn"]},
        "not-a-dict",
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        calls.append(url)
        if url == CRTSH_QUERY_URL:
            return httpx.Response(502, text="Bad Gateway")
        if url == CERTSPOTTER_QUERY_URL:
            return httpx.Response(200, json=certspotter_payload)
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(handler)) as sync_client:
        sync_result = fetch_crtsh_subdomains(client=sync_client)

    assert sync_result == {"fintech.hust.edu.vn", "csv.hust.edu.vn", "tsa.hust.edu.vn"}
    assert sync_sleeps == [1.0, 2.0]
    assert calls == [CRTSH_QUERY_URL, CRTSH_QUERY_URL, CRTSH_QUERY_URL, CERTSPOTTER_QUERY_URL]

    calls.clear()

    async def _run_async() -> set[str]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as async_client:
            return await fetch_crtsh_subdomains_async(client=async_client)

    async_result = asyncio.run(_run_async())
    assert async_result == {"fintech.hust.edu.vn", "csv.hust.edu.vn", "tsa.hust.edu.vn"}
    assert async_sleeps == [1.0, 2.0]
    assert calls == [CRTSH_QUERY_URL, CRTSH_QUERY_URL, CRTSH_QUERY_URL, CERTSPOTTER_QUERY_URL]


def test_load_db_subdomains_combines_all_tables_and_filters_scope() -> None:
    db = FakePostgresConnection()
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO crawled_documents (doc_id, canonical_url, subdomain) VALUES (%s, %s, %s)",
            ("1" * 64, "https://soict.hust.edu.vn/", "SOICT.HUST.EDU.VN"),
        )
        cur.execute(
            "INSERT INTO crawled_documents (doc_id, canonical_url, subdomain) VALUES (%s, %s, %s)",
            ("2" * 64, "https://bad.com/", "bad.com"),
        )
        cur.execute(
            "INSERT INTO document_links (source_doc_id, target_url) VALUES (%s, %s)",
            ("1" * 64, "https://ctt.hust.edu.vn:8443/home?id=1"),
        )
        cur.execute(
            "INSERT INTO document_links (source_doc_id, target_url) VALUES (%s, %s)",
            ("1" * 64, "https://external.example.org/hust.edu.vn"),
        )
        cur.execute(
            """
            INSERT INTO discovered_subdomains (subdomain, base_url, discovery_source, is_alive)
            VALUES (%s, %s, %s, %s)
            """,
            ("library.hust.edu.vn", "https://library.hust.edu.vn/", "crtsh", True),
        )
    db.commit()

    found = load_db_subdomains(conn=db)
    assert found == {"soict.hust.edu.vn", "ctt.hust.edu.vn", "library.hust.edu.vn"}


def test_load_db_subdomains_handles_missing_tables_and_dsn_safely(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    partial_db = FakePostgresConnection(
        create_crawled_documents=True,
        create_document_links=False,
        create_discovered_subdomains=False,
    )
    with partial_db.cursor() as cur:
        cur.execute(
            "INSERT INTO crawled_documents (doc_id, canonical_url, subdomain) VALUES (%s, %s, %s)",
            ("3" * 64, "https://sme.hust.edu.vn/", "sme.hust.edu.vn"),
        )
    partial_db.commit()

    @contextmanager
    def fake_connect_db(dsn: str | None = None) -> Iterator[FakePostgresConnection]:
        assert dsn == "postgresql://test"
        yield partial_db

    monkeypatch.setattr(sd, "connect_db", fake_connect_db)
    assert load_db_subdomains(dsn="postgresql://test") == {"sme.hust.edu.vn"}

    class MissingTableCursor:
        def __enter__(self) -> MissingTableCursor:
            return self

        def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
            return None

        def execute(self, sql: str, params: Any = None) -> None:
            raise UndefinedTable('relation "discovered_subdomains" does not exist')

        def executemany(self, sql: str, seq_of_params: list[Any]) -> None:
            raise UndefinedTable('relation "discovered_subdomains" does not exist')

        def fetchall(self) -> list[tuple[Any, ...]]:
            return []

    class MissingTableConn:
        def cursor(self) -> MissingTableCursor:
            return MissingTableCursor()

    assert load_db_subdomains(conn=MissingTableConn()) == set()
    assert (
        save_discovered_subdomains(
            [
                DiscoveredSubdomain(
                    subdomain="soict.hust.edu.vn",
                    base_url="https://soict.hust.edu.vn/",
                    discovery_source="seed",
                    is_alive=True,
                    http_status=200,
                )
            ],
            conn=MissingTableConn(),
        )
        == 0
    )


def test_probe_subdomains_https_ssl_fallback_http_fallback_and_dns_ssrf() -> None:
    requested_urls: list[tuple[bool, str]] = []

    def dns_resolver(host: str) -> list[str]:
        mapping = {
            "soict.hust.edu.vn": ["202.191.56.60"],
            "ts.hust.edu.vn": ["202.191.56.61"],
            "legacy.hust.edu.vn": ["202.191.56.62"],
            "upgrade.hust.edu.vn": ["202.191.56.63"],
            "dead.hust.edu.vn": ["202.191.56.64"],
            "down503.hust.edu.vn": ["202.191.56.65"],
            "local.hust.edu.vn": ["127.0.0.1"],
            "mixed.hust.edu.vn": ["202.191.56.66", "10.0.0.8"],
        }
        if host == "nxdomain.hust.edu.vn":
            raise OSError("Name or service not known")
        return mapping.get(host, [])

    def make_client(*, verify: bool = True, timeout: float = 8.0) -> httpx.AsyncClient:
        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            requested_urls.append((verify, url))
            host = request.url.host
            scheme = request.url.scheme

            if host == "soict.hust.edu.vn":
                return httpx.Response(200, text="OK")

            if host == "ts.hust.edu.vn":
                if verify:
                    try:
                        raise ssl.SSLCertVerificationError(1, "unable to get local issuer certificate")
                    except ssl.SSLCertVerificationError as ssl_exc:
                        raise httpx.ConnectError(
                            "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed",
                            request=request,
                        ) from ssl_exc
                return httpx.Response(200, text="OK insecure")

            if host == "legacy.hust.edu.vn":
                if scheme == "https":
                    raise httpx.ConnectError("Connection refused on 443", request=request)
                return httpx.Response(200, text="HTTP OK")

            if host == "upgrade.hust.edu.vn":
                if scheme == "https" and request.url.path == "/":
                    raise httpx.ConnectError("Connection refused on 443", request=request)
                if scheme == "http":
                    return httpx.Response(301, headers={"Location": "https://upgrade.hust.edu.vn/home"})
                return httpx.Response(200, text="Upgraded")

            if host == "dead.hust.edu.vn":
                raise httpx.ConnectTimeout("Timed out", request=request)

            if host == "down503.hust.edu.vn":
                return httpx.Response(503, text="Backend unavailable")

            raise AssertionError(f"Unexpected request to {url}")

        return httpx.AsyncClient(transport=httpx.MockTransport(handler), verify=verify, timeout=timeout)

    candidates = [
        "soict.hust.edu.vn",
        "ts.hust.edu.vn",
        "legacy.hust.edu.vn",
        "upgrade.hust.edu.vn",
        "dead.hust.edu.vn",
        "down503.hust.edu.vn",
        "local.hust.edu.vn",
        "mixed.hust.edu.vn",
        "nxdomain.hust.edu.vn",
        "*.wildcard.hust.edu.vn",
        "evil.com",
    ]
    sources = {
        "soict.hust.edu.vn": "seed",
        "ts.hust.edu.vn": "seed",
        "legacy.hust.edu.vn": "crtsh",
    }

    results = asyncio.run(
        probe_subdomains(
            candidates,
            sources=sources,
            concurrency=4,
            dns_resolver=dns_resolver,
            http_client_factory=make_client,
        )
    )

    by_host = {r.subdomain: r for r in results}
    assert set(by_host) == {
        "soict.hust.edu.vn",
        "ts.hust.edu.vn",
        "legacy.hust.edu.vn",
        "upgrade.hust.edu.vn",
        "dead.hust.edu.vn",
        "down503.hust.edu.vn",
        "local.hust.edu.vn",
        "mixed.hust.edu.vn",
        "nxdomain.hust.edu.vn",
    }

    assert by_host["soict.hust.edu.vn"] == DiscoveredSubdomain(
        subdomain="soict.hust.edu.vn",
        base_url="https://soict.hust.edu.vn/",
        discovery_source="seed",
        is_alive=True,
        http_status=200,
        requires_insecure_ssl=False,
        resolved_ips=("202.191.56.60",),
        error=None,
    )
    assert by_host["ts.hust.edu.vn"].is_alive is True
    assert by_host["ts.hust.edu.vn"].requires_insecure_ssl is True
    assert by_host["ts.hust.edu.vn"].base_url == "https://ts.hust.edu.vn/"
    assert by_host["ts.hust.edu.vn"].http_status == 200

    assert by_host["legacy.hust.edu.vn"].is_alive is True
    assert by_host["legacy.hust.edu.vn"].base_url == "http://legacy.hust.edu.vn/"
    assert by_host["legacy.hust.edu.vn"].requires_insecure_ssl is False
    assert by_host["legacy.hust.edu.vn"].discovery_source == "crtsh"

    assert by_host["upgrade.hust.edu.vn"].is_alive is True
    assert by_host["upgrade.hust.edu.vn"].base_url == "https://upgrade.hust.edu.vn/"

    assert by_host["dead.hust.edu.vn"].is_alive is False
    assert by_host["dead.hust.edu.vn"].base_url == ""
    assert by_host["dead.hust.edu.vn"].error is not None

    assert by_host["down503.hust.edu.vn"].is_alive is False
    assert by_host["down503.hust.edu.vn"].http_status == 503

    assert by_host["local.hust.edu.vn"].is_alive is False
    assert by_host["local.hust.edu.vn"].resolved_ips == ("127.0.0.1",)
    assert "private or internal" in (by_host["local.hust.edu.vn"].error or "").lower()

    assert by_host["mixed.hust.edu.vn"].is_alive is False
    assert by_host["mixed.hust.edu.vn"].resolved_ips == ("202.191.56.66", "10.0.0.8")

    assert by_host["nxdomain.hust.edu.vn"].is_alive is False
    assert by_host["nxdomain.hust.edu.vn"].resolved_ips == ()

    probed_urls = [url for _, url in requested_urls]
    assert not any("local.hust.edu.vn" in u for u in probed_urls)
    assert not any("mixed.hust.edu.vn" in u for u in probed_urls)
    assert not any("nxdomain.hust.edu.vn" in u for u in probed_urls)


def test_probe_subdomains_redirects_scoped_to_hust_and_loop_safe() -> None:
    visited_urls: list[str] = []

    async def async_dns_resolver(host: str) -> list[str]:
        if host == "internal-redir.hust.edu.vn":
            return ["192.168.10.20"]
        return ["202.191.56.90"]

    def make_client(*, verify: bool = True, timeout: float = 8.0) -> httpx.AsyncClient:
        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            visited_urls.append(url)
            host = request.url.host

            if host == "dt.hust.edu.vn":
                return httpx.Response(301, headers={"Location": "https://ctt.hust.edu.vn/portal"})
            if host == "ctt.hust.edu.vn":
                return httpx.Response(200, text="Portal OK")
            if host == "mail.hust.edu.vn":
                return httpx.Response(302, headers={"Location": "https://login.microsoftonline.com/common"})
            if host == "loop.hust.edu.vn":
                if request.url.path == "/":
                    return httpx.Response(302, headers={"Location": "/next"})
                return httpx.Response(302, headers={"Location": "/"})
            if host == "ssrf-redir.hust.edu.vn":
                return httpx.Response(302, headers={"Location": "https://internal-redir.hust.edu.vn/"})
            raise AssertionError(f"Forbidden request sent to {url}")

        return httpx.AsyncClient(transport=httpx.MockTransport(handler), verify=verify, timeout=timeout)

    results = asyncio.run(
        probe_subdomains(
            [
                "dt.hust.edu.vn",
                "mail.hust.edu.vn",
                "loop.hust.edu.vn",
                "ssrf-redir.hust.edu.vn",
            ],
            dns_resolver=async_dns_resolver,
            http_client_factory=make_client,
        )
    )
    by_host = {r.subdomain: r for r in results}

    assert by_host["dt.hust.edu.vn"].is_alive is True
    assert by_host["dt.hust.edu.vn"].http_status == 200
    assert by_host["dt.hust.edu.vn"].base_url == "https://dt.hust.edu.vn/"

    assert by_host["mail.hust.edu.vn"].is_alive is True
    assert by_host["mail.hust.edu.vn"].http_status == 302
    assert not any("microsoftonline.com" in u for u in visited_urls)

    assert by_host["loop.hust.edu.vn"].is_alive is True
    assert by_host["loop.hust.edu.vn"].http_status == 302

    assert by_host["ssrf-redir.hust.edu.vn"].is_alive is False
    assert not any("internal-redir.hust.edu.vn" in u for u in visited_urls)


def test_probe_subdomains_runs_concurrently() -> None:
    in_flight = 0
    max_in_flight = 0

    async def slow_dns(host: str) -> list[str]:
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        await asyncio.sleep(0.03)
        in_flight -= 1
        return ["202.191.56.100"]

    def make_client(*, verify: bool = True, timeout: float = 8.0) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.MockTransport(lambda req: httpx.Response(200, text="ok")),
            verify=verify,
            timeout=timeout,
        )

    hosts = [f"s{i}.hust.edu.vn" for i in range(8)]
    results = asyncio.run(
        probe_subdomains(
            hosts,
            concurrency=4,
            dns_resolver=slow_dns,
            http_client_factory=make_client,
        )
    )
    assert len(results) == 8
    assert all(r.is_alive for r in results)
    assert 2 <= max_in_flight <= 4


def test_save_and_discover_subdomains_upsert_and_missing_table_autocreate() -> None:
    db = FakePostgresConnection(
        create_crawled_documents=True,
        create_document_links=True,
        create_discovered_subdomains=False,
    )
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO crawled_documents (doc_id, canonical_url, subdomain) VALUES (%s, %s, %s)",
            ("a" * 64, "https://fromdb.hust.edu.vn/", "fromdb.hust.edu.vn"),
        )
        cur.execute(
            "INSERT INTO document_links (source_doc_id, target_url) VALUES (%s, %s)",
            ("a" * 64, "https://fromlinks.hust.edu.vn/doc.pdf"),
        )
    db.commit()

    crtsh_payload = [
        {"name_value": "fromcrt.hust.edu.vn\n*.fromdb.hust.edu.vn"},
    ]

    def crtsh_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=crtsh_payload)

    def dns_resolver(host: str) -> list[str]:
        if host in {"fromdb.hust.edu.vn", "fromlinks.hust.edu.vn", "fromcrt.hust.edu.vn", "extra.hust.edu.vn", "soict.hust.edu.vn"}:
            return ["202.191.56.55"]
        raise OSError("NXDOMAIN")

    def http_factory(*, verify: bool = True, timeout: float = 8.0) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.MockTransport(lambda req: httpx.Response(200, text="ok")),
            verify=verify,
            timeout=timeout,
        )

    with httpx.Client(transport=httpx.MockTransport(crtsh_handler)) as crtsh_client:
        results = discover_subdomains(
            include_crtsh=True,
            include_db=True,
            include_known=True,
            extra_subdomains=["https://extra.hust.edu.vn/path", "evil.com"],
            concurrency=8,
            timeout_seconds=5.0,
            conn=db,
            persist=True,
            crtsh_client=crtsh_client,
            dns_resolver=dns_resolver,
            http_client_factory=http_factory,
        )

    by_host = {r.subdomain: r for r in results}
    assert by_host["soict.hust.edu.vn"].is_alive is True
    assert by_host["soict.hust.edu.vn"].discovery_source == "seed"
    assert by_host["fromdb.hust.edu.vn"].discovery_source == "db,crtsh"
    assert by_host["fromlinks.hust.edu.vn"].discovery_source == "db"
    assert by_host["fromcrt.hust.edu.vn"].discovery_source == "crtsh"
    assert by_host["extra.hust.edu.vn"].discovery_source == "manual"
    assert "evil.com" not in by_host

    with db.cursor() as cur:
        cur.execute(
            "SELECT subdomain, base_url, discovery_source, is_alive, http_status FROM discovered_subdomains"
        )
        rows = {row[0]: row for row in cur.fetchall()}

    assert len(rows) == len(results)
    assert rows["fromdb.hust.edu.vn"][1] == "https://fromdb.hust.edu.vn/"
    assert rows["fromdb.hust.edu.vn"][2] == "db,crtsh"
    assert rows["fromdb.hust.edu.vn"][3] is True
    assert rows["fromdb.hust.edu.vn"][4] == 200

    with db.cursor() as cur:
        cur.execute(
            "UPDATE discovered_subdomains SET is_spa = TRUE, has_sitemap = TRUE WHERE subdomain = %s",
            ("fromdb.hust.edu.vn",),
        )
    db.commit()

    upserted = save_discovered_subdomains(
        [
            DiscoveredSubdomain(
                subdomain="fromdb.hust.edu.vn",
                base_url="http://fromdb.hust.edu.vn/",
                discovery_source="crtsh",
                is_alive=True,
                http_status=301,
                requires_insecure_ssl=False,
            )
        ],
        conn=db,
    )
    assert upserted == 1

    with db.cursor() as cur:
        cur.execute(
            "SELECT base_url, discovery_source, http_status, is_spa, has_sitemap FROM discovered_subdomains WHERE subdomain = %s",
            ("fromdb.hust.edu.vn",),
        )
        updated_row = cur.fetchone()

    assert updated_row == ("http://fromdb.hust.edu.vn/", "crtsh", 301, True, True)


def test_probe_ssl_then_http_fallback_dns_timeout_and_empty_inputs() -> None:
    assert asyncio.run(probe_subdomains([])) == []
    assert save_discovered_subdomains([]) == 0

    async def dns_resolver(host: str) -> list[str]:
        if host == "slowdns.hust.edu.vn":
            await asyncio.sleep(0.2)
            return ["202.191.56.1"]
        return ["202.191.56.2"]

    def make_client(*, verify: bool = True, timeout: float = 8.0) -> httpx.AsyncClient:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "ssl-then-http.hust.edu.vn":
                if request.url.scheme == "https":
                    if verify:
                        raise httpx.ConnectError("SSL: CERTIFICATE_VERIFY_FAILED", request=request)
                    raise httpx.ConnectError("Connection reset on insecure HTTPS", request=request)
                return httpx.Response(200, text="HTTP fallback ok")
            return httpx.Response(200, text="ok")

        return httpx.AsyncClient(transport=httpx.MockTransport(handler), verify=verify, timeout=timeout)

    results = asyncio.run(
        probe_subdomains(
            ["ssl-then-http.hust.edu.vn", "slowdns.hust.edu.vn"],
            dns_timeout=0.05,
            dns_resolver=dns_resolver,
            http_client_factory=make_client,
        )
    )
    by_host = {r.subdomain: r for r in results}

    assert by_host["ssl-then-http.hust.edu.vn"].is_alive is True
    assert by_host["ssl-then-http.hust.edu.vn"].base_url == "http://ssl-then-http.hust.edu.vn/"
    assert by_host["ssl-then-http.hust.edu.vn"].requires_insecure_ssl is False

    assert by_host["slowdns.hust.edu.vn"].is_alive is False
    assert "timed out" in (by_host["slowdns.hust.edu.vn"].error or "").lower()


def test_discover_subdomains_monkeypatched_crtsh_no_persist_and_cli(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(
        sd,
        "fetch_crtsh_subdomains",
        lambda timeout_seconds=15.0, client=None: {"ctonly.hust.edu.vn"},
    )
    monkeypatch.setattr(sd, "load_db_subdomains", lambda dsn=None, conn=None: set())

    results = discover_subdomains(
        include_crtsh=True,
        include_db=True,
        include_known=False,
        extra_subdomains=["extra-cli.hust.edu.vn"],
        persist=False,
        dns_resolver=lambda h: ["202.191.56.77"],
        http_client_factory=lambda **kw: httpx.AsyncClient(
            transport=httpx.MockTransport(lambda req: httpx.Response(200, text="ok")),
            **kw,
        ),
    )
    assert [r.subdomain for r in results] == ["ctonly.hust.edu.vn", "extra-cli.hust.edu.vn"]

    monkeypatch.setattr(sd, "discover_subdomains", lambda **kw: results)
    exit_code = sd.main(["--no-db", "--extra", "extra-cli.hust.edu.vn"])
    captured = capsys.readouterr()
    assert exit_code == 0
    assert "Discovered 2 subdomains (2 alive)." in captured.out


def test_discover_subdomains_filters_technical_prefixes_but_keeps_cms(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        sd,
        "fetch_crtsh_subdomains",
        lambda timeout_seconds=15.0, client=None: {
            "api.giving.hust.edu.vn",
            "api-uat.giving.hust.edu.vn",
            "sso.giving.hust.edu.vn",
            "login.icech.hust.edu.vn",
            "hust-dev.hust.edu.vn",
            "cms.tsdtlt.hust.edu.vn",
            "contest.hust.edu.vn",
        },
    )
    monkeypatch.setattr(sd, "load_db_subdomains", lambda dsn=None, conn=None: set())

    results = discover_subdomains(
        include_crtsh=True,
        include_db=False,
        include_known=False,
        extra_subdomains=["mail.hust.edu.vn", "bkoffice-api.hust.edu.vn", "soict.hust.edu.vn"],
        persist=False,
        dns_resolver=lambda h: ["202.191.56.77"],
        http_client_factory=lambda **kw: httpx.AsyncClient(
            transport=httpx.MockTransport(lambda req: httpx.Response(200, text="ok")),
            **kw,
        ),
    )
    assert {r.subdomain for r in results} == {
        "cms.tsdtlt.hust.edu.vn",
        "contest.hust.edu.vn",
        "soict.hust.edu.vn",
    }
