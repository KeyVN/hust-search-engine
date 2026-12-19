from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from crawler_nlp.pdf_articles import (
    articles_to_prepared_documents,
    export_extracted_articles,
    extract_chapters_and_articles,
    load_articles_from_json,
    parse_chapters_and_articles,
    summarize_chapters,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
SAMPLE_PDF = REPO_ROOT / "QCDT_2025_5445_QD-DHBK.pdf"


def test_parse_chapters_and_articles_ignores_cover_decision_toc_and_inline_refs() -> None:
    pages = [
        # Page 1: Cover Decision with Điều 1, Điều 2
        "QUYẾT ĐỊNH\nVề việc ban hành Quy chế đào tạo của Đại học Bách khoa Hà Nội\n"
        "Điều 1. Ban hành kèm theo quyết định này Quy chế.\n"
        "Điều 2. Quyết định này có hiệu lực kể từ ngày ký.",
        # Page 2: MỤC LỤC with dotted leaders
        "MỤC LỤC\n"
        "CHƯƠNG I NHỮNG QUY ĐỊNH CHUNG ........................ 1\n"
        "Điều 1. Phạm vi điều chỉnh ........................... 1\n"
        "Điều 2. Ngành đào tạo ................................ 1",
        # Page 3: Body Chapter I
        "CHƯƠNG I\nNHỮNG QUY ĐỊNH CHUNG\n"
        "Điều 1. Phạm vi điều chỉnh\n"
        "1. Quy chế này quy định về công tác đào tạo.\n"
        "Chương trình Người học Thời gian Khối lượng tối thiểu",
        # Page 4: Body page with leading page number and inline Điều cross-reference
        "2\n"
        "c) Sinh viên đạt trình độ theo quy định tại khoản 5\n"
        "Điều 12 Quy chế này.\n"
        "CHƯƠNG II\nĐÀO TẠO ĐẠI HỌC\n"
        "Điều 2. Đăng ký học tập\n"
        "1. Sinh viên đăng ký tối đa 24 TC.",
    ]

    articles = parse_chapters_and_articles(pages)
    assert len(articles) == 2

    assert articles[0].chapter_number == "I"
    assert articles[0].chapter_title == "NHỮNG QUY ĐỊNH CHUNG"
    assert articles[0].article_number == 1
    assert articles[0].article_title == "Phạm vi điều chỉnh"
    assert articles[0].page_start == 3
    assert articles[0].page_end == 4
    assert "Chương trình Người học" in articles[0].content
    assert "Điều 12 Quy chế này." in articles[0].content

    assert articles[1].chapter_number == "II"
    assert articles[1].chapter_title == "ĐÀO TẠO ĐẠI HỌC"
    assert articles[1].article_number == 2
    assert articles[1].page_start == 4


@pytest.mark.skipif(not SAMPLE_PDF.exists(), reason="Sample PDF not present in workspace")
def test_extract_real_qcdt_2025_pdf_has_6_chapters_and_48_articles() -> None:
    doc_title, articles = extract_chapters_and_articles(SAMPLE_PDF)
    chapters = summarize_chapters(articles)

    assert "Quy chế đào tạo" in doc_title
    assert [c["chapter_number"] for c in chapters] == ["I", "II", "III", "IV", "V", "VI"]
    assert len(articles) == 48
    assert [a.article_number for a in articles] == list(range(1, 49))
    assert articles[0].article_title == "Phạm vi điều chỉnh và đối tượng áp dụng"
    assert articles[18].article_title == "Cảnh báo học tập và buộc thôi học"
    assert articles[47].article_title == "Hiệu lực thi hành"

    docs = articles_to_prepared_documents(
        articles[:3],
        doc_title=doc_title,
        base_url="https://ctt.hust.edu.vn/docs/QCDT_2025_5445_QD-DHBK.pdf",
        crawled_at=datetime(2025, 5, 28, tzinfo=timezone.utc),
    )
    assert len(docs) == 3
    assert len({d.doc_id for d in docs}) == 3
    assert docs[0].doc_type == "pdf"
    assert docs[0].subdomain == "ctt.hust.edu.vn"
    assert "điều 1" in docs[0].title_segmented
    assert "chương i" in docs[0].title_segmented
    assert "dieu 1" in docs[0].title_ascii


def test_export_and_reload_articles_json_roundtrip(tmp_path: Path) -> None:
    pages = [
        "CHƯƠNG I\nNHỮNG QUY ĐỊNH CHUNG\n"
        "Điều 1. Phạm vi điều chỉnh\n1. Nội dung điều 1.",
    ]
    articles = parse_chapters_and_articles(pages)
    paths = export_extracted_articles(
        articles,
        doc_title="Quy chế mẫu",
        output_dir=tmp_path,
        stem="sample",
    )
    loaded_title, loaded_articles = load_articles_from_json(paths["json"])
    assert loaded_title == "Quy chế mẫu"
    assert loaded_articles == articles

