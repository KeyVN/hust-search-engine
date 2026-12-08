from __future__ import annotations

import argparse
import json
import logging
import sys
from collections.abc import Sequence
from dataclasses import replace
from typing import Any

from crawler_nlp.config import CrawlerSettings
from crawler_nlp.scheduler import CrawlCycleSummary, run_crawl_cycle


def _parse_seeds(raw_seeds: Sequence[str] | None) -> tuple[str, ...] | None:
    if raw_seeds is None:
        return None
    parsed: list[str] = []
    for chunk in raw_seeds:
        for part in chunk.replace("\n", ",").split(","):
            cleaned = part.strip()
            if cleaned:
                parsed.append(cleaned)
    return tuple(parsed)


def build_arg_parser() -> argparse.ArgumentParser:
    """Build CLI argument parser for running a single incremental crawl cycle."""
    parser = argparse.ArgumentParser(
        description="Run one incremental HUST crawl cycle (Scrapy/Playwright -> Tika -> PostgreSQL -> search-service)."
    )
    parser.add_argument(
        "--max-pages",
        type=int,
        default=None,
        help="Override MAX_PAGES for this crawl cycle.",
    )
    parser.add_argument(
        "--max-depth",
        type=int,
        default=None,
        help="Override MAX_DEPTH for this crawl cycle.",
    )
    parser.add_argument(
        "--seeds",
        action="append",
        default=None,
        help="Seed URL(s); repeatable or comma-separated.",
    )
    sync_group = parser.add_mutually_exclusive_group()
    sync_group.add_argument(
        "--db-only",
        action="store_true",
        help="Persist crawled documents into PostgreSQL without syncing to search-service.",
    )
    sync_group.add_argument(
        "--sync",
        action="store_true",
        help="Persist crawled documents into PostgreSQL and sync pending changes to search-service (default).",
    )
    parser.add_argument(
        "--no-playwright",
        action="store_true",
        help="Disable Playwright browser rendering for SPA pages and thin-HTML fallbacks.",
    )
    parser.add_argument(
        "--search-url",
        type=str,
        default=None,
        help="Override SEARCH_SERVICE_BASE_URL for this crawl cycle.",
    )
    parser.add_argument(
        "--tika-url",
        type=str,
        default=None,
        help="Override TIKA_BASE_URL for this crawl cycle.",
    )
    parser.add_argument(
        "--api-key",
        type=str,
        default=None,
        help="Override INTERNAL_API_KEY for this crawl cycle.",
    )
    return parser


def _build_settings(
    args: argparse.Namespace,
    parser: argparse.ArgumentParser,
    *,
    base_settings: CrawlerSettings | None = None,
) -> tuple[CrawlerSettings, tuple[str, ...] | None]:
    base = base_settings or CrawlerSettings.from_env()
    overrides: dict[str, Any] = {}

    if args.max_pages is not None:
        if args.max_pages < 0:
            parser.error("--max-pages must be >= 0")
        overrides["max_pages"] = args.max_pages

    if args.max_depth is not None:
        if args.max_depth < 0:
            parser.error("--max-depth must be >= 0")
        overrides["max_depth"] = args.max_depth

    parsed_seeds = _parse_seeds(args.seeds)
    if parsed_seeds is not None:
        if not parsed_seeds:
            parser.error("--seeds must contain at least one non-empty URL")
        overrides["seed_urls"] = parsed_seeds

    if args.search_url is not None:
        cleaned_search = args.search_url.strip()
        if not cleaned_search:
            parser.error("--search-url must not be blank")
        overrides["search_service_base_url"] = cleaned_search

    if args.tika_url is not None:
        cleaned_tika = args.tika_url.strip()
        if not cleaned_tika:
            parser.error("--tika-url must not be blank")
        overrides["tika_base_url"] = cleaned_tika

    if args.api_key is not None:
        cleaned_key = args.api_key.strip()
        if not cleaned_key:
            parser.error("--api-key must not be blank")
        overrides["internal_api_key"] = cleaned_key

    effective_settings = replace(base, **overrides) if overrides else base
    return effective_settings, parsed_seeds


def format_summary(summary: CrawlCycleSummary) -> str:
    """Render a clear, single-block summary string containing all CrawlCycleSummary metrics."""
    doc_types_json = json.dumps(summary.doc_type_counts, ensure_ascii=False, sort_keys=True)
    return (
        f"Crawl cycle summary:\n"
        f"  run_id: {summary.run_id}\n"
        f"  status: {summary.status}\n"
        f"  pages_crawled: {summary.pages_crawled}\n"
        f"  items_seen: {summary.items_seen}\n"
        f"  html_upserted: {summary.html_upserted}\n"
        f"  attachment_upserted: {summary.attachment_upserted}\n"
        f"  unchanged_skipped: {summary.unchanged_skipped}\n"
        f"  gone_marked: {summary.gone_marked}\n"
        f"  transient_failures: {summary.transient_failures}\n"
        f"  docs_upserted: {summary.docs_upserted}\n"
        f"  docs_deleted: {summary.docs_deleted}\n"
        f"  errors_count: {summary.errors_count}\n"
        f"  doc_type_counts: {doc_types_json}"
    )


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point for `python -m crawler_nlp.run_crawl`."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    effective_settings, parsed_seeds = _build_settings(args, parser)

    sync = not args.db_only
    enable_playwright = not args.no_playwright

    try:
        summary = run_crawl_cycle(
            effective_settings,
            seeds=parsed_seeds,
            sync=sync,
            enable_playwright=enable_playwright,
        )
    except Exception as exc:
        print(f"Crawl cycle status=FAILED: {exc}", file=sys.stderr)
        return 1

    print(format_summary(summary))
    return 0 if summary.status == "COMPLETED" else 1


if __name__ == "__main__":
    sys.exit(main())
