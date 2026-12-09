from __future__ import annotations

import argparse
import json
import logging
import sys
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any

from crawler_nlp.config import CrawlerSettings
from crawler_nlp.frontier import get_frontier_stats, seed_frontier_urls
from crawler_nlp.parallel_crawler import ParallelCrawlSummary, run_parallel_crawl
from crawler_nlp.scheduler import (
    CrawlCycleSummary,
    DiscoveryAndSeedingSummary,
    run_crawl_cycle,
    run_discovery_and_seeding,
)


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
    parser.add_argument(
        "--discover-subdomains",
        action="store_true",
        help="Discover and probe *.hust.edu.vn subdomains, save to PostgreSQL, and seed frontier.",
    )
    parser.add_argument(
        "--harvest-sitemaps",
        action="store_true",
        help="Harvest robots.txt and XML sitemaps for discovered/seed HUST hosts and seed frontier.",
    )
    parser.add_argument(
        "--seed-from-links",
        action="store_true",
        help="Seed crawl_frontier from unvisited target_urls recorded in document_links.",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=None,
        help="Number of parallel frontier crawl workers (enables parallel frontier crawl mode).",
    )
    parser.add_argument(
        "--waves",
        type=int,
        default=None,
        help="Number of parallel frontier crawl waves to execute (enables parallel mode).",
    )
    parser.add_argument(
        "--wave-size",
        type=int,
        default=None,
        help="Target URLs leased per parallel wave (enables parallel mode).",
    )
    parser.add_argument(
        "--continuous",
        action="store_true",
        help="Keep running parallel frontier waves until frontier is exhausted or MAX_PAGES is reached.",
    )
    parser.add_argument(
        "--max-pages-per-subdomain",
        type=int,
        default=None,
        help="Override MAX_PAGES_PER_SUBDOMAIN for parallel frontier leasing (0 = unlimited).",
    )
    parser.add_argument(
        "--tika-concurrency",
        type=int,
        default=None,
        help="Override TIKA_CONCURRENCY thread pool size for parallel attachment extraction.",
    )
    parser.add_argument(
        "--stats",
        action="store_true",
        help="Print overall frontier totals and per-subdomain coverage statistics.",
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

    if args.workers is not None:
        if args.workers < 1:
            parser.error("--workers must be >= 1")
        overrides["crawl_workers"] = args.workers

    if args.waves is not None and args.waves < 1:
        parser.error("--waves must be >= 1")

    if args.wave_size is not None:
        if args.wave_size < 1:
            parser.error("--wave-size must be >= 1")
        overrides["wave_size"] = args.wave_size

    if args.max_pages_per_subdomain is not None:
        if args.max_pages_per_subdomain < 0:
            parser.error("--max-pages-per-subdomain must be >= 0")
        overrides["max_pages_per_subdomain"] = args.max_pages_per_subdomain

    if args.tika_concurrency is not None:
        if args.tika_concurrency < 1:
            parser.error("--tika-concurrency must be >= 1")
        overrides["tika_concurrency"] = args.tika_concurrency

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


def format_discovery_summary(summary: DiscoveryAndSeedingSummary) -> str:
    """Render a readable report for subdomain discovery, sitemap harvest, and frontier seeding."""
    return (
        f"Discovery & seeding summary:\n"
        f"  subdomains_discovered: {summary.subdomains_discovered}\n"
        f"  subdomains_alive: {summary.subdomains_alive}\n"
        f"  subdomains_saved: {summary.subdomains_saved}\n"
        f"  subdomain_seeds_inserted: {summary.subdomain_seeds_inserted}\n"
        f"  sitemaps_scanned: {summary.sitemaps_scanned}\n"
        f"  sitemaps_fetched: {summary.sitemaps_fetched}\n"
        f"  sitemap_urls_found: {summary.sitemap_urls_found}\n"
        f"  sitemap_seeds_inserted: {summary.sitemap_seeds_inserted}\n"
        f"  document_link_seeds_inserted: {summary.document_link_seeds_inserted}\n"
        f"  settings_seeds_inserted: {summary.settings_seeds_inserted}\n"
        f"  total_frontier_seeded: {summary.total_frontier_seeded}\n"
        f"  errors_count: {len(summary.errors)}"
    )


def format_parallel_summary(summary: ParallelCrawlSummary) -> str:
    """Render a single-block summary string containing all ParallelCrawlSummary metrics."""
    doc_types_json = json.dumps(summary.doc_type_counts, ensure_ascii=False, sort_keys=True)
    return (
        f"Parallel crawl summary:\n"
        f"  run_id: {summary.run_id}\n"
        f"  status: {summary.status}\n"
        f"  waves_completed: {summary.waves_completed}\n"
        f"  workers: {summary.workers}\n"
        f"  pages_crawled: {summary.pages_crawled}\n"
        f"  items_seen: {summary.items_seen}\n"
        f"  html_upserted: {summary.html_upserted}\n"
        f"  attachment_upserted: {summary.attachment_upserted}\n"
        f"  unchanged_skipped: {summary.unchanged_skipped}\n"
        f"  gone_marked: {summary.gone_marked}\n"
        f"  transient_failures: {summary.transient_failures}\n"
        f"  docs_upserted: {summary.docs_upserted}\n"
        f"  docs_deleted: {summary.docs_deleted}\n"
        f"  new_urls_seeded: {summary.new_urls_seeded}\n"
        f"  errors_count: {summary.errors_count}\n"
        f"  doc_type_counts: {doc_types_json}"
    )


def _stat_attr(entry: Any, field: str, default: int = 0) -> int:
    if isinstance(entry, Mapping):
        return int(entry.get(field, default) or 0)
    return int(getattr(entry, field, default) or 0)


def format_frontier_stats(stats: Mapping[str, Any]) -> str:
    """Render overall frontier status totals and per-subdomain coverage breakdown."""
    lines = [
        "Frontier coverage stats:",
        f"  total: {int(stats.get('total', 0) or 0)}",
        f"  pending: {int(stats.get('pending', 0) or 0)}",
        f"  leased: {int(stats.get('leased', 0) or 0)}",
        f"  done: {int(stats.get('done', 0) or 0)}",
        f"  failed: {int(stats.get('failed', 0) or 0)}",
        f"  skipped: {int(stats.get('skipped', 0) or 0)}",
        f"  crawled_docs: {int(stats.get('crawled_docs', 0) or 0)}",
    ]
    subdomains = stats.get("subdomains") or {}
    if isinstance(subdomains, Mapping) and subdomains:
        lines.append("  subdomains:")
        for host in sorted(subdomains):
            cov = subdomains[host]
            lines.append(
                "    "
                f"{host}: pending={_stat_attr(cov, 'pending')} "
                f"leased={_stat_attr(cov, 'leased')} "
                f"done={_stat_attr(cov, 'done')} "
                f"failed={_stat_attr(cov, 'failed')} "
                f"skipped={_stat_attr(cov, 'skipped')} "
                f"crawled_docs={_stat_attr(cov, 'crawled_docs')} "
                f"total_frontier={_stat_attr(cov, 'total_frontier')}"
            )
    return "\n".join(lines)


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

    run_discovery_steps = bool(
        args.discover_subdomains or args.harvest_sitemaps or args.seed_from_links
    )
    run_parallel_steps = bool(
        args.workers is not None
        or args.waves is not None
        or args.wave_size is not None
        or args.continuous
    )
    run_stats_step = bool(args.stats)

    if not (run_discovery_steps or run_parallel_steps or run_stats_step):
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

    parallel_summary: ParallelCrawlSummary | None = None
    try:
        if run_discovery_steps:
            discovery_summary = run_discovery_and_seeding(
                effective_settings,
                seeds=parsed_seeds,
                do_discover_subdomains=args.discover_subdomains,
                do_harvest_sitemaps=args.harvest_sitemaps,
                do_seed_from_links=args.seed_from_links,
                do_seed_settings_urls=bool(
                    parsed_seeds is not None
                    or args.discover_subdomains
                    or args.harvest_sitemaps
                ),
            )
            print(format_discovery_summary(discovery_summary))
        elif run_parallel_steps and parsed_seeds is not None:
            seed_frontier_urls(
                parsed_seeds,
                discovery_source="seed",
                default_depth=0,
                default_priority=5,
            )

        if run_parallel_steps:
            parallel_summary = run_parallel_crawl(
                effective_settings,
                workers=args.workers,
                waves=args.waves if args.waves is not None else 1,
                wave_size=args.wave_size,
                continuous=args.continuous,
                tika_concurrency=args.tika_concurrency,
                max_pages_per_subdomain=args.max_pages_per_subdomain,
                sync=sync,
                enable_playwright=enable_playwright,
            )
            print(format_parallel_summary(parallel_summary))

        if run_stats_step:
            stats = get_frontier_stats()
            print(format_frontier_stats(stats))
    except Exception as exc:
        print(f"Crawl cycle status=FAILED: {exc}", file=sys.stderr)
        return 1

    if parallel_summary is not None and parallel_summary.status != "COMPLETED":
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
