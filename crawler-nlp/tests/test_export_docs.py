from __future__ import annotations

import json
from pathlib import Path

import psycopg
import pytest

from crawler_nlp import export_docs


def test_export_documents_writes_utf8_json_md_and_jsonl(tmp_path: Path) -> None:
    rows = [
        {
            "doc_id": f"{i:064x}",
            "canonical_url": f"https://hust.edu.vn/vi/page-{i:02d}.html",
            "subdomain": "hust.edu.vn",
            "doc_type": "html",
            "title_raw": f"Thông báo tuyển sinh số {i}",
            "intro_raw": f"Giới thiệu ngắn trang {i} | Liên kết ngoài trang {i}",
            "inlink_text_raw": f"Liên kết ngoài trang {i}",
            "structured_search_text": (
                f"[Tiêu đề]\nThông báo tuyển sinh số {i}\n\n"
                f"[Nội dung giới thiệu]\nGiới thiệu ngắn trang {i} | Liên kết ngoài trang {i}\n\n"
                f"[Nội dung văn bản]\nNội dung chi tiết của Đại học Bách khoa Hà Nội {i}"
            ),
        }
        for i in range(1, 56)
    ]

    paths = export_docs.export_documents(rows, tmp_path)

    raw_json = paths["json"].read_text(encoding="utf-8")
    assert "\\u" not in raw_json
    parsed_json = json.loads(raw_json)
    assert len(parsed_json) == 55
    assert tuple(parsed_json[0].keys()) == export_docs.INTRO_FIELDS

    md_text = paths["markdown"].read_text(encoding="utf-8")
    assert "## 50. " in md_text
    assert "## 51. " not in md_text
    assert "| Liên kết ngoài trang 1" in md_text

    raw_jsonl = paths["jsonl"].read_text(encoding="utf-8")
    assert "\\u" not in raw_jsonl
    jsonl_lines = raw_jsonl.splitlines()
    assert len(jsonl_lines) == 55
    first_jsonl = json.loads(jsonl_lines[0])
    assert tuple(first_jsonl.keys()) == export_docs.STRUCTURED_FIELDS
    assert "[Tiêu đề]" in first_jsonl["structured_search_text"]


def test_load_export_rows_falls_back_to_json_when_db_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _raise_operational_error(dsn: str | None = None) -> list[dict[str, str]]:
        raise psycopg.OperationalError("connection refused")

    monkeypatch.setattr(export_docs, "fetch_rows_from_db", _raise_operational_error)

    json_path = tmp_path / "extracted.json"
    json_path.write_text(
        json.dumps(
            [
                {
                    "url": "https://hust.edu.vn/vi/nguon.html",
                    "title": "Trang nguồn",
                    "content": "Nội dung trang nguồn giới thiệu tuyển sinh đại học.",
                    "olinks": [
                        {
                            "dest": "https://hust.edu.vn/vi/dich.html",
                            "atext": "Thông báo học bổng 2026",
                            "etext": "Xem thông báo học bổng 2026 dành cho sinh viên",
                        }
                    ],
                },
                {
                    "url": "https://hust.edu.vn/vi/dich.html",
                    "title": "Trang đích",
                    "content": "Chi tiết điều kiện nộp hồ sơ học bổng năm học 2026.",
                    "olinks": [],
                },
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    out_dir = tmp_path / "exports"
    exit_code = export_docs.main(["--output-dir", str(out_dir), "--input", str(json_path)])
    assert exit_code == 0

    intro_docs = json.loads((out_dir / "intro_contents.json").read_text(encoding="utf-8"))
    target_intro = next(d for d in intro_docs if d["canonical_url"] == "https://hust.edu.vn/vi/dich.html")
    assert "học bổng 2026" in target_intro["inlink_text_raw"]
    assert "học bổng 2026" in target_intro["intro_raw"]

    structured_lines = [
        json.loads(line)
        for line in (out_dir / "structured_3part_docs.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert len(structured_lines) == 2
    for item in structured_lines:
        text = item["structured_search_text"]
        assert "[Tiêu đề]" in text
        assert "[Nội dung giới thiệu]" in text
        assert "[Nội dung văn bản]" in text
