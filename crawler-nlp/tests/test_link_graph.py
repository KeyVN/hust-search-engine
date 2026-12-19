from __future__ import annotations

import json
from pathlib import Path

import pytest

from crawler_nlp.link_graph import (
    LinkGraphStats,
    enrich_link_graph,
    main,
)


def test_canonicalize_filter_domain_self_link_and_media() -> None:
    records = [
        {
            "url": "HTTPS://HUST.EDU.VN/vi/news/bai-viet-1.html?utm_source=fb",
            "title": "Bai viet 1",
            "content": "Noi dung 1",
            "olinks": [
                # Valid internal link with tracking params & uppercase host
                {
                    "dest": "https://SOICT.HUST.EDU.VN/vi/thong-bao/?fbclid=123",
                    "atext": "Thông báo tuyển sinh",
                    "etext": "Xem thông báo tuyển sinh SOICT",
                },
                # Self-link after canonicalization
                {
                    "dest": "https://hust.edu.vn/vi/news/bai-viet-1.html?gclid=abc",
                    "atext": "Tự liên kết",
                    "etext": "",
                },
                # External domain -> must be dropped
                {
                    "dest": "https://google.com/search?q=hust",
                    "atext": "Google",
                    "etext": "",
                },
                # Media / archive extensions -> must be dropped
                {
                    "dest": "https://hust.edu.vn/uploads/banner.png",
                    "atext": "Banner",
                    "etext": "",
                },
                {
                    "dest": "https://hust.edu.vn/files/tai-lieu.zip?v=1",
                    "atext": "Archive",
                    "etext": "",
                },
                # Invalid scheme -> must be dropped
                {
                    "dest": "javascript:void(0)",
                    "atext": "JS",
                    "etext": "",
                },
            ],
        },
        {
            "url": "https://soict.hust.edu.vn/vi/thong-bao/",
            "title": "Thong bao",
            "content": "Noi dung thong bao",
            "olinks": [],
        },
    ]

    enriched, stats = enrich_link_graph(records)

    assert stats.original_count == 2
    assert stats.added_count == 0
    assert stats.total_blinks == 1
    assert len(enriched) == 2

    target = enriched[1]
    assert "doc_type" not in target  # Existing records keep original schema + blinks/description
    assert target["blinks"] == [
        {
            "src": "https://hust.edu.vn/vi/news/bai-viet-1.html",
            "atext": "Thông báo tuyển sinh",
            "etext": "Xem thông báo tuyển sinh SOICT",
        }
    ]
    assert target["description"] == "Xem thông báo tuyển sinh SOICT"


def test_junk_and_boilerplate_keeps_blink_edge_but_cleans_text_and_description() -> None:
    # 25 source pages; 5 of them (>5%) share a menu boilerplate anchor
    records: list[dict] = []
    target_menu_url = "https://hust.edu.vn/vi/dao-tao"
    target_special_url = "https://hust.edu.vn/vi/hoc-bong-2026"

    for i in range(25):
        olinks = []
        if i < 5:
            # 5 / 25 = 20% > 5% -> boilerplate
            olinks.append(
                {
                    "dest": target_menu_url,
                    "atext": "Đào tạo đại học",
                    "etext": "Menu đào tạo đại học",
                }
            )
        if i == 0:
            olinks.append(
                {
                    "dest": target_special_url,
                    "atext": "vào đây",
                    "etext": "Học bổng tài năng năm 2026",
                }
            )
        if i == 1:
            olinks.append(
                {
                    "dest": target_special_url,
                    "atext": "xem sơ đồ website",
                    "etext": "click here to remain logged",
                }
            )
        if i == 2:
            olinks.append(
                {
                    "dest": target_special_url,
                    "atext": "duy trì trạng thái đăng nhập",
                    "etext": "",
                }
            )
        records.append(
            {
                "url": f"https://hust.edu.vn/vi/page-{i}.html",
                "title": f"Page {i}",
                "content": f"Content {i}",
                "olinks": olinks,
            }
        )

    enriched, stats = enrich_link_graph(records)
    by_url = {item["url"]: item for item in enriched}

    # Menu target was not in original records -> added, blinks kept (5 edges), text cleaned
    menu_doc = by_url[target_menu_url]
    assert len(menu_doc["blinks"]) == 5
    assert all(b["atext"] == "" and b["etext"] == "" for b in menu_doc["blinks"])
    assert menu_doc["description"] == ""

    # Special target has 3 blinks; junk atext/etext cleaned, only clean etext in description
    special_doc = by_url[target_special_url]
    assert len(special_doc["blinks"]) == 3
    assert special_doc["blinks"][0]["atext"] == ""
    assert special_doc["blinks"][0]["etext"] == "Học bổng tài năng năm 2026"
    assert special_doc["blinks"][1] == {
        "src": "https://hust.edu.vn/vi/page-1.html",
        "atext": "",
        "etext": "",
    }
    assert special_doc["description"] == "Học bổng tài năng năm 2026"


