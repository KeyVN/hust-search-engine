from __future__ import annotations

import math
from typing import Mapping, Sequence


def _dedupe_ranked(urls: Sequence[str]) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    for url in urls:
        if url not in seen:
            seen.add(url)
            ordered.append(url)
    return ordered


def precision_at_k(
    retrieved_urls: Sequence[str],
    qrel: Mapping[str, int],
    k: int,
) -> float:
    """Compute Precision@K using binary relevance (grade > 0)."""
    if k <= 0:
        return 0.0
    top_k = _dedupe_ranked(retrieved_urls)[:k]
    relevant_hits = sum(1 for url in top_k if qrel.get(url, 0) > 0)
    return relevant_hits / k


def recall_at_k(
    retrieved_urls: Sequence[str],
    qrel: Mapping[str, int],
    k: int,
) -> float:
    """Compute Recall@K using binary relevance (grade > 0)."""
    if k <= 0:
        return 0.0
    total_relevant = sum(1 for grade in qrel.values() if grade > 0)
    if total_relevant == 0:
        return 0.0
    top_k = _dedupe_ranked(retrieved_urls)[:k]
    relevant_hits = sum(1 for url in top_k if qrel.get(url, 0) > 0)
    return relevant_hits / total_relevant


def reciprocal_rank(
    retrieved_urls: Sequence[str],
    qrel: Mapping[str, int],
) -> float:
    """Compute Reciprocal Rank (RR) for a single query (grade > 0)."""
    for rank, url in enumerate(_dedupe_ranked(retrieved_urls), start=1):
        if qrel.get(url, 0) > 0:
            return 1.0 / rank
    return 0.0


def dcg_at_k(gains: Sequence[int], k: int) -> float:
    """Compute exponential-gain Discounted Cumulative Gain at K."""
    if k <= 0:
        return 0.0
    total = 0.0
    for rank, rel in enumerate(gains[:k], start=1):
        if rel > 0:
            total += (2**rel - 1) / math.log2(rank + 1)
    return total


def ndcg_at_k(
    retrieved_urls: Sequence[str],
    qrel: Mapping[str, int],
    k: int,
) -> float:
    """Compute graded NDCG@K with exponential gain (2^rel - 1) / log2(rank + 1)."""
    if k <= 0:
        return 0.0
    ideal_gains = sorted((grade for grade in qrel.values() if grade > 0), reverse=True)
    idcg = dcg_at_k(ideal_gains, k)
    if idcg == 0.0:
        return 0.0
    actual_gains = [qrel.get(url, 0) for url in _dedupe_ranked(retrieved_urls)[:k]]
    return dcg_at_k(actual_gains, k) / idcg


def evaluate_query(
    retrieved_urls: Sequence[str],
    qrel: Mapping[str, int],
) -> dict[str, float]:
    """Compute P@5, P@10, Recall@10, MRR (RR), and NDCG@10 for one query."""
    return {
        "p_at_5": precision_at_k(retrieved_urls, qrel, 5),
        "p_at_10": precision_at_k(retrieved_urls, qrel, 10),
        "recall_at_10": recall_at_k(retrieved_urls, qrel, 10),
        "mrr": reciprocal_rank(retrieved_urls, qrel),
        "ndcg_at_10": ndcg_at_k(retrieved_urls, qrel, 10),
    }


def aggregate_metrics(per_query_scores: Sequence[Mapping[str, float]]) -> dict[str, float]:
    """Macro-average IR metrics across queries."""
    keys = ("p_at_5", "p_at_10", "recall_at_10", "mrr", "ndcg_at_10")
    if not per_query_scores:
        return {k: 0.0 for k in keys}
    n = len(per_query_scores)
    return {k: sum(row[k] for row in per_query_scores) / n for k in keys}
