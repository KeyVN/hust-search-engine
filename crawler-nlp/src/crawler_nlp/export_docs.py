from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

import psycopg

from crawler_nlp.db import connect_db
from crawler_nlp.ingest_json import load_and_prepare_json

INTRO_FIELDS = ("doc_id", "canonical_url", "subdomain", "doc_type", "title_raw", "intro_raw", "inlink_text_raw")
STRUCTURED_FIELDS = ("doc_id", "canonical_url", "subdomain", "doc_type", "structured_search_text")
SAMPLE_MD_LIMIT = 50


def fetch_rows_from_db(dsn: str | None = None) -> list[dict[str, str]]:
    """Fetch non-deleted documents from PostgreSQL crawled_documents."""
    sql = """
        SELECT doc_id, canonical_url, subdomain, doc_type,
               title_raw, intro_raw, inlink_text_raw, structured_search_text
        FROM crawled_documents
        WHERE sync_status <> 'DELETED'
        ORDER BY canonical_url ASC, doc_id ASC
    """
    with connect_db(dsn) as conn:
        with conn.cursor() as cur:
            cur.execute(sql)
            rows: list[dict[str, str]] = []
            for doc_id, url, subdomain, doc_type, title_raw, intro_raw, inlink_text_raw, structured_search_text in cur.fetchall():
                rows.append({
                    "doc_id": (doc_id or "").strip(),
                    "canonical_url": url or "",
                    "subdomain": subdomain or "",
                    "doc_type": doc_type or "",
                    "title_raw": title_raw or "",
                    "intro_raw": intro_raw or "",
                    "inlink_text_raw": inlink_text_raw or "",
                    "structured_search_text": structured_search_text or "",
                })
            return rows


def load_rows_from_json(input_path: Path) -> list[dict[str, str]]:
    """Build export rows offline from all_extracted_results.json via link_processing."""
    # shortcut: reuses ingest_json.load_and_prepare_json (also runs PyVi); call link_processing directly if offline fallback needs to be faster
    docs = load_and_prepare_json(input_path)
    rows = [
        {
            "doc_id": d.doc_id.strip(),
            "canonical_url": d.canonical_url,
            "subdomain": d.subdomain,
            "doc_type": d.doc_type,
            "title_raw": d.title_raw,
            "intro_raw": d.intro_raw,
            "inlink_text_raw": d.inlink_text_raw,
            "structured_search_text": d.structured_search_text,
        }
        for d in docs
    ]
    rows.sort(key=lambda r: (r["canonical_url"], r["doc_id"]))
    return rows


def load_export_rows(input_path: Path, dsn: str | None = None) -> tuple[str, list[dict[str, str]]]:
    """Load rows from PostgreSQL, falling back to input_path if DB is unavailable."""
    try:
        return ("postgres", fetch_rows_from_db(dsn))
    except psycopg.OperationalError:
        return (str(input_path), load_rows_from_json(input_path))


def render_intro_markdown(rows: Sequence[Mapping[str, str]], limit: int = SAMPLE_MD_LIMIT) -> str:
    """Render readable UTF-8 Markdown for the first `limit` records."""
    sample = rows[:limit]
    lines = [f"# Mẫu {len(sample)} trang đầu (`intro_contents`)\n"]
    for idx, row in enumerate(sample, start=1):
        lines.append(f"## {idx}. {row['title_raw'] or row['canonical_url']}")
        for field in INTRO_FIELDS:
            lines.append(f"- **{field}**: {row[field]}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def export_documents(
    rows: Sequence[Mapping[str, str]],
    output_dir: Path,
    sample_limit: int = SAMPLE_MD_LIMIT,
) -> dict[str, Path]:
    """Write intro_contents.json, intro_contents_sample_50.md, and structured_3part_docs.jsonl."""
    output_dir.mkdir(parents=True, exist_ok=True)
    json_path = output_dir / "intro_contents.json"
    md_path = output_dir / "intro_contents_sample_50.md"
    jsonl_path = output_dir / "structured_3part_docs.jsonl"

    with json_path.open("w", encoding="utf-8", newline="\n") as fp:
        json.dump([{k: row[k] for k in INTRO_FIELDS} for row in rows], fp, ensure_ascii=False, indent=2)
        fp.write("\n")

    md_path.write_text(render_intro_markdown(rows, limit=sample_limit), encoding="utf-8", newline="\n")

    with jsonl_path.open("w", encoding="utf-8", newline="\n") as fp:
        for row in rows:
            fp.write(json.dumps({k: row[k] for k in STRUCTURED_FIELDS}, ensure_ascii=False) + "\n")

    return {"json": json_path, "markdown": md_path, "jsonl": jsonl_path}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Export crawled HUST documents to UTF-8 JSON, Markdown, and JSONL.")
    parser.add_argument("--output-dir", type=Path, default=Path("exports"))
    parser.add_argument("--input", type=Path, default=Path("all_extracted_results.json"))
    args = parser.parse_args(argv)

    source, rows = load_export_rows(args.input)
    paths = export_documents(rows, args.output_dir)
    print(f"Exported {len(rows)} docs from {source} -> {paths['json']}, {paths['markdown']}, {paths['jsonl']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
