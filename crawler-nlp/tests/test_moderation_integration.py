from __future__ import annotations

import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Iterator

import pytest
from scrapy.http import HtmlResponse, Request

import crawler_nlp.build_synonyms as build_synonyms
import crawler_nlp.crawl_sync as crawl_sync
import crawler_nlp.ingest_json as ingest_json
from crawler_nlp.config import CrawlerSettings
from crawler_nlp.crawl_models import CrawledPagePayload, CrawlStatusEvent, DocumentLinkPayload
from crawler_nlp.db import ensure_schema
from crawler_nlp.frontier import _prepare_seed
from crawler_nlp.parallel_crawler import run_parallel_crawl
from crawler_nlp.spider import HustScopeDownloaderMiddleware, HustSpider, extract_html_content
from crawler_nlp.url_utils import compute_doc_id

_SQL_PARAM_OR_ANY_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)\s*=\s*ANY\(%s\)|%s")
_ALTER_ADD_COL_RE = re.compile(
    r"^\s*ALTER\s+TABLE\s+([A-Za-z_][A-Za-z0-9_]*)\s+ADD\s+COLUMN\s+IF\s+NOT\s+EXISTS\s+([A-Za-z_][A-Za-z0-9_]*)\s+(.+?)\s*;?\s*$",
    re.IGNORECASE,
)


class _Cursor:
    def __init__(self, conn: _MemDB) -> None:
        self._conn = conn
        self._cur = conn._sqlite.cursor()

    def __enter__(self) -> _Cursor:
        return self

    def __exit__(self, *_: Any) -> None:
        self._cur.close()

    def _translate(self, sql: str, params: Any = None) -> tuple[str, tuple[Any, ...]]:
        m = _ALTER_ADD_COL_RE.match(sql)
        if m:
            tbl, col, col_def = m.groups()
            cols = {r[1] for r in self._conn._sqlite.execute(f"PRAGMA table_info({tbl})").fetchall()}
            return ("SELECT 1", ()) if col in cols else (f"ALTER TABLE {tbl} ADD COLUMN {col} {col_def}", ())
        translated = (
            sql.replace("DEFAULT NOW()", "DEFAULT CURRENT_TIMESTAMP")
            .replace("BIGSERIAL PRIMARY KEY", "INTEGER PRIMARY KEY AUTOINCREMENT")
            .replace("NOW()", f"'{self._conn._next_now()}'")
        )
        if params is None:
            return translated, ()
        plist = list(params)
        out: list[str] = []
        final: list[Any] = []
        idx = 0
        pidx = 0
        for match in _SQL_PARAM_OR_ANY_RE.finditer(translated):
            out.append(translated[idx : match.start()])
            if match.group(1) is not None:
                seq = list(plist[pidx])
                pidx += 1
                if seq:
                    out.append(f"{match.group(1)} IN ({', '.join('?' for _ in seq)})")
                    final.extend(seq)
                else:
                    out.append("1 = 0")
            else:
                v = plist[pidx]
                final.append(v.isoformat() if isinstance(v, datetime) else v)
                out.append("?")
                pidx += 1
            idx = match.end()
        out.append(translated[idx:])
        return "".join(out), tuple(final)

    def execute(self, sql: str, params: Any = None) -> _Cursor:
        tsql, tparams = self._translate(sql, params)
        self._cur.execute(tsql, tparams)
        return self

    def executemany(self, sql: str, seq: list[Any]) -> _Cursor:
        for p in seq:
            self.execute(sql, p)
        return self

    def fetchone(self) -> Any:
        return self._cur.fetchone()

    def fetchall(self) -> list[Any]:
        return self._cur.fetchall()


class _MemDB:
    def __init__(self) -> None:
        self._sqlite = sqlite3.connect(":memory:")
        self._clock = datetime(2026, 12, 29, 0, 0, 0, tzinfo=timezone.utc)
        ensure_schema(self)

    def _next_now(self) -> str:
        self._clock += timedelta(microseconds=1)
        return self._clock.isoformat()

    def cursor(self) -> _Cursor:
        return _Cursor(self)

    def commit(self) -> None:
        self._sqlite.commit()

    def rollback(self) -> None:
        self._sqlite.rollback()

    def close(self) -> None:
        pass


def test_frontier_prepare_seed_blocks_bad_urls_and_allows_good_urls() -> None:
    bad = _prepare_seed(
        "https://bme.hust.edu.vn/2022/08/29/mostbet-tr-resmi-web-sitesinde-giris",
        default_source="seed",
        default_depth=0,
        default_priority=0,
    )
    assert bad is None

    bad_anchor = _prepare_seed(
        {"url": "https://hust.edu.vn/bai-viet", "anchor_text": "Nhà cái kubet nổ hũ uy tín"},
        default_source="outlink",
        default_depth=1,
        default_priority=0,
    )
    assert bad_anchor is None

    good = _prepare_seed(
        "https://svbk.hust.edu.vn/vi/news/tin-hoat-dong/dai-hoi-doan-khoa-xxxvi.html",
        default_source="seed",
        default_depth=0,
        default_priority=0,
    )
    assert good is not None


