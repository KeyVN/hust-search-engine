from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import unicodedata
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import psycopg
from psycopg.conninfo import make_conninfo
from pypdf import PdfReader

from crawler_nlp.db import get_database_dsn
from crawler_nlp.ingest_json import (
    PreparedDocument,
    sync_documents_to_search_service,
    upsert_documents_to_db,
)
from crawler_nlp.link_processing import (
    build_three_part_document_fields,
    normalize_inline_text,
)
from crawler_nlp.url_utils import canonicalize_url, compute_doc_id, extract_subdomain

_TOC_LEADER_RE = re.compile(r"\.{4,}\s*\d+\s*$")
_STANDALONE_PAGE_NUM_RE = re.compile(r"^\d{1,3}$")
_CHAPTER_RE = re.compile(
    r"^(?:CHƯƠNG|Chương)\s+([IVXLCDM]+|\d+)(?:\s*[:.\-–—]\s*(.+)|\s+(.+))?$"
)
_ARTICLE_RE = re.compile(r"^(?:ĐIỀU|Điều)\s+(\d+)\s*[.:]\s+(.+)$")
_DECISION_TITLE_RE = re.compile(r"Về việc ban hành\s+(.+)", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class RegulationArticle:
    chapter_number: str
    chapter_title: str
    article_number: int
    article_title: str
    page_start: int
    page_end: int
    content: str


def _normalize_line(text: str) -> str:
    normalized = unicodedata.normalize("NFC", text).replace("\u00a0", " ").replace("\u202f", " ")
    return " ".join(normalized.split())


def extract_pdf_pages(pdf_path: Path) -> list[str]:
    """Read raw UTF-8/NFC text per page from a PDF file."""
    reader = PdfReader(str(pdf_path))
    return [
        unicodedata.normalize("NFC", page.extract_text() or "")
        for page in reader.pages
    ]


def detect_document_title(pages: Sequence[str], pdf_path: Path) -> str:
    """Detect regulation title from cover pages, falling back to filename stem."""
    for raw_page in pages[:3]:
        for raw_line in raw_page.splitlines():
            line = _normalize_line(raw_line)
            match = _DECISION_TITLE_RE.match(line)
            if match:
                return match.group(1).strip(" .")
    return pdf_path.stem


def _is_toc_page(lines: Sequence[str]) -> bool:
    if any(line.upper() == "MỤC LỤC" for line in lines[:3]):
        return True
    leader_hits = sum(1 for line in lines if _TOC_LEADER_RE.search(line))
    return leader_hits >= 3


def _clean_page_lines(raw_page: str) -> list[str]:
    lines = [_normalize_line(line) for line in raw_page.splitlines()]
    non_empty = [line for line in lines if line]
    if not non_empty or _is_toc_page(non_empty):
        return []
    if _STANDALONE_PAGE_NUM_RE.match(non_empty[0]):
        non_empty = non_empty[1:]
    return [line for line in non_empty if not _TOC_LEADER_RE.search(line)]


def parse_chapters_and_articles(pages: Sequence[str]) -> list[RegulationArticle]:
    """Split PDF page texts into structured Chương and Điều records."""
    indexed_lines: list[tuple[int, str]] = []
    for page_num, raw_page in enumerate(pages, start=1):
        for line in _clean_page_lines(raw_page):
            indexed_lines.append((page_num, line))

    # shortcut: skips pre-CHƯƠNG preamble (cover Quyết định Điều 1-2) when chapters exist; add preamble mode if cover articles need separate indexing
    has_chapters = any(_CHAPTER_RE.match(line) for _, line in indexed_lines)
    seen_first_chapter = not has_chapters

    articles: list[RegulationArticle] = []
    chapter_num = ""
    chapter_title_parts: list[str] = []
    collecting_chapter_title = False

    art_num: int | None = None
    art_title = ""
    art_page_start = 1
    art_page_end = 1
    art_lines: list[str] = []

    def flush_article() -> None:
        nonlocal art_num, art_title, art_lines
        if art_num is None:
            return
        articles.append(
            RegulationArticle(
                chapter_number=chapter_num,
                chapter_title=" ".join(chapter_title_parts).strip(),
                article_number=art_num,
                article_title=art_title,
                page_start=art_page_start,
                page_end=art_page_end,
                content="\n".join(art_lines).strip(),
            )
        )
        art_num = None
        art_title = ""
        art_lines = []

    for page_num, line in indexed_lines:
        chap_match = _CHAPTER_RE.match(line)
        if chap_match:
            flush_article()
            seen_first_chapter = True
            chapter_num = chap_match.group(1).strip()
            inline_title = (chap_match.group(2) or chap_match.group(3) or "").strip()
            chapter_title_parts = [inline_title] if inline_title else []
            collecting_chapter_title = not bool(inline_title)
            continue

        if not seen_first_chapter:
            continue

        art_match = _ARTICLE_RE.match(line)
        if art_match:
            flush_article()
            collecting_chapter_title = False
            art_num = int(art_match.group(1))
            art_title = art_match.group(2).strip()
            art_page_start = page_num
            art_page_end = page_num
            art_lines = []
            continue

        if collecting_chapter_title and art_num is None:
            chapter_title_parts.append(line)
        elif art_num is not None:
            art_lines.append(line)
            art_page_end = page_num

    flush_article()
    return articles


def extract_chapters_and_articles(pdf_path: Path) -> tuple[str, list[RegulationArticle]]:
    """Extract document title and all structured Chương - Điều items from a PDF."""
    pages = extract_pdf_pages(pdf_path)
    doc_title = detect_document_title(pages, pdf_path)
    return doc_title, parse_chapters_and_articles(pages)


def load_articles_from_json(json_path: Path) -> tuple[str, list[RegulationArticle]]:
    """Load document_title and RegulationArticle list from an exported *_articles.json file."""
    payload = json.loads(json_path.read_text(encoding="utf-8"))
    doc_title = str(payload.get("document_title") or json_path.stem)
    articles = [
        RegulationArticle(
            chapter_number=str(item.get("chapter_number") or ""),
            chapter_title=str(item.get("chapter_title") or ""),
            article_number=int(item["article_number"]),
            article_title=str(item["article_title"]),
            page_start=int(item["page_start"]),
            page_end=int(item["page_end"]),
            content=str(item.get("content") or ""),
        )
        for item in (payload.get("articles") or [])
    ]
    return doc_title, articles


def articles_to_prepared_documents(
    articles: Sequence[RegulationArticle],
    *,
    doc_title: str,
    base_url: str,
    crawled_at: datetime | None = None,
) -> list[PreparedDocument]:
    """Convert RegulationArticles into 3-part PyVi-tokenized PreparedDocuments."""
    ts = crawled_at or datetime.now(timezone.utc)
    clean_base = base_url.strip()
    docs: list[PreparedDocument] = []

    for art in articles:
        if art.chapter_number:
            raw_url = (
                f"{clean_base}?chuong={art.chapter_number}"
                f"&dieu={art.article_number}&page={art.page_start}"
            )
            title_raw = (
                f"Điều {art.article_number}. {art.article_title} "
                f"— Chương {art.chapter_number}: {art.chapter_title}"
            )
        else:
            raw_url = f"{clean_base}?dieu={art.article_number}&page={art.page_start}"
            title_raw = f"Điều {art.article_number}. {art.article_title}"

        canonical_url = canonicalize_url(raw_url)
        doc_id = compute_doc_id(canonical_url)
        subdomain = extract_subdomain(canonical_url) or "hust.edu.vn"

        page_label = (
            f"Trang {art.page_start}"
            if art.page_start == art.page_end
            else f"Trang {art.page_start}-{art.page_end}"
        )
        sapo = (
            f"{normalize_inline_text(doc_title)} | Chương {art.chapter_number}: {art.chapter_title} ({page_label})"
            if art.chapter_number
            else f"{normalize_inline_text(doc_title)} ({page_label})"
        )

        fields = build_three_part_document_fields(
            title_raw=title_raw,
            sapo=sapo,
            body_raw=art.content,
            inlink_text_raw="",
        )
        content_hash = hashlib.sha256(
            f"{fields.title_raw}\n{art.content}".encode("utf-8")
        ).hexdigest()

        docs.append(
            PreparedDocument(
                doc_id=doc_id,
                canonical_url=canonical_url,
                subdomain=subdomain,
                doc_type="pdf",
                title_raw=fields.title_raw,
                title_segmented=fields.title_segmented,
                title_ascii=fields.title_ascii,
                content_raw=fields.content_raw,
                content_segmented=fields.content_segmented,
                content_ascii=fields.content_ascii,
                content_hash=content_hash,
                is_scanned=False,
                published_at=None,
                crawled_at=ts,
                intro_raw=fields.intro_raw,
                intro_segmented=fields.intro_segmented,
                intro_ascii=fields.intro_ascii,
                inlink_text_raw="",
                structured_search_text=fields.structured_search_text,
            )
        )
    return docs


def summarize_chapters(articles: Sequence[RegulationArticle]) -> list[dict[str, Any]]:
    """Group articles into an ordered chapter summary."""
    chapters: dict[str, dict[str, Any]] = {}
    for art in articles:
        key = art.chapter_number or "_"
        if key not in chapters:
            chapters[key] = {
                "chapter_number": art.chapter_number,
                "chapter_title": art.chapter_title,
                "article_count": 0,
                "first_article": art.article_number,
                "last_article": art.article_number,
                "page_start": art.page_start,
                "page_end": art.page_end,
            }
        entry = chapters[key]
        entry["article_count"] += 1
        entry["last_article"] = art.article_number
        entry["page_end"] = max(entry["page_end"], art.page_end)
    return list(chapters.values())


def export_extracted_articles(
    articles: Sequence[RegulationArticle],
    *,
    doc_title: str,
    output_dir: Path,
    stem: str,
) -> dict[str, Path]:
    """Write structured JSON and readable Markdown for extracted chapters & articles."""
    output_dir.mkdir(parents=True, exist_ok=True)
    json_path = output_dir / f"{stem}_articles.json"
    md_path = output_dir / f"{stem}_articles.md"

    chapters = summarize_chapters(articles)
    payload = {
        "document_title": doc_title,
        "chapter_count": len(chapters),
        "article_count": len(articles),
        "chapters": chapters,
        "articles": [asdict(a) for a in articles],
    }
    json_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )

    md_lines = [
        f"# {doc_title}",
        "",
        f"- **Tổng số chương**: {len(chapters)}",
        f"- **Tổng số điều**: {len(articles)}",
        "",
    ]
    current_chapter = None
    for art in articles:
        if art.chapter_number and art.chapter_number != current_chapter:
            current_chapter = art.chapter_number
            md_lines.append(f"## CHƯƠNG {art.chapter_number}: {art.chapter_title}")
            md_lines.append("")
        page_label = (
            f"Trang {art.page_start}"
            if art.page_start == art.page_end
            else f"Trang {art.page_start}-{art.page_end}"
        )
        md_lines.append(f"### Điều {art.article_number}. {art.article_title} ({page_label})")
        md_lines.append("")
        md_lines.append(art.content)
        md_lines.append("")

    md_path.write_text("\n".join(md_lines).rstrip() + "\n", encoding="utf-8", newline="\n")
    return {"json": json_path, "markdown": md_path}


