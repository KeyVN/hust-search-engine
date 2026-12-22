from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from typing import Sequence

import httpx
import pytest

from crawler_nlp.tika_client import (
    DEFAULT_MAX_ATTACHMENT_BYTES,
    SUPPORTED_ATTACHMENT_TYPES,
    TikaClient,
    TikaExtractedDocument,
    TikaExtractionError,
    build_scanned_fallback_content,
    extract_attachment_document,
    is_scanned_pdf,
    resolve_attachment_title,
)
from crawler_nlp.url_utils import clean_filename_to_title, detect_doc_type


def build_minimal_pdf(pages_text: Sequence[str], *, title: str | None = None) -> bytes:
    """Build a minimal spec-valid PDF 1.4 byte payload in pure Python."""
    if not pages_text:
        pages_text = [""]

    objects: dict[int, bytes] = {}
    objects[1] = b"<< /Type /Catalog /Pages 2 0 R >>"
    objects[3] = b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"

    kid_refs: list[str] = []
    next_id = 4
    for text in pages_text:
        page_id = next_id
        stream_id = next_id + 1
        next_id += 2
        kid_refs.append(f"{page_id} 0 R")

        if text:
            escaped = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
            stream_data = f"BT\n/F1 12 Tf\n72 720 Td\n({escaped}) Tj\nET\n".encode("ascii")
        else:
            stream_data = b"% scanned image page without embedded text\n"

        objects[stream_id] = (
            f"<< /Length {len(stream_data)} >>\nstream\n".encode("ascii")
            + stream_data
            + b"\nendstream"
        )
        objects[page_id] = (
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            f"/Resources << /Font << /F1 3 0 R >> >> /Contents {stream_id} 0 R >>"
        ).encode("ascii")

    objects[2] = f"<< /Type /Pages /Kids [{' '.join(kid_refs)}] /Count {len(pages_text)} >>".encode(
        "ascii"
    )

    info_id: int | None = None
    if title is not None:
        info_id = next_id
        next_id += 1
        escaped_title = title.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        objects[info_id] = f"<< /Title ({escaped_title}) >>".encode("ascii")

    total_objs = next_id - 1
    buf = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets: dict[int, int] = {}

    for obj_id in range(1, total_objs + 1):
        offsets[obj_id] = len(buf)
        buf.extend(f"{obj_id} 0 obj\n".encode("ascii"))
        buf.extend(objects[obj_id])
        buf.extend(b"\nendobj\n")

    xref_offset = len(buf)
    buf.extend(f"xref\n0 {total_objs + 1}\n".encode("ascii"))
    buf.extend(b"0000000000 65535 f \n")
    for obj_id in range(1, total_objs + 1):
        buf.extend(f"{offsets[obj_id]:010d} 00000 n \n".encode("ascii"))

    trailer_fields = f"/Size {total_objs + 1} /Root 1 0 R"
    if info_id is not None:
        trailer_fields += f" /Info {info_id} 0 R"
    buf.extend(
        f"trailer\n<< {trailer_fields} >>\nstartxref\n{xref_offset}\n%%EOF\n".encode("ascii")
    )
    return bytes(buf)


def _extract_from_minimal_pdf(pdf_bytes: bytes) -> tuple[str, int, str | None]:
    """Verify PDF structure/xref offsets and parse text, page count, and title."""
    assert pdf_bytes.startswith(b"%PDF-1.4")
    assert pdf_bytes.rstrip().endswith(b"%%EOF")

    raw = pdf_bytes.decode("latin-1")
    startxref_match = re.search(r"startxref\s+(\d+)\s+%%EOF", raw)
    assert startxref_match is not None
    xref_pos = int(startxref_match.group(1))
    assert pdf_bytes[xref_pos : xref_pos + 4] == b"xref"

    xref_block = raw[xref_pos:startxref_match.start()]
    in_use_offsets = [
        int(line.split()[0])
        for line in xref_block.splitlines()[2:]
        if line.strip().endswith(" n")
    ]
    assert in_use_offsets
    for obj_id, offset in enumerate(in_use_offsets, start=1):
        assert pdf_bytes[offset:].startswith(f"{obj_id} 0 obj".encode("ascii"))

    count_match = re.search(r"/Type\s+/Pages\b.*?/Count\s+(\d+)", raw, flags=re.DOTALL)
    assert count_match is not None
    n_pages = int(count_match.group(1))

    text_chunks = re.findall(r"\(((?:\\.|[^\\()])*)\)\s*Tj", raw)
    unescaped_chunks = [
        chunk.replace("\\(", "(").replace("\\)", ")").replace("\\\\", "\\")
        for chunk in text_chunks
    ]

    title_match = re.search(r"/Title\s*\(((?:\\.|[^\\()])*)\)", raw)
    dc_title = (
        title_match.group(1).replace("\\(", "(").replace("\\)", ")").replace("\\\\", "\\")
        if title_match
        else None
    )
    return "\n".join(unescaped_chunks), n_pages, dc_title


