from __future__ import annotations

import argparse
import csv
import json
import sys
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

# Support running both as `python evaluation/run_eval.py` and `python -m evaluation.run_eval`.
_THIS_DIR = Path(__file__).resolve().parent
if str(_THIS_DIR.parent) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR.parent))

from evaluation.metrics import aggregate_metrics, evaluate_query  # noqa: E402

HASH_ROUTED_SPA_HOSTS: frozenset[str] = frozenset({"sv-ctt.hust.edu.vn"})
_TRACKING_EXACT_PARAMS: frozenset[str] = frozenset({"fbclid", "gclid"})


@dataclass(frozen=True, slots=True)
class EvalConfig:
    name: str
    use_synonyms: bool
    use_prf: bool


EVAL_CONFIGS: tuple[EvalConfig, ...] = (
    EvalConfig(name="baseline", use_synonyms=False, use_prf=False),
    EvalConfig(name="+synonym", use_synonyms=True, use_prf=False),
    EvalConfig(name="+prf", use_synonyms=False, use_prf=True),
    EvalConfig(name="+synonym+prf", use_synonyms=True, use_prf=True),
)


def canonicalize_url(raw_url: str) -> str:
    """Canonicalize URL identically to crawler_nlp.url_utils for qrels matching."""
    cleaned = raw_url.strip()
    parts = urllib.parse.urlsplit(cleaned)

    scheme = parts.scheme.lower()
    hostname = (parts.hostname or "").lower()
    port = parts.port
    if not hostname:
        netloc = parts.netloc.lower()
    elif (scheme == "http" and port == 80) or (scheme == "https" and port == 443) or port is None:
        netloc = hostname
    else:
        netloc = f"{hostname}:{port}"

    path = parts.path or "/"
    if len(path) > 1:
        path = path.rstrip("/") or "/"

    filtered = [
        (k, v)
        for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
        if not (k.lower().startswith("utm_") or k.lower() in _TRACKING_EXACT_PARAMS)
    ]
    filtered.sort(key=lambda item: (item[0], item[1]))
    query = urllib.parse.urlencode(filtered, doseq=True)

    fragment = ""
    if hostname in HASH_ROUTED_SPA_HOSTS and parts.fragment.startswith("/"):
        fragment = parts.fragment

    return urllib.parse.urlunsplit((scheme, netloc, path, query, fragment))


def fetch_search_results(
    base_url: str,
    query: str,
    *,
    use_synonyms: bool,
    use_prf: bool,
    size: int = 10,
    prf_k: int = 5,
    prf_m: int = 5,
    timeout: float = 15.0,
) -> tuple[list[str], float]:
    """Call GET /api/search and return (canonical_urls, took_ms)."""
    params = urllib.parse.urlencode(
        {
            "q": query,
            "page": 0,
            "size": size,
            "useSynonyms": str(use_synonyms).lower(),
            "usePrf": str(use_prf).lower(),
            "prfK": prf_k,
            "prfM": prf_m,
            "debug": "false",
        }
    )
    url = f"{base_url.rstrip('/')}/api/search?{params}"
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8"))

    items = payload.get("items") or []
    urls = [canonicalize_url(str(item["url"])) for item in items if item.get("url")]
    took_ms = float(payload.get("tookMs") or 0.0)
    return urls, took_ms


def run_benchmark(
    queries: Sequence[Mapping[str, Any]],
    qrels: Mapping[str, Mapping[str, int]],
    *,
    base_url: str,
    configs: Sequence[EvalConfig] = EVAL_CONFIGS,
    fetcher: Callable[..., tuple[list[str], float]] = fetch_search_results,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, dict[str, float]]]]:
    """Run all configurations over queries and compute overall + per-category metrics."""
    summary_rows: list[dict[str, Any]] = []
    by_category: dict[str, dict[str, dict[str, float]]] = {}

    for cfg in configs:
        per_query: list[dict[str, float]] = []
        cat_buckets: dict[str, list[dict[str, float]]] = {}
        latencies: list[float] = []

        for q in queries:
            qid = str(q["query_id"])
            qtext = str(q["query"])
            category = str(q.get("category") or "general")
            qrel = qrels.get(qid, {})

            urls, took_ms = fetcher(
                base_url,
                qtext,
                use_synonyms=cfg.use_synonyms,
                use_prf=cfg.use_prf,
            )
            scores = evaluate_query(urls, qrel)
            per_query.append(scores)
            cat_buckets.setdefault(category, []).append(scores)
            latencies.append(took_ms)

        agg = aggregate_metrics(per_query)
        avg_took_ms = sum(latencies) / len(latencies) if latencies else 0.0
        summary_rows.append(
            {
                "config": cfg.name,
                "p_at_5": agg["p_at_5"],
                "p_at_10": agg["p_at_10"],
                "recall_at_10": agg["recall_at_10"],
                "mrr": agg["mrr"],
                "ndcg_at_10": agg["ndcg_at_10"],
                "avg_took_ms": avg_took_ms,
                "num_queries": len(per_query),
            }
        )
        by_category[cfg.name] = {
            cat: aggregate_metrics(rows) for cat, rows in sorted(cat_buckets.items())
        }

    return summary_rows, by_category