def search_articles(
    query: str,
    *,
    search_service_base_url: str,
    size: int = 5,
    doc_type: str | None = "pdf",
    use_synonyms: bool = True,
    use_prf: bool = False,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Query search-service GET /api/search for indexed regulation articles."""
    params: dict[str, Any] = {
        "q": query,
        "size": size,
        "useSynonyms": str(use_synonyms).lower(),
        "usePrf": str(use_prf).lower(),
        "debug": "true",
    }
    if doc_type:
        params["docType"] = doc_type

    endpoint = f"{search_service_base_url.rstrip('/')}/api/search"
    owns_client = client is None
    http_client = client or httpx.Client(timeout=10.0)
    try:
        resp = http_client.get(endpoint, params=params)
        resp.raise_for_status()
        return resp.json()
    finally:
        if owns_client:
            http_client.close()


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Tách Chương - Điều từ PDF quy chế HUST, lập chỉ mục Lucene và tìm kiếm."
    )
    parser.add_argument(
        "input_file",
        nargs="?",
        type=Path,
        default=None,
        help="Đường dẫn tệp PDF hoặc tệp *_articles.json đã xuất.",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("exports"),
        help="Thư mục lưu tệp JSON và Markdown sau khi tách (mặc định: exports).",
    )
    parser.add_argument(
        "--doc-title",
        type=str,
        default=None,
        help="Ghi đè tiêu đề văn bản (mặc định tự nhận diện từ trang bìa PDF).",
    )
    parser.add_argument(
        "--base-url",
        type=str,
        default=None,
        help="URL gốc chuẩn hóa đại diện cho tệp PDF (mặc định: https://ctt.hust.edu.vn/docs/<tên-file>).",
    )
    parser.add_argument(
        "--sync",
        action="store_true",
        help="Đẩy các Điều đã tách sang search-service (và PostgreSQL nếu khả dụng) để lập chỉ mục Lucene.",
    )
    parser.add_argument(
        "--query",
        action="append",
        default=[],
        help="Truy vấn tìm kiếm trên chỉ mục Lucene (có thể truyền nhiều lần).",
    )
    parser.add_argument(
        "-i",
        "--interactive",
        action="store_true",
        help="Mở chế độ nhập từ khóa tìm kiếm tương tác liên tục trên terminal.",
    )
    parser.add_argument(
        "--size",
        type=int,
        default=5,
        help="Số kết quả tối đa mỗi câu truy vấn (mặc định: 5).",
    )
    parser.add_argument(
        "--search-url",
        type=str,
        default=os.getenv("SEARCH_SERVICE_BASE_URL", "http://localhost:18080"),
        help="Địa chỉ search-service (mặc định: http://localhost:18080).",
    )
    parser.add_argument(
        "--api-key",
        type=str,
        default=os.getenv("INTERNAL_API_KEY", "changeme_internal_api_key"),
        help="Khóa X-Internal-Api-Key để đồng bộ chỉ mục.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    parser = build_arg_parser()
    args = parser.parse_args(argv)

    if args.input_file is None and not args.query and not args.interactive:
        parser.error("Cần truyền tệp PDF / JSON đã xuất, cờ --query hoặc --interactive.")

    if args.input_file is not None:
        is_json = args.input_file.suffix.lower() == ".json"
        if is_json:
            detected_title, articles = load_articles_from_json(args.input_file)
            doc_title = args.doc_title or detected_title
            chapters = summarize_chapters(articles)
            print(
                f"Đã nạp bộ dữ liệu đã xuất '{doc_title}' từ {args.input_file}: "
                f"{len(chapters)} chương, {len(articles)} điều."
            )
        else:
            detected_title, articles = extract_chapters_and_articles(args.input_file)
            doc_title = args.doc_title or detected_title
            chapters = summarize_chapters(articles)
            paths = export_extracted_articles(
                articles,
                doc_title=doc_title,
                output_dir=args.output_dir,
                stem=args.input_file.stem.lower(),
            )
            print(
                f"Đã tách '{doc_title}': {len(chapters)} chương, {len(articles)} điều "
                f"-> {paths['json']}, {paths['markdown']}"
            )
        for ch in chapters:
            label = f"Chương {ch['chapter_number']}: {ch['chapter_title']}" if ch["chapter_number"] else "Không chia chương"
            print(
                f"  - {label} "
                f"(Điều {ch['first_article']}..{ch['last_article']}, "
                f"{ch['article_count']} điều, trang {ch['page_start']}..{ch['page_end']})"
            )

        if args.sync:
            source_name = (
                args.input_file.stem.removesuffix("_articles") + ".pdf"
                if is_json
                else args.input_file.name
            )
            base_url = args.base_url or f"https://ctt.hust.edu.vn/docs/{source_name}"
            docs = articles_to_prepared_documents(
                articles,
                doc_title=doc_title,
                base_url=base_url,
            )
            fast_dsn = make_conninfo(get_database_dsn(), connect_timeout=2)
            db_available = False
            try:
                upserted = upsert_documents_to_db(docs, dsn=fast_dsn)
                db_available = True
                print(f"Đã lưu {upserted} điều vào PostgreSQL (PENDING_UPSERT).")
            except psycopg.OperationalError:
                print("PostgreSQL không chạy -> đồng bộ trực tiếp sang chỉ mục Lucene.")

            stats = sync_documents_to_search_service(
                docs,
                search_service_base_url=args.search_url,
                internal_api_key=args.api_key,
                update_db=db_available,
                dsn=fast_dsn if db_available else None,
            )
            print(
                f"Đồng bộ Lucene hoàn tất: synced={stats['synced']}, "
                f"failed={stats['failed']}, batches={stats['batches']}."
            )
            if stats["failed"] > 0:
                return 1

    def _run_and_print_query(q: str) -> None:
        try:
            result = search_articles(q, search_service_base_url=args.search_url, size=args.size)
        except httpx.HTTPError as exc:
            print(f"Không kết nối được search-service tại {args.search_url}: {exc}", file=sys.stderr)
            return
        print(
            f"\n=== Truy vấn: {q!r} | Tổng khớp: {result.get('totalHits', 0)} "
            f"| {result.get('tookMs', 0)} ms ==="
        )
        debug = result.get("debug") or {}
        if debug.get("segmentedQuery"):
            print(f"  [PyVi]: {debug['segmentedQuery']} | [ASCII]: {debug.get('asciiQuery', '')}")
        for idx, item in enumerate(result.get("items") or [], start=1):
            snippet = re.sub(r"</?mark>", "", item.get("snippet") or "")
            print(
                f"  {idx}. [BM25={item.get('score', 0):.3f}] {item.get('title')}\n"
                f"     URL: {item.get('url')}\n"
                f"     Trích đoạn: {snippet}"
            )

    for q in args.query:
        _run_and_print_query(q)

    if args.interactive:
        print(f"\nChế độ tra cứu tương tác ({args.search_url}) — nhấn Enter trên dòng trống để thoát.")
        while True:
            try:
                q = input("\nNhập câu tìm kiếm > ").strip()
            except (EOFError, KeyboardInterrupt):
                print()
                break
            if not q:
                break
            _run_and_print_query(q)

    return 0


if __name__ == "__main__":
    sys.exit(main())