def test_spider_and_middleware_emit_moderation_blocked_skip_event() -> None:
    spider = HustSpider(settings=CrawlerSettings(max_depth=1), enable_playwright=False)
    bad_url = "https://bme.hust.edu.vn/2022/09/27/pin-up-casino-skachat-apk"
    req = Request(url=bad_url)

    mw = HustScopeDownloaderMiddleware()
    synthetic = mw.process_request(req)
    assert synthetic is not None
    assert "moderation_blocked" in synthetic.flags

    emitted = list(spider.parse(synthetic))
    assert len(emitted) == 1
    evt = emitted[0]
    assert isinstance(evt, CrawlStatusEvent)
    assert evt.event_type == "skipped"
    assert evt.skip_reason is not None and evt.skip_reason.startswith("moderation_blocked:")

    # Child link extraction skips bad links before queuing
    html = (
        f'<html><body><p>{"Nội dung học thuật Đại học Bách khoa Hà Nội. " * 10}</p>'
        f'<a href="{bad_url}">spam</a>'
        '<a href="https://soict.hust.edu.vn/dao-tao.html">Đào tạo</a>'
        '<a href="https://external-site.example.org/ref">Ref</a>'
        "</body></html>"
    )
    extracted = extract_html_content(html, base_url="https://soict.hust.edu.vn/")
    assert "https://external-site.example.org/ref" in extracted.external_outlinks
    child_reqs = spider._yield_child_links(extracted.links)
    child_urls = [r.url for r in child_reqs]
    assert "https://soict.hust.edu.vn/dao-tao.html" in child_urls
    assert bad_url not in child_urls