def test_supported_types_and_url_utils_attachment_detection() -> None:
    assert SUPPORTED_ATTACHMENT_TYPES == frozenset({"pdf", "docx", "doc", "xlsx", "pptx", "txt"})
    assert DEFAULT_MAX_ATTACHMENT_BYTES == 30 * 1024 * 1024

    for ext in ("pdf", "docx", "doc", "xlsx", "pptx", "txt", "PDF", "DOCX"):
        url = f"https://hust.edu.vn/uploads/2026/tai_lieu.{ext}?download=1"
        assert detect_doc_type(url) == ext.lower()

    # Dynamic download URL resolved via Content-Type / Content-Disposition
    assert (
        detect_doc_type(
            "https://ctt.hust.edu.vn/download.php?id=123",
            content_type="application/pdf; charset=binary",
        )
        == "pdf"
    )
    assert (
        detect_doc_type(
            "https://ctt.hust.edu.vn/download?id=99",
            content_type="application/octet-stream",
            content_disposition="attachment; filename*=UTF-8''Ke_hoach_K70.xlsx",
        )
        == "xlsx"
    )
    # OOXML (.docx) served as application/zip must still be detected as docx
    assert (
        detect_doc_type(
            "https://ctt.hust.edu.vn/files/bieu_mau.docx",
            content_type="application/zip",
        )
        == "docx"
    )

    # Media extensions (image / video / audio) and static archives must be skipped
    for media_url in (
        "https://hust.edu.vn/images/banner.jpg",
        "https://hust.edu.vn/images/logo.PNG?v=2",
        "https://hust.edu.vn/files/campus.webp",
        "https://hust.edu.vn/media/gioi-thieu.mp4",
        "https://hust.edu.vn/media/bai-giang.mkv",
        "https://hust.edu.vn/audio/phat-thanh.mp3",
        "https://hust.edu.vn/audio/record.wav",
        "https://hust.edu.vn/assets/archive.zip",
    ):
        assert detect_doc_type(media_url) is None

    # Media Content-Types must be skipped even without file extension in URL
    for mime in ("image/jpeg", "image/png; charset=utf-8", "video/mp4", "audio/mpeg"):
        assert detect_doc_type("https://hust.edu.vn/blob?id=1", content_type=mime) is None


def test_clean_filename_and_title_fallback_order() -> None:
    assert (
        clean_filename_to_title(
            "https://hust.edu.vn/uploads/2026/Th%C3%B4ng_b%C3%A1o-h%E1%BB%8Dc_b%E1%BB%95ng%20K69.pdf?v=1#top"
        )
        == "Thông báo học bổng K69"
    )
    assert clean_filename_to_title("C:\\docs\\Quy_che-dao_tao_2026.docx") == "Quy che dao tao 2026"
    assert clean_filename_to_title("ke-hoach_tuyen_sinh.v2.xlsx") == "ke hoach tuyen sinh.v2"
    assert clean_filename_to_title("https://hust.edu.vn/") == ""

    url = "https://soict.hust.edu.vn/uploads/De_cuong-mon_hoc_2026.pdf"
    # 1. dc:title takes highest priority
    assert (
        resolve_attachment_title("  Đề cương   môn học 2026  ", "Xem đề cương", url)
        == "Đề cương môn học 2026"
    )
    # 2. Fallback to anchor_text when dc:title is missing or whitespace
    assert resolve_attachment_title(None, "  Tải đề cương   học phần  ", url) == "Tải đề cương học phần"
    assert resolve_attachment_title("   \n\t ", "Anchor Title", url) == "Anchor Title"
    # 3. Fallback to cleaned filename when both dc:title and anchor_text are empty
    assert resolve_attachment_title(None, None, url) == "De cuong mon hoc 2026"
    assert resolve_attachment_title("", "   ", url) == "De cuong mon hoc 2026"


