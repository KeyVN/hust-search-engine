from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
import pytest

from crawler_nlp.db import ensure_schema
from crawler_nlp.moderate_docs import format_audit_report, run_moderation_audit
from crawler_nlp.url_utils import compute_doc_id

_SQL_PARAM_OR_ANY_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)\s*=\s*ANY\(%s\)|%s")
_ALTER_ADD_COL_RE = re.compile(
    r"^\s*ALTER\s+TABLE\s+([A-Za-z_][A-Za-z0-9_]*)\s+ADD\s+COLUMN\s+IF\s+NOT\s+EXISTS\s+([A-Za-z_][A-Za-z0-9_]*)\s+(.+?)\s*;?\s*$",
    re.IGNORECASE,
)


class _Cursor:
    def __init__(self, conn: _FakeDB) -> None:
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

    def fetchone(self) -> Any:
        return self._cur.fetchone()

    def fetchall(self) -> list[Any]:
        return self._cur.fetchall()


class _FakeDB:
    def __init__(self) -> None:
        self._sqlite = sqlite3.connect(":memory:")
        self._clock = datetime(2026, 12, 29, 0, 0, 0, tzinfo=timezone.utc)
        self.commits = 0
        ensure_schema(self)

    def _next_now(self) -> str:
        self._clock += timedelta(microseconds=1)
        return self._clock.isoformat()

    def cursor(self) -> _Cursor:
        return _Cursor(self)

    def commit(self) -> None:
        self.commits += 1
        self._sqlite.commit()

    def rollback(self) -> None:
        self._sqlite.rollback()

    def close(self) -> None:
        self._sqlite.close()