def test_upsert_blocks_spam_deletes_bidirectional_links_and_blocks_lucene_sync(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = _MemDB()
    target_url = "https://soict.hust.edu.vn/tuyen-sinh.html"
    target_id = compute_doc_id(target_url)
    spam_url = "https://sce.hust.edu.vn/cam-nang/vip-game-bai-doi-thuong"
    spam_id = compute_doc_id(spam_url)
    good_src_url = "https://soict.hust.edu.vn/home.html"
    good_src_id = compute_doc_id(good_src_url)

    # First insert legitimate target and previously-synced doc that later gets hacked
    assert crawl_sync.upsert_crawled_document(
        doc_id=target_id,
        canonical_url=target_url,
        subdomain="soict.hust.edu.vn",
        doc_type="html",
        title_raw="Tuyển sinh Đại học Bách khoa Hà Nội",
        content_raw="Thông tin tuyển sinh chính thức HUST. " * 10,
        content_hash="1" * 64,
        conn=db,
    ) == "UPSERTED"
    assert crawl_sync.upsert_crawled_document(
        doc_id=good_src_id,
        canonical_url=good_src_url,
        subdomain="soict.hust.edu.vn",
        doc_type="html",
        title_raw="Trang chủ SoICT",
        content_raw="Trường Công nghệ Thông tin và Truyền thông HUST. " * 10,
        content_hash="2" * 64,
        outlinks=[DocumentLinkPayload(target_url=spam_url, target_doc_id=spam_id, anchor_text="old")],
        conn=db,
    ) == "UPSERTED"

    # Now upsert a NEW spam document — must be DELETED (never PENDING_UPSERT) & save NO outlinks
    status = crawl_sync.upsert_crawled_document(
        doc_id=spam_id,
        canonical_url=spam_url,
        subdomain="sce.hust.edu.vn",
        doc_type="html",
        title_raw="Vip game bài đổi thưởng nổ hũ uy tín",
        content_raw="Trang nổ hũ uy tín shbet ok99 nhận code miễn phí. " * 5,
        content_hash="3" * 64,
        outlinks=[DocumentLinkPayload(target_url=target_url, target_doc_id=target_id, anchor_text="casino anchor")],
        conn=db,
    )
    assert status == "MODERATED_REJECTED"

    with db.cursor() as cur:
        cur.execute("SELECT moderation_status, sync_status FROM crawled_documents WHERE doc_id = %s", (spam_id,))
        assert cur.fetchone() == ("REJECTED", "DELETED")
        # Both directions of document_links involving spam_id are removed!
        cur.execute(
            "SELECT COUNT(*) FROM document_links WHERE source_doc_id = %s OR target_doc_id = %s",
            (spam_id, spam_id),
        )
        assert cur.fetchone()[0] == 0

    # A previously SYNCED doc that gets hacked on recrawl -> PENDING_DELETE (even if hash matches!)
    with db.cursor() as cur:
        cur.execute("UPDATE crawled_documents SET sync_status = 'SYNCED' WHERE doc_id = %s", (good_src_id,))
    db.commit()
    hack_status = crawl_sync.upsert_crawled_document(
        doc_id=good_src_id,
        canonical_url=good_src_url,
        subdomain="soict.hust.edu.vn",
        doc_type="html",
        title_raw="Hacked by DarkTeam",
        content_raw="Hacked by DarkTeam Defaced",
        content_hash="2" * 64,
        conn=db,
    )
    assert hack_status == "MODERATED_REJECTED"
    with db.cursor() as cur:
        cur.execute("SELECT moderation_status, sync_status FROM crawled_documents WHERE doc_id = %s", (good_src_id,))
        assert cur.fetchone() == ("REJECTED", "PENDING_DELETE")

    # load_pending_documents_from_db only returns APPROVED docs
    @contextmanager
    def _fake_connect(_dsn: str | None = None) -> Iterator[_MemDB]:
        yield db

    monkeypatch.setattr(ingest_json, "connect_db", _fake_connect)
    pending = ingest_json.load_pending_documents_from_db()
    assert [d.doc_id for d in pending] == [target_id]


def test_build_synonyms_excludes_rejected_and_quarantined_documents(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = _MemDB()
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO crawled_documents (doc_id, canonical_url, subdomain, doc_type, content_segmented, sync_status, moderation_status) VALUES (%s, %s, 'hust.edu.vn', 'html', %s, 'SYNCED', 'APPROVED')",
            ("a" * 64, "https://hust.edu.vn/ok", "sinh_viên đại_học bách_khoa"),
        )
        cur.execute(
            "INSERT INTO crawled_documents (doc_id, canonical_url, subdomain, doc_type, content_segmented, sync_status, moderation_status) VALUES (%s, %s, 'bme.hust.edu.vn', 'html', %s, 'DELETED', 'REJECTED')",
            ("b" * 64, "https://bme.hust.edu.vn/bad", "casino nổ_hũ nhà_cái"),
        )
        cur.execute(
            "INSERT INTO crawled_documents (doc_id, canonical_url, subdomain, doc_type, content_segmented, sync_status, moderation_status) VALUES (%s, %s, 'fami.hust.edu.vn', 'html', %s, 'PENDING_DELETE', 'QUARANTINED')",
            ("c" * 64, "https://fami.hust.edu.vn/q", "kubet shbet đổi_thưởng"),
        )
    db.commit()

    @contextmanager
    def _fake_connect(_dsn: str | None = None) -> Iterator[_MemDB]:
        yield db

    monkeypatch.setattr(build_synonyms, "connect_db", _fake_connect)
    corpus = build_synonyms.load_segmented_corpus_from_db()
    assert corpus == [["sinh_viên", "đại_học", "bách_khoa"]]


def test_parallel_crawler_skips_moderated_leased_url_and_moderated_page() -> None:
    db = _MemDB()
    bad_leased = "https://bme.hust.edu.vn/2022/08/29/mostbet-casino"
    bad_content_url = "https://soict.hust.edu.vn/injected-page.html"
    good_outlink = "https://soict.hust.edu.vn/child.html"

    leased_items = [
        {"doc_id": compute_doc_id(bad_leased), "canonical_url": bad_leased, "subdomain": "bme.hust.edu.vn"},
        {"doc_id": compute_doc_id(bad_content_url), "canonical_url": bad_content_url, "subdomain": "soict.hust.edu.vn"},
    ]
    skipped_calls: list[tuple[list[str], str]] = []
    seeded_calls: list[list[str]] = []
    wave_called = False

    def fake_lease(*args: Any, **kwargs: Any) -> list[dict[str, str]]:
        nonlocal wave_called
        if wave_called:
            return []
        wave_called = True
        return leased_items

    def fake_spider(settings: CrawlerSettings, **kwargs: Any) -> tuple[list[Any], int]:
        assert bad_leased not in kwargs["seeds"]
        payload = CrawledPagePayload(
            doc_id=compute_doc_id(bad_content_url),
            canonical_url=bad_content_url,
            subdomain="soict.hust.edu.vn",
            doc_type="html",
            title_raw="Hacked by DarkTeam",
            content_raw="Hacked by DarkTeam Defaced page",
            content_hash="f" * 64,
            outlinks=(DocumentLinkPayload(target_url=good_outlink, target_doc_id=compute_doc_id(good_outlink)),),
        )
        return [payload], 1

    summary = run_parallel_crawl(
        CrawlerSettings(max_pages=10, crawl_workers=1),
        workers=1,
        waves=1,
        sync=False,
        conn=db,
        spider_runner=fake_spider,
        lease_fn=fake_lease,
        mark_done_fn=lambda *a, **k: 0,
        mark_failed_fn=lambda *a, **k: 0,
        mark_skipped_fn=lambda ids, reason="", **k: skipped_calls.append((list(ids), reason)),
        reclaim_fn=lambda *a, **k: 0,
        release_fn=lambda *a, **k: 0,
        seed_urls_fn=lambda urls, **k: seeded_calls.append(list(urls)) or len(urls),
        known_urls_fn=lambda *a, **k: {},
    )
    assert summary.html_upserted == 0
    assert seeded_calls == []
    assert any(compute_doc_id(bad_leased) in ids and r.startswith("moderation_blocked:") for ids, r in skipped_calls)
    assert any(compute_doc_id(bad_content_url) in ids and r.startswith("moderation_blocked:") for ids, r in skipped_calls)