def test_tika_client_put_rmeta_contract_and_metadata_parsing() -> None:
    captured_requests: list[tuple[str, str, dict[str, str], bytes]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append(
            (request.method, str(request.url), dict(request.headers), request.content)
        )
        return httpx.Response(
            200,
            json=[
                {
                    "X-TIKA:content": "\n\n\nQuy định về học bổng khuyến khích học tập tại ĐHBK Hà Nội.\n\n",
                    "xmpTPg:NPages": ["5"],
                    "dc:title": ["Quy định học bổng K69"],
                    "dcterms:created": "2026-05-01T10:30:00+07:00",
                },
                {
                    "X-TIKA:content": "embedded image metadata should be ignored",
                    "dc:title": "Embedded Object",
                },
            ],
        )

    transport = httpx.MockTransport(handler)
    with httpx.Client(transport=transport) as http_client:
        tika = TikaClient(base_url="http://tika:9998/", client=http_client)
        result = tika.extract(
            b"dummy-pdf-bytes",
            filename="Thông báo_học bổng.pdf",
            content_type="application/pdf",
        )

    assert len(captured_requests) == 1
    method, url, headers, body = captured_requests[0]
    assert method == "PUT"
    assert url == "http://tika:9998/rmeta/text"
    assert headers["accept"] == "application/json"
    assert headers["content-type"] == "application/pdf"
    assert 'filename="Thong bao_hoc bong.pdf"' in headers["content-disposition"]
    assert "filename*=UTF-8''" in headers["content-disposition"]
    assert body == b"dummy-pdf-bytes"

    assert result.text == "Quy định về học bổng khuyến khích học tập tại ĐHBK Hà Nội."
    assert result.n_pages == 5
    assert result.dc_title == "Quy định học bổng K69"
    assert result.published_at == datetime(2026, 5, 1, 3, 30, 0, tzinfo=timezone.utc)


def test_tika_client_handles_diverse_metadata_shapes_safely() -> None:
    responses = [
        # int NPages, str dc:title, Creation-Date with Z
        [
            {
                "X-TIKA:content": "Noi dung thu nhat",
                "xmpTPg:NPages": 2,
                "dc:title": "Tieu de 1",
                "Creation-Date": "2026-03-15T00:00:00Z",
            }
        ],
        # str NPages, invalid dcterms:created falling back to meta:creation-date (naive -> UTC)
        [
            {
                "X-TIKA:content": "Noi dung thu hai",
                "xmpTPg:NPages": " 12 ",
                "dcterms:created": "not-a-valid-date",
                "meta:creation-date": "2026-04-20T09:15:00",
            }
        ],
        # invalid NPages and completely unparseable date -> None without crashing
        [
            {
                "X-TIKA:content": "Noi dung thu ba",
                "xmpTPg:NPages": "unknown",
                "dc:title": ["  ", None],
                "dcterms:created": ["9999-99-99", "invalid"],
            }
        ],
    ]
    idx = 0

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal idx
        payload = responses[idx]
        idx += 1
        return httpx.Response(200, json=payload)

    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        tika = TikaClient(client=http_client)
        r1 = tika.extract(b"1")
        r2 = tika.extract(b"2")
        r3 = tika.extract(b"3")

    assert r1.n_pages == 2
    assert r1.dc_title == "Tieu de 1"
    assert r1.published_at == datetime(2026, 3, 15, 0, 0, 0, tzinfo=timezone.utc)

    assert r2.n_pages == 12
    assert r2.dc_title is None
    assert r2.published_at == datetime(2026, 4, 20, 9, 15, 0, tzinfo=timezone.utc)

    assert r3.n_pages is None
    assert r3.dc_title is None
    assert r3.published_at is None


def test_is_scanned_pdf_boundaries() -> None:
    assert is_scanned_pdf("", None) is True
    assert is_scanned_pdf("   \n\t  ", 1) is True
    assert is_scanned_pdf("a" * 99, None) is True
    assert is_scanned_pdf("a" * 100, None) is False
    assert is_scanned_pdf("a" * 100, 2) is False
    # Whitespace does not count toward non_ws_chars
    assert is_scanned_pdf(("a " * 99).strip(), 1) is True
    # >= 3 pages and density < 50 chars/page
    assert is_scanned_pdf("a" * 149, 3) is True
    assert is_scanned_pdf("a" * 150, 3) is False
    # Zero pages never raises ZeroDivisionError
    assert is_scanned_pdf("a" * 120, 0) is False


def test_pdf_fixtures_normal_vs_empty_and_multipage_scanned() -> None:
    normal_text = (
        "Dai hoc Bach khoa Ha Noi thong bao ke hoach xet cap hoc bong khuyen khich "
        "hoc tap hoc ky 1 nam hoc 2026-2027 danh cho sinh vien chinh quy."
    )
    assert sum(1 for ch in normal_text if not ch.isspace()) >= 100
    normal_pdf = build_minimal_pdf([normal_text], title="Thong bao hoc bong K69")

    empty_scanned_pdf = build_minimal_pdf([""])
    short_scanned_pdf = build_minimal_pdf(["Ban scan quyet dinh so 12"])

    # 4 pages * 30 non-ws chars/page = 120 total (>= 100), but 30/page < 50 -> scanned!
    per_page_header = "Dai hoc Bach khoa Ha Noi - Trang "
    multipage_scanned_pdf = build_minimal_pdf(
        [f"{per_page_header}{i}" for i in range(1, 5)]
    )

    # Sanity-check our pure-Python PDF fixtures themselves
    parsed_normal, pages_normal, title_normal = _extract_from_minimal_pdf(normal_pdf)
    assert pages_normal == 1
    assert title_normal == "Thong bao hoc bong K69"
    assert "hoc bong khuyen khich" in parsed_normal

    parsed_empty, pages_empty, _ = _extract_from_minimal_pdf(empty_scanned_pdf)
    assert pages_empty == 1
    assert parsed_empty == ""

    parsed_multi, pages_multi, _ = _extract_from_minimal_pdf(multipage_scanned_pdf)
    assert pages_multi == 4
    assert sum(1 for c in parsed_multi if not c.isspace()) >= 100

    def tika_pdf_handler(request: httpx.Request) -> httpx.Response:
        text, n_pages, dc_title = _extract_from_minimal_pdf(request.content)
        meta: dict[str, object] = {
            "X-TIKA:content": text,
            "xmpTPg:NPages": str(n_pages),
            "dcterms:created": "2026-06-01T08:00:00Z",
        }
        if dc_title is not None:
            meta["dc:title"] = dc_title
        return httpx.Response(200, json=[meta])

    with httpx.Client(transport=httpx.MockTransport(tika_pdf_handler)) as http_client:
        tika = TikaClient(client=http_client)

        normal_doc = extract_attachment_document(
            tika,
            raw_bytes=normal_pdf,
            doc_type="pdf",
            url_or_filename="https://hust.edu.vn/files/tb_hoc_bong.pdf",
            anchor_text="Thông báo học bổng",
            content_type="application/pdf",
        )
        assert isinstance(normal_doc, TikaExtractedDocument)
        assert normal_doc.doc_type == "pdf"
        assert normal_doc.is_scanned is False
        assert normal_doc.n_pages == 1
        assert normal_doc.title_raw == "Thong bao hoc bong K69"
        assert "hoc bong khuyen khich" in normal_doc.content_raw
        assert normal_doc.published_at == datetime(2026, 6, 1, 8, 0, 0, tzinfo=timezone.utc)
        expected_normal_hash = hashlib.sha256(
            f"{normal_doc.title_raw}\n{normal_doc.content_raw}".encode("utf-8")
        ).hexdigest()
        assert normal_doc.content_hash == expected_normal_hash

        empty_doc = extract_attachment_document(
            tika,
            raw_bytes=empty_scanned_pdf,
            doc_type="pdf",
            url_or_filename="https://hust.edu.vn/files/Quyet_dinh_scan_2026.pdf",
            anchor_text="Quyết định ban hành quy chế đào tạo",
            content_type="application/pdf",
        )
        assert empty_doc.is_scanned is True
        assert empty_doc.title_raw == "Quyết định ban hành quy chế đào tạo"
        assert "Quyết định ban hành quy chế đào tạo" in empty_doc.content_raw
        assert "Quyet dinh scan 2026" in empty_doc.content_raw
        assert "Quyet_dinh_scan_2026.pdf" in empty_doc.content_raw

        short_doc = extract_attachment_document(
            tika,
            raw_bytes=short_scanned_pdf,
            doc_type="pdf",
            url_or_filename="https://hust.edu.vn/files/Quyet_dinh_12.pdf",
            anchor_text=None,
        )
        assert short_doc.is_scanned is True
        assert short_doc.title_raw == "Ban scan quyet dinh so 12"
        assert "Quyet_dinh_12.pdf" in short_doc.content_raw

        multi_doc = extract_attachment_document(
            tika,
            raw_bytes=multipage_scanned_pdf,
            doc_type="pdf",
            url_or_filename="https://hust.edu.vn/files/Bien_ban_hop_scan.pdf",
            anchor_text="Biên bản họp hội đồng",
        )
        assert multi_doc.is_scanned is True
        assert multi_doc.n_pages == 4
        assert "Biên bản họp hội đồng" in multi_doc.content_raw
        assert "Bien_ban_hop_scan.pdf" in multi_doc.content_raw


def test_non_pdf_empty_extraction_falls_back_to_non_empty_content() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=[{"X-TIKA:content": "   \n ", "dc:title": "Mẫu đơn xin nghỉ học"}],
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        tika = TikaClient(client=http_client)
        doc = extract_attachment_document(
            tika,
            raw_bytes=b"PK\x03\x04fake-docx",
            doc_type="docx",
            url_or_filename="https://sv-ctt.hust.edu.vn/files/Mau_don_nghi_hoc.docx",
            anchor_text="Tải mẫu đơn xin nghỉ học",
        )

    assert doc.doc_type == "docx"
    assert doc.is_scanned is False
    assert doc.title_raw == "Mẫu đơn xin nghỉ học"
    assert doc.content_raw != ""
    assert "Mẫu đơn xin nghỉ học" in doc.content_raw
    assert "Tải mẫu đơn xin nghỉ học" in doc.content_raw
    assert "Mau_don_nghi_hoc.docx" in doc.content_raw

    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        tika = TikaClient(client=http_client)
        with pytest.raises(ValueError):
            extract_attachment_document(
                tika,
                raw_bytes=b"abc",
                doc_type="jpg",
                url_or_filename="https://hust.edu.vn/a.jpg",
            )


def test_build_scanned_fallback_content_handles_all_empty_inputs() -> None:
    content = build_scanned_fallback_content(
        filename_or_url="https://hust.edu.vn/files/Lich_thi_HK1.pdf",
        title="Lịch thi học kỳ 1",
        anchor_text="Xem lịch thi",
    )
    assert "Lịch thi học kỳ 1" in content
    assert "Xem lịch thi" in content
    assert "Lich thi HK1" in content
    assert "Lich_thi_HK1.pdf" in content
    assert build_scanned_fallback_content(filename_or_url="", title="", anchor_text=None) != ""


def test_tika_client_raises_tika_extraction_error_on_timeout_http_and_invalid_json() -> None:
    def timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("Simulated Tika timeout", request=request)

    with httpx.Client(transport=httpx.MockTransport(timeout_handler)) as http_client:
        tika = TikaClient(client=http_client)
        with pytest.raises(TikaExtractionError, match="timed out"):
            tika.extract(b"%PDF-1.4")

    def connect_error_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("Connection refused", request=request)

    with httpx.Client(transport=httpx.MockTransport(connect_error_handler)) as http_client:
        tika = TikaClient(client=http_client)
        with pytest.raises(TikaExtractionError, match="HTTP transport error"):
            tika.extract(b"%PDF-1.4")

    for status in (422, 500, 502, 503):
        def error_handler(_: httpx.Request, code: int = status) -> httpx.Response:
            return httpx.Response(code, text="Tika failure")

        with httpx.Client(transport=httpx.MockTransport(error_handler)) as http_client:
            tika = TikaClient(client=http_client)
            with pytest.raises(TikaExtractionError) as exc_info:
                tika.extract(b"%PDF-1.4")
            assert exc_info.value.status_code == status

    for bad_body in (b"not-json", json.dumps([]).encode("utf-8"), json.dumps({"a": 1}).encode("utf-8")):
        def bad_json_handler(_: httpx.Request, body: bytes = bad_body) -> httpx.Response:
            return httpx.Response(200, content=body, headers={"Content-Type": "application/json"})

        with httpx.Client(transport=httpx.MockTransport(bad_json_handler)) as http_client:
            tika = TikaClient(client=http_client)
            with pytest.raises(TikaExtractionError):
                tika.extract(b"%PDF-1.4")

    with TikaClient(base_url="http://tika:9998", timeout_seconds=15.0) as owned_tika:
        assert owned_tika.base_url == "http://tika:9998"
        assert owned_tika.timeout_seconds == 15.0


def test_resolve_attachment_title_generic_anchor_uses_metadata_or_heading() -> None:
    pdf_url = "https://ts.hust.edu.vn/uploads/2026/bang_phan_vi.pdf"
    official_text = (
        "BỘ GIÁO DỤC VÀ ĐÀO TẠO\n"
        "ĐẠI HỌC BÁCH KHOA HÀ NỘI\n"
        "CỘNG HOÀ XÃ HỘI CHỦ NGHĨA VIỆT NAM\n"
        "Độc lập - Tự do - Hạnh phúc\n"
        "Số: 123/TB-ĐHBK\n"
        "Hà Nội, ngày 10 tháng 08 năm 2026\n"
        "THÔNG BÁO BẢNG PHÂN VỊ QUY ĐỔI ĐIỂM XÉT TUYỂN\n"
        "Nội dung chi tiết bảng quy đổi điểm."
    )

    # 1. Generic anchor ending with "TẠI ĐÂY" -> prefers dc:title when present
    assert (
        resolve_attachment_title(
            "Bảng phân vị quy đổi điểm 2026",
            "Chi tiết bảng quy đổi xem TẠI ĐÂY",
            pdf_url,
            content_text=official_text,
        )
        == "Bảng phân vị quy đổi điểm 2026"
    )

    # 2. Generic anchor without dc:title -> extracts real heading from Tika text
    assert (
        resolve_attachment_title(
            None,
            "Chi tiết bảng quy đổi xem TẠI ĐÂY",
            pdf_url,
            content_text=official_text,
        )
        == "THÔNG BÁO BẢNG PHÂN VỊ QUY ĐỔI ĐIỂM XÉT TUYỂN"
    )

    # 3. Other generic anchor phrases skip anchor in favor of Tika heading
    for generic_anchor in (
        "tại đây",
        "xem tại đây",
        "xem chi tiết",
        "chi tiết",
        "Download",
        "tải về",
        "tải xuống",
        "link",
        "click here",
        "here",
        "xem thêm",
        "file đính kèm",
    ):
        assert (
            resolve_attachment_title(
                None,
                generic_anchor,
                pdf_url,
                content_text=official_text,
            )
            == "THÔNG BÁO BẢNG PHÂN VỊ QUY ĐỔI ĐIỂM XÉT TUYỂN"
        )

    # 4. TikaClient.extract() falls back to pdf:docinfo:title when dc:title is absent
    def docinfo_handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=[
                {
                    "X-TIKA:content": official_text,
                    "pdf:docinfo:title": "Thông báo phân vị từ PDF Info",
                }
            ],
        )

    with httpx.Client(transport=httpx.MockTransport(docinfo_handler)) as http_client:
        tika = TikaClient(client=http_client)
        doc = extract_attachment_document(
            tika,
            raw_bytes=b"%PDF-1.4 dummy",
            doc_type="pdf",
            url_or_filename=pdf_url,
            anchor_text="Chi tiết bảng quy đổi xem TẠI ĐÂY",
        )
        assert doc.title_raw == "Thông báo phân vị từ PDF Info"


