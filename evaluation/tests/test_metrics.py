from __future__ import annotations

import json
import math
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from evaluation.metrics import (
    aggregate_metrics,
    evaluate_query,
    ndcg_at_k,
    precision_at_k,
    recall_at_k,
    reciprocal_rank,
)
from evaluation.run_eval import (
    EVAL_CONFIGS,
    format_markdown_report,
    run_benchmark,
    write_csv_report,
)

EVAL_DIR = Path(__file__).resolve().parent.parent


def test_precision_recall_mrr_and_ndcg_exact_values() -> None:
    qrel = {
        "https://hust.edu.vn/a": 2,
        "https://hust.edu.vn/b": 1,
        "https://hust.edu.vn/c": 2,
        "https://hust.edu.vn/d": 0,
    }
    retrieved = [
        "https://hust.edu.vn/d",  # rank 1: rel=0
        "https://hust.edu.vn/a",  # rank 2: rel=2
        "https://hust.edu.vn/x",  # rank 3: rel=0
        "https://hust.edu.vn/b",  # rank 4: rel=1
        "https://hust.edu.vn/c",  # rank 5: rel=2
    ]

    assert precision_at_k(retrieved, qrel, 5) == pytest.approx(3 / 5)
    assert precision_at_k(retrieved, qrel, 10) == pytest.approx(3 / 10)
    assert recall_at_k(retrieved, qrel, 5) == pytest.approx(3 / 3)
    assert recall_at_k(retrieved, qrel, 2) == pytest.approx(1 / 3)
    assert reciprocal_rank(retrieved, qrel) == pytest.approx(1 / 2)

    expected_dcg = (
        (2**2 - 1) / math.log2(2 + 1)
        + (2**1 - 1) / math.log2(4 + 1)
        + (2**2 - 1) / math.log2(5 + 1)
    )
    expected_idcg = (
        (2**2 - 1) / math.log2(1 + 1)
        + (2**2 - 1) / math.log2(2 + 1)
        + (2**1 - 1) / math.log2(3 + 1)
    )
    assert ndcg_at_k(retrieved, qrel, 5) == pytest.approx(expected_dcg / expected_idcg)


def test_metrics_handle_perfect_empty_and_duplicate_rankings() -> None:
    qrel = {"https://hust.edu.vn/a": 2, "https://hust.edu.vn/b": 1}
    assert ndcg_at_k(["https://hust.edu.vn/a", "https://hust.edu.vn/b"], qrel, 10) == pytest.approx(
        1.0
    )
    assert reciprocal_rank(["https://hust.edu.vn/a"], qrel) == pytest.approx(1.0)
    assert evaluate_query([], qrel) == {
        "p_at_5": 0.0,
        "p_at_10": 0.0,
        "recall_at_10": 0.0,
        "mrr": 0.0,
        "ndcg_at_10": 0.0,
    }
    # Duplicates in retrieved list must not inflate precision/recall.
    duped = ["https://hust.edu.vn/a", "https://hust.edu.vn/a", "https://hust.edu.vn/a"]
    assert precision_at_k(duped, qrel, 5) == pytest.approx(1 / 5)
    assert recall_at_k(duped, qrel, 10) == pytest.approx(1 / 2)


def test_aggregate_metrics_macro_average() -> None:
    rows = [
        {"p_at_5": 0.4, "p_at_10": 0.2, "recall_at_10": 0.5, "mrr": 1.0, "ndcg_at_10": 0.8},
        {"p_at_5": 0.6, "p_at_10": 0.4, "recall_at_10": 1.0, "mrr": 0.5, "ndcg_at_10": 0.6},
    ]
    agg = aggregate_metrics(rows)
    assert agg["p_at_5"] == pytest.approx(0.5)
    assert agg["p_at_10"] == pytest.approx(0.3)
    assert agg["recall_at_10"] == pytest.approx(0.75)
    assert agg["mrr"] == pytest.approx(0.75)
    assert agg["ndcg_at_10"] == pytest.approx(0.7)


def test_queries_and_qrels_files_are_valid_and_aligned() -> None:
    queries = json.loads((EVAL_DIR / "queries.json").read_text(encoding="utf-8"))
    qrels = json.loads((EVAL_DIR / "qrels.json").read_text(encoding="utf-8"))

    assert 20 <= len(queries) <= 50
    categories = {q["category"] for q in queries}
    assert {"accented", "unaccented", "abbreviation", "specialized"}.issubset(categories)

    for q in queries:
        qid = q["query_id"]
        assert q["query"].strip()
        assert qid in qrels
        grades = qrels[qid]
        assert any(g == 2 for g in grades.values()), f"{qid} should have grade-2 docs"
        assert all(g in (0, 1, 2) for g in grades.values())
        assert all(url.startswith("http") for url in grades.keys())


def test_run_benchmark_and_report_outputs_all_four_configs(tmp_path: Path) -> None:
    queries = [
        {"query_id": "Q1", "query": "tsa bkhn", "category": "abbreviation"},
        {"query_id": "Q2", "query": "học bổng", "category": "accented"},
    ]
    qrels = {
        "Q1": {"https://hust.edu.vn/tsa": 2},
        "Q2": {"https://hust.edu.vn/hb": 2},
    }

    def fake_fetcher(base_url: str, query: str, *, use_synonyms: bool, use_prf: bool):
        if query == "tsa bkhn" and use_synonyms:
            return ["https://hust.edu.vn/tsa"], 12.5
        if query == "học bổng":
            return ["https://hust.edu.vn/hb"], 8.0
        return [], 5.0

    summary, by_cat = run_benchmark(
        queries,
        qrels,
        base_url="http://localhost:8080",
        configs=EVAL_CONFIGS,
        fetcher=fake_fetcher,
    )
    assert [row["config"] for row in summary] == [
        "baseline",
        "+synonym",
        "+prf",
        "+synonym+prf",
    ]
    by_name = {row["config"]: row for row in summary}
    assert by_name["+synonym"]["mrr"] > by_name["baseline"]["mrr"]

    md = format_markdown_report(summary, by_cat)
    assert "`baseline`" in md
    assert "`+synonym+prf`" in md

    csv_path = tmp_path / "report.csv"
    write_csv_report(summary, csv_path)
    lines = csv_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 5
    assert lines[0].startswith("config,p_at_5,p_at_10,recall_at_10,mrr,ndcg_at_10")