def test_new_target_record_doc_type_inference_and_dedup_description() -> None:
    # Build many distinct clean anchors to verify description is NOT truncated at 800 chars
    long_segments = [f"Mô tả chi tiết tài liệu phần số {i:02d} dành cho sinh viên Bách khoa" for i in range(25)]
    records = [
        {
            "url": f"https://hust.edu.vn/vi/src-{i}.html",
            "title": f"Src {i}",
            "content": "Body",
            "olinks": [
                {
                    "dest": "https://soict.hust.edu.vn/files/quyet_dinh.pdf",
                    "atext": long_segments[i],
                    "etext": long_segments[i],  # duplicate of atext
                },
                # Duplicate link in the same source page -> deduplicated in blinks
                {
                    "dest": "https://soict.hust.edu.vn/files/quyet_dinh.pdf",
                    "atext": long_segments[i],
                    "etext": long_segments[i],
                },
            ],
        }
        for i in range(25)
    ]
    # Add other document extensions from src-0
    records[0]["olinks"].extend(
        [
            {"dest": "https://hust.edu.vn/a.docx", "atext": "File DOCX", "etext": ""},
            {"dest": "https://hust.edu.vn/b.doc", "atext": "File DOC", "etext": ""},
            {"dest": "https://hust.edu.vn/c.xlsx", "atext": "File XLSX", "etext": ""},
            {"dest": "https://hust.edu.vn/d.pptx", "atext": "File PPTX", "etext": ""},
            {"dest": "https://hust.edu.vn/e.txt", "atext": "File TXT", "etext": ""},
            {"dest": "https://hust.edu.vn/f/trang-moi", "atext": "Trang HTML", "etext": ""},
        ]
    )

    enriched, stats = enrich_link_graph(records, boilerplate_min_source_docs=100)
    by_url = {item["url"]: item for item in enriched}

    pdf_doc = by_url["https://soict.hust.edu.vn/files/quyet_dinh.pdf"]
    assert pdf_doc["title"] == ""
    assert pdf_doc["content"] == ""
    assert pdf_doc["olinks"] == []
    assert pdf_doc["doc_type"] == "pdf"
    assert len(pdf_doc["blinks"]) == 25
    assert len(pdf_doc["description"]) > 800
    for seg in long_segments:
        assert seg in pdf_doc["description"]

    assert by_url["https://hust.edu.vn/a.docx"]["doc_type"] == "docx"
    assert by_url["https://hust.edu.vn/b.doc"]["doc_type"] == "doc"
    assert by_url["https://hust.edu.vn/c.xlsx"]["doc_type"] == "xlsx"
    assert by_url["https://hust.edu.vn/d.pptx"]["doc_type"] == "pptx"
    assert by_url["https://hust.edu.vn/e.txt"]["doc_type"] == "txt"
    assert by_url["https://hust.edu.vn/f/trang-moi"]["doc_type"] == "html"

    assert stats.original_count == 25
    assert stats.added_count == 7
    assert stats.doc_type_distribution == {
        "doc": 1,
        "docx": 1,
        "html": 1,
        "pdf": 1,
        "pptx": 1,
        "txt": 1,
        "xlsx": 1,
    }


def test_cli_writes_enriched_json_without_modifying_input(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    input_path = tmp_path / "all_extracted_results.json"
    output_path = tmp_path / "all_extracted_results_enriched.json"

    source_data = [
        {
            "url": "https://hust.edu.vn/",
            "title": "Trang chu",
            "content": "Noi dung trang chu",
            "olinks": [
                {
                    "dest": "https://hust.edu.vn/tuyen-sinh.pdf",
                    "atext": "Đề án tuyển sinh",
                    "etext": "Xem đề án tuyển sinh đại học",
                }
            ],
        }
    ]
    raw_input = json.dumps(source_data, ensure_ascii=False, indent=2)
    input_path.write_text(raw_input, encoding="utf-8")

    exit_code = main(["--input", str(input_path), "--output", str(output_path)])
    assert exit_code == 0

    # Input file must remain untouched
    assert input_path.read_text(encoding="utf-8") == raw_input
    assert output_path.exists()

    result = json.loads(output_path.read_text(encoding="utf-8"))
    assert len(result) == 2
    assert result[1]["url"] == "https://hust.edu.vn/tuyen-sinh.pdf"
    assert result[1]["doc_type"] == "pdf"

    stdout = capsys.readouterr().out
    assert "1" in stdout
    assert "pdf" in stdout