def test_resolve_attachment_title_joins_standalone_admin_label_with_next_line() -> None:
    pdf_url = "https://hust.edu.vn/uploads/sys/su-kien-noi-bat/2026_07/co-dau.pdf"

    notice_text = (
        "BỘ GIÁO DỤC VÀ ĐÀO TẠO\n"
        "ĐẠI HỌC BÁCH KHOA HÀ NỘI\n"
        "CỘNG HOÀ XÃ HỘI CHỦ NGHĨA VIỆT NAM\n"
        "Độc lập - Tự do - Hạnh phúc\n"
        "Số: /TB-ĐHBK\n"
        "Hà Nội, ngày tháng năm 2026\n"
        "THÔNG BÁO\n"
        "BẢNG PHÂN VỊ TƯƠNG ĐƯƠNG GIỮA ĐIỂM THI TSA VÀ ĐIỂM THI THPT\n"
        "Thực hiện hướng dẫn của Bộ Giáo dục và Đào tạo...\n"
    )
    assert (
        resolve_attachment_title(None, "xem tại đây", pdf_url, content_text=notice_text)
        == "THÔNG BÁO: BẢNG PHÂN VỊ TƯƠNG ĐƯƠNG GIỮA ĐIỂM THI TSA VÀ ĐIỂM THI THPT"
    )

    decision_text = "ĐẠI HỌC BÁCH KHOA HÀ NỘI\nQUYẾT ĐỊNH:\nVề việc ban hành quy chế học bổng 2026\n"
    assert (
        resolve_attachment_title(None, "tải về", pdf_url, content_text=decision_text)
        == "QUYẾT ĐỊNH: Về việc ban hành quy chế học bổng 2026"
    )

    plan_text = "KẾ HOẠCH\nTổ chức kỳ thi Đánh giá tư duy đợt 1 năm 2026\n"
    assert (
        resolve_attachment_title(None, "", pdf_url, content_text=plan_text)
        == "KẾ HOẠCH: Tổ chức kỳ thi Đánh giá tư duy đợt 1 năm 2026"
    )

    label_only_text = "HƯỚNG DẪN\n"
    assert (
        resolve_attachment_title(None, "", pdf_url, content_text=label_only_text)
        == "HƯỚNG DẪN"
    )