def _seed_sample_db() -> tuple[_FakeDB, dict[str, str]]:
    db = _FakeDB()
    urls = {
        "good": "https://soict.hust.edu.vn/dao-tao/cntt.html",
        "good_target": "https://soict.hust.edu.vn/tuyen-sinh.html",
        "spam": "https://bme.hust.edu.vn/2022/08/29/mostbet-tr-resmi-web-sitesinde-giris",
        "injected": "https://congnghegiaoduc.hust.edu.vn/",
        "frontier_bad": "https://bme.hust.edu.vn/2022/09/27/pin-up-casino-skachat-apk",
        "frontier_good": "https://soict.hust.edu.vn/nghiencuu.html",
    }
    ids = {k: compute_doc_id(v) for k, v in urls.items()}
    with db.cursor() as cur:
        cur.execute(
            """
            INSERT INTO crawled_documents (doc_id, canonical_url, subdomain, doc_type, title_raw, content_raw, content_hash, sync_status)
            VALUES (%s, %s, %s, 'html', %s, %s, %s, 'SYNCED')
            """,
            (ids["good"], urls["good"], "soict.hust.edu.vn", "Đào tạo CNTT HUST", "Chương trình đào tạo Đại học Bách khoa Hà Nội cho sinh viên.", "a" * 64),
        )
        cur.execute(
            """
            INSERT INTO crawled_documents (doc_id, canonical_url, subdomain, doc_type, title_raw, content_raw, inlink_text_raw, content_hash, sync_status)
            VALUES (%s, %s, %s, 'html', %s, %s, %s, %s, 'SYNCED')
            """,
            (ids["good_target"], urls["good_target"], "soict.hust.edu.vn", "Tuyển sinh HUST", "Thông tin tuyển sinh Đại học Bách khoa Hà Nội.", "old spam anchor", "b" * 64),
        )
        cur.execute(
            """
            INSERT INTO crawled_documents (doc_id, canonical_url, subdomain, doc_type, title_raw, content_raw, content_hash, sync_status)
            VALUES (%s, %s, %s, 'html', %s, %s, %s, 'SYNCED')
            """,
            (ids["spam"], urls["spam"], "bme.hust.edu.vn", "Mostbet Casino Giriş", "Mostbet bahis kumarhane slotlar online casino bonus 2024. " * 5, "c" * 64),
        )
        cur.execute(
            """
            INSERT INTO crawled_documents (doc_id, canonical_url, subdomain, doc_type, title_raw, content_raw, content_hash, sync_status)
            VALUES (%s, %s, %s, 'html', %s, %s, %s, 'SYNCED')
            """,
            (ids["injected"], urls["injected"], "congnghegiaoduc.hust.edu.vn", "Khoa KH&CN Giáo dục", "kubet Kubet shbet.is Xét tuyển tài năng Đại học Bách khoa Hà Nội HUST.", "d" * 64),
        )
        # Links in BOTH directions involving spam doc + one legitimate link
        cur.execute(
            "INSERT INTO document_links (source_doc_id, target_doc_id, target_url, anchor_text) VALUES (%s, %s, %s, %s)",
            (ids["spam"], ids["good_target"], urls["good_target"], "old spam anchor"),
        )
        cur.execute(
            "INSERT INTO document_links (source_doc_id, target_doc_id, target_url, anchor_text) VALUES (%s, %s, %s, %s)",
            (ids["good"], ids["spam"], urls["spam"], "link to spam"),
        )
        cur.execute(
            "INSERT INTO document_links (source_doc_id, target_doc_id, target_url, anchor_text) VALUES (%s, %s, %s, %s)",
            (ids["good"], ids["good_target"], urls["good_target"], "tuyen sinh chinh thuc"),
        )
        # Frontier rows
        cur.execute(
            "INSERT INTO crawl_frontier (doc_id, canonical_url, subdomain, status) VALUES (%s, %s, %s, 'DONE')",
            (ids["spam"], urls["spam"], "bme.hust.edu.vn"),
        )
        cur.execute(
            "INSERT INTO crawl_frontier (doc_id, canonical_url, subdomain, status) VALUES (%s, %s, %s, 'PENDING')",
            (ids["frontier_bad"], urls["frontier_bad"], "bme.hust.edu.vn"),
        )
        cur.execute(
            "INSERT INTO crawl_frontier (doc_id, canonical_url, subdomain, status) VALUES (%s, %s, %s, 'PENDING')",
            (ids["frontier_good"], urls["frontier_good"], "soict.hust.edu.vn"),
        )
    db.commit()
    return db, ids


def test_dry_run_makes_no_mutations_and_reports_all_flagged_items() -> None:
    db, ids = _seed_sample_db()
    report = run_moderation_audit(apply=False, conn=db)

    assert report.mode == "dry-run"
    assert report.total_docs_scanned == 4
    assert report.approved_count == 2
    assert report.rejected_count == 1
    assert report.quarantined_count == 1
    assert report.frontier_flagged_count == 1

    # DB unchanged
    with db.cursor() as cur:
        cur.execute("SELECT moderation_status, sync_status FROM crawled_documents WHERE doc_id = %s", (ids["spam"],))
        assert cur.fetchone() == ("APPROVED", "SYNCED")
        cur.execute("SELECT COUNT(*) FROM document_links")
        assert cur.fetchone()[0] == 3
        cur.execute("SELECT status FROM crawl_frontier WHERE doc_id = %s", (ids["frontier_bad"],))
        assert cur.fetchone()[0] == "PENDING"

    rendered = format_audit_report(report)
    assert "DRY-RUN" in rendered
    assert "QUARANTINED (1)" in rendered
    assert "REJECTED (1)" in rendered
    assert "mostbet" in rendered


