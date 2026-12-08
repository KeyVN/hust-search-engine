from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest

from crawler_nlp.ingest_json import (
    MAX_BATCH_SIZE,
    chunk_batches,
    load_and_prepare_json,
    prepare_document,
    sync_documents_to_search_service,
)
from crawler_nlp.url_utils import canonicalize_url, compute_doc_id, extract_subdomain


def test_canonicalize_url_normalizes_host_tracking_params_fragment_and_slash() -> None:
    raw = (
        "HTTPS://HUST.EDU.VN:443/vi/news/hoc-bong/?b=2&utm_source=fb&a=1&fbclid=xyz&gclid=999#section1"
    )
    assert canonicalize_url(raw) == "https://hust.edu.vn/vi/news/hoc-bong?a=1&b=2"

    assert canonicalize_url("http://SOICT.HUST.EDU.VN:80/") == "http://soict.hust.edu.vn/"
    assert canonicalize_url("https://hust.edu.vn") == "https://hust.edu.vn/"
    assert (
        canonicalize_url("https://sv-ctt.hust.edu.vn/#/thong-bao?utm_campaign=test")
        == "https://sv-ctt.hust.edu.vn/#/thong-bao"
    )


def test_compute_doc_id_and_extract_subdomain() -> None:
    url1 = canonicalize_url("HTTPS://SOICT.HUST.EDU.VN/vi/tuyen-sinh/?utm_medium=cpc")
    url2 = canonicalize_url("https://soict.hust.edu.vn/vi/tuyen-sinh")
    assert url1 == url2
    doc_id = compute_doc_id(url1)
    assert len(doc_id) == 64
    assert doc_id == compute_doc_id(url2)
    assert extract_subdomain(url1) == "soict.hust.edu.vn"


def test_prepare_document_builds_contract_payload_with_pyvi() -> None:
    ts = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)
    doc = prepare_document(
        {
            "url": "https://hust.edu.vn/vi/news/hoc-bong-k68.html?utm_source=zalo",
            "title": "Thông báo Học bổng Khuyến khích học tập",
            "content": "Đại học Bách khoa Hà Nội thông báo xét cấp học bổng cho sinh viên.",
        },
        crawled_at=ts,
    )
    assert doc is not None
    assert doc.canonical_url == "https://hust.edu.vn/vi/news/hoc-bong-k68.html"
    assert doc.subdomain == "hust.edu.vn"
    assert doc.doc_type == "html"
    assert doc.is_scanned is False
    assert "học_bổng" in doc.title_segmented
    assert "hoc_bong" in doc.title_ascii
    assert "sinh_viên" in doc.content_segmented
    assert "dai_hoc" in doc.content_ascii

    payload = doc.to_batch_payload()
    expected_keys = {
        "doc_id",
        "url",
        "subdomain",
        "doc_type",
        "title_raw",
        "title_segmented",
        "title_ascii",
        "intro_raw",
        "intro_segmented",
        "intro_ascii",
        "content_raw",
        "content_segmented",
        "content_ascii",
        "is_scanned",
        "published_at",
        "crawled_at",
    }
    assert set(payload.keys()) == expected_keys
    assert payload["published_at"] is None
    assert payload["crawled_at"] == int(ts.timestamp() * 1000)


def test_load_and_prepare_json_deduplicates_by_canonical_doc_id(tmp_path: Path) -> None:
    sample_file = tmp_path / "sample.json"
    sample_file.write_text(
        json.dumps(
            [
                {
                    "url": "https://hust.edu.vn/vi/news/a.html?utm_source=fb",
                    "title": "Bài viết A",
                    "content": "Nội dung ngắn",
                },
                {
                    "url": "https://HUST.EDU.VN/vi/news/a.html#top",
                    "title": "Bài viết A",
                    "content": "Nội dung đầy đủ hơn nhiều cho sinh viên Bách khoa",
                },
                {
                    "url": "https://soict.hust.edu.vn/vi/news/b.html",
                    "title": "Bài viết B",
                    "content": "Trường Công nghệ Thông tin và Truyền thông",
                },
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    docs = load_and_prepare_json(sample_file)
    assert len(docs) == 2
    by_url = {d.canonical_url: d for d in docs}
    assert "đầy đủ hơn nhiều" in by_url["https://hust.edu.vn/vi/news/a.html"].content_raw


def test_chunk_batches_enforces_max_100_limit() -> None:
    docs = [
        prepare_document(
            {
                "url": f"https://hust.edu.vn/vi/news/doc-{i}.html",
                "title": f"Tiêu đề {i}",
                "content": f"Nội dung {i}",
            }
        )
        for i in range(250)
    ]
    prepared = [d for d in docs if d is not None]
    batches = chunk_batches(prepared, batch_size=MAX_BATCH_SIZE)
    assert [len(b) for b in batches] == [100, 100, 50]

    with pytest.raises(ValueError):
        chunk_batches(prepared, batch_size=101)
    with pytest.raises(ValueError):
        chunk_batches(prepared, batch_size=0)


def test_sync_documents_to_search_service_handles_partial_failures() -> None:
    docs = [
        prepare_document(
            {
                "url": f"https://hust.edu.vn/vi/news/sync-{i}.html",
                "title": f"Bài {i}",
                "content": f"Sinh viên Bách khoa {i}",
            }
        )
        for i in range(3)
    ]
    prepared = [d for d in docs if d is not None]
    fail_doc_id = prepared[1].doc_id
    captured_requests: list[tuple[str, dict[str, str], dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured_requests.append((str(request.url), dict(request.headers), body))
        return httpx.Response(
            200,
            json={
                "indexed": 2,
                "failed": [{"doc_id": fail_doc_id, "reason": "simulated error"}],
            },
        )

    transport = httpx.MockTransport(handler)
    with httpx.Client(transport=transport) as mock_client:
        stats = sync_documents_to_search_service(
            prepared,
            search_service_base_url="http://search-service:8080",
            internal_api_key="secret-key",
            batch_size=100,
            update_db=False,
            client=mock_client,
        )

    assert stats == {"synced": 2, "failed": 1, "batches": 1}
    assert len(captured_requests) == 1
    url, headers, body = captured_requests[0]
    assert url == "http://search-service:8080/internal/documents/batch"
    assert headers["x-internal-api-key"] == "secret-key"
    assert len(body["documents"]) == 3