def test_tika_ignores_office_default_and_temp_titles() -> None:
    pptx_url = "https://apcat.hust.edu.vn/wp-content/uploads/2025/03/Poster-A0-Template.pptx"
    slide_text = "PowerPoint Presentation\nThe Scientific Poster Template for ISSC 2025\nAbstract\n"

    for junk_title in (
        "PowerPoint Presentation",
        "Microsoft Word",
        "Microsoft Word - temp_report.docx",
        "Slide 1",
        "Untitled",
        "tmp_1234.pdf",
        "~$draft.docx",
        "123e4567-e89b-12d3-a456-426614174000.pdf",
    ):
        assert (
            resolve_attachment_title(junk_title, "", pptx_url, content_text=slide_text)
            == "The Scientific Poster Template for ISSC 2025"
        )

    def pptx_handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=[
                {
                    "X-TIKA:content": slide_text,
                    "dc:title": "PowerPoint Presentation",
                }
            ],
        )

    with httpx.Client(transport=httpx.MockTransport(pptx_handler)) as http_client:
        tika = TikaClient(client=http_client)
        doc = extract_attachment_document(
            tika,
            raw_bytes=b"PK\x03\x04dummy",
            doc_type="pptx",
            url_or_filename=pptx_url,
        )
        assert doc.title_raw == "The Scientific Poster Template for ISSC 2025"