def test_apply_updates_db_deletes_bidirectional_links_skips_frontier_and_deletes_lucene() -> None:
    db, ids = _seed_sample_db()
    captured_requests: list[tuple[str, str, str | None, dict[str, Any]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured_requests.append(
            (request.method, str(request.url), request.headers.get("X-Internal-Api-Key"), body)
        )
        return httpx.Response(200, json={"deleted": len(body["doc_ids"])})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        report = run_moderation_audit(
            apply=True,
            search_service_base_url="http://search.local:8080",
            internal_api_key="secret-key",
            conn=db,
            client=client,
        )
    finally:
        client.close()

    assert report.docs_updated == 2
    assert report.links_deleted == 2
    assert report.targets_refreshed == 1
    assert report.frontier_skipped == 2
    assert report.lucene_deleted == 2
    assert report.lucene_failed == 0

    assert len(captured_requests) == 1
    method, url, key, body = captured_requests[0]
    assert method == "DELETE"
    assert url == "http://search.local:8080/internal/documents/batch"
    assert key == "secret-key"
    assert set(body["doc_ids"]) == {ids["spam"], ids["injected"]}

    with db.cursor() as cur:
        cur.execute("SELECT moderation_status, sync_status FROM crawled_documents WHERE doc_id = %s", (ids["spam"],))
        assert cur.fetchone() == ("REJECTED", "DELETED")
        cur.execute("SELECT moderation_status, sync_status FROM crawled_documents WHERE doc_id = %s", (ids["injected"],))
        assert cur.fetchone() == ("QUARANTINED", "DELETED")
        cur.execute("SELECT moderation_status, sync_status FROM crawled_documents WHERE doc_id = %s", (ids["good"],))
        assert cur.fetchone() == ("APPROVED", "SYNCED")
        # Only the good -> good_target link remains
        cur.execute("SELECT source_doc_id, target_doc_id FROM document_links")
        assert cur.fetchall() == [(ids["good"], ids["good_target"])]
        # Refreshed target lost the spam anchor
        cur.execute("SELECT inlink_text_raw FROM crawled_documents WHERE doc_id = %s", (ids["good_target"],))
        inlink_val = cur.fetchone()[0]
        assert "old spam anchor" not in (inlink_val or "")
        assert "tuyen sinh chinh thuc" in (inlink_val or "")
        # Frontier skipped both bad doc and bad queued URL
        cur.execute("SELECT status FROM crawl_frontier WHERE doc_id = %s", (ids["spam"],))
        assert cur.fetchone()[0] == "SKIPPED"
        cur.execute("SELECT status FROM crawl_frontier WHERE doc_id = %s", (ids["frontier_bad"],))
        assert cur.fetchone()[0] == "SKIPPED"
        cur.execute("SELECT status FROM crawl_frontier WHERE doc_id = %s", (ids["frontier_good"],))
        assert cur.fetchone()[0] == "PENDING"


def test_apply_keeps_pending_delete_when_skip_lucene_or_lucene_fails() -> None:
    db_skip, ids_skip = _seed_sample_db()
    report_skip = run_moderation_audit(apply=True, skip_lucene=True, conn=db_skip)
    assert report_skip.docs_updated == 2
    assert report_skip.lucene_deleted == 0
    with db_skip.cursor() as cur:
        cur.execute("SELECT sync_status FROM crawled_documents WHERE doc_id = %s", (ids_skip["spam"],))
        assert cur.fetchone()[0] == "PENDING_DELETE"
        cur.execute("SELECT sync_status FROM crawled_documents WHERE doc_id = %s", (ids_skip["injected"],))
        assert cur.fetchone()[0] == "PENDING_DELETE"

    db_fail, ids_fail = _seed_sample_db()
    client = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(503)))
    try:
        report_fail = run_moderation_audit(
            apply=True,
            search_service_base_url="http://search.local:8080",
            internal_api_key="k",
            conn=db_fail,
            client=client,
        )
    finally:
        client.close()

    assert report_fail.lucene_deleted == 0
    assert report_fail.lucene_failed == 2
    with db_fail.cursor() as cur:
        cur.execute("SELECT sync_status FROM crawled_documents WHERE doc_id = %s", (ids_fail["spam"],))
        assert cur.fetchone()[0] == "PENDING_DELETE"