def format_markdown_report(
    summary_rows: Sequence[Mapping[str, Any]],
    by_category: Mapping[str, Mapping[str, Mapping[str, float]]],
) -> str:
    """Format benchmark results into a clean GitHub-flavored Markdown report."""
    lines = [
        "# HUST Search Engine — Báo cáo đánh giá truy hồi thông tin (IR)",
        "",
        "## Tổng hợp 4 cấu hình",
        "",
        "| Cấu hình | P@5 | P@10 | Recall@10 | MRR | NDCG@10 | Avg Latency (ms) | Số truy vấn |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for row in summary_rows:
        lines.append(
            f"| `{row['config']}` | {row['p_at_5']:.4f} | {row['p_at_10']:.4f} | "
            f"{row['recall_at_10']:.4f} | {row['mrr']:.4f} | {row['ndcg_at_10']:.4f} | "
            f"{row['avg_took_ms']:.2f} | {row['num_queries']} |"
        )

    if by_category:
        lines.extend(["", "## Phân tách theo nhóm truy vấn (NDCG@10 / MRR)", ""])
        categories = sorted({cat for cats in by_category.values() for cat in cats})
        header = "| Cấu hình | " + " | ".join(categories) + " |"
        sep = "| --- | " + " | ".join("---:" for _ in categories) + " |"
        lines.extend([header, sep])
        for row in summary_rows:
            cfg = str(row["config"])
            cells = []
            for cat in categories:
                metrics = by_category.get(cfg, {}).get(cat)
                if metrics:
                    cells.append(f"{metrics['ndcg_at_10']:.4f} / {metrics['mrr']:.4f}")
                else:
                    cells.append("-")
            lines.append(f"| `{cfg}` | " + " | ".join(cells) + " |")

    return "\n".join(lines) + "\n"


def write_csv_report(summary_rows: Sequence[Mapping[str, Any]], output_csv: Path) -> None:
    """Write summary metrics to CSV."""
    output_csv.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = [
        "config",
        "p_at_5",
        "p_at_10",
        "recall_at_10",
        "mrr",
        "ndcg_at_10",
        "avg_took_ms",
        "num_queries",
    ]
    with output_csv.open("w", encoding="utf-8", newline="") as fp:
        writer = csv.DictWriter(fp, fieldnames=fieldnames)
        writer.writeheader()
        for row in summary_rows:
            writer.writerow(
                {
                    "config": row["config"],
                    "p_at_5": f"{row['p_at_5']:.6f}",
                    "p_at_10": f"{row['p_at_10']:.6f}",
                    "recall_at_10": f"{row['recall_at_10']:.6f}",
                    "mrr": f"{row['mrr']:.6f}",
                    "ndcg_at_10": f"{row['ndcg_at_10']:.6f}",
                    "avg_took_ms": f"{row['avg_took_ms']:.2f}",
                    "num_queries": row["num_queries"],
                }
            )


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run HUST Search Engine IR evaluation across 4 configurations."
    )
    parser.add_argument(
        "--base-url",
        type=str,
        default="http://localhost:8080",
        help="Base URL of search-service (default: http://localhost:8080).",
    )
    parser.add_argument(
        "--queries",
        type=Path,
        default=_THIS_DIR / "queries.json",
        help="Path to queries.json.",
    )
    parser.add_argument(
        "--qrels",
        type=Path,
        default=_THIS_DIR / "qrels.json",
        help="Path to qrels.json.",
    )
    parser.add_argument(
        "--output-md",
        type=Path,
        default=_THIS_DIR / "report.md",
        help="Path to output Markdown report.",
    )
    parser.add_argument(
        "--output-csv",
        type=Path,
        default=_THIS_DIR / "report.csv",
        help="Path to output CSV report.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    queries = json.loads(args.queries.read_text(encoding="utf-8"))
    qrels = json.loads(args.qrels.read_text(encoding="utf-8"))

    summary_rows, by_category = run_benchmark(queries, qrels, base_url=args.base_url)

    md_report = format_markdown_report(summary_rows, by_category)
    args.output_md.parent.mkdir(parents=True, exist_ok=True)
    args.output_md.write_text(md_report, encoding="utf-8")
    write_csv_report(summary_rows, args.output_csv)

    print(md_report)
    print(f"Saved Markdown report to {args.output_md}")
    print(f"Saved CSV report to {args.output_csv}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
