from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import httpx

import crawler_nlp.db as _db_module
from crawler_nlp.content_moderator import (
    ContentModerator,
    ModerationResult,
    get_default_moderator,
)
from crawler_nlp.crawl_sync import (
    DEFAULT_INTERNAL_API_KEY,
    DEFAULT_SEARCH_SERVICE_URL,
    refresh_inlinks_for_documents,
    sync_pending_deletes_to_search_service,
)
from crawler_nlp.frontier import mark_frontier_skipped
from crawler_nlp.ingest_json import MAX_BATCH_SIZE

_CHUNK_SIZE = 200


@dataclass(frozen=True, slots=True)
class FlaggedDocument:
    """Single crawled_documents row flagged as REJECTED or QUARANTINED."""

    doc_id: str
    canonical_url: str
    subdomain: str
    title_raw: str
    old_sync_status: str
    old_moderation_status: str
    new_status: str
    score: float
    reasons: tuple[str, ...]

    @property
    def reason_text(self) -> str:
        return "; ".join(self.reasons)


@dataclass(frozen=True, slots=True)
class FlaggedFrontierUrl:
    """Single queued crawl_frontier row blocked by Tier-1 URL moderation."""

    doc_id: str
    canonical_url: str
    subdomain: str
    old_status: str
    score: float
    reasons: tuple[str, ...]


@dataclass(slots=True)
class ModerationAuditReport:
    """Aggregated summary of a dry-run or applied moderation audit."""

    mode: str
    total_docs_scanned: int = 0
    approved_count: int = 0
    quarantined_count: int = 0
    rejected_count: int = 0
    frontier_scanned: int = 0
    frontier_flagged_count: int = 0
    docs_updated: int = 0
    links_deleted: int = 0
    targets_refreshed: int = 0
    frontier_skipped: int = 0
    lucene_deleted: int = 0
    lucene_failed: int = 0
    flagged_docs: list[FlaggedDocument] = field(default_factory=list)
    flagged_frontier: list[FlaggedFrontierUrl] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "total_docs_scanned": self.total_docs_scanned,
            "approved_count": self.approved_count,
            "quarantined_count": self.quarantined_count,
            "rejected_count": self.rejected_count,
            "frontier_scanned": self.frontier_scanned,
            "frontier_flagged_count": self.frontier_flagged_count,
            "docs_updated": self.docs_updated,
            "links_deleted": self.links_deleted,
            "targets_refreshed": self.targets_refreshed,
            "frontier_skipped": self.frontier_skipped,
            "lucene_deleted": self.lucene_deleted,
            "lucene_failed": self.lucene_failed,
            "flagged_docs": [
                {**asdict(d), "reasons": list(d.reasons)} for d in self.flagged_docs
            ],
            "flagged_frontier": [
                {**asdict(f), "reasons": list(f.reasons)} for f in self.flagged_frontier
            ],
        }


def _chunked(items: Sequence[str], size: int = _CHUNK_SIZE) -> list[list[str]]:
    return [list(items[i : i + size]) for i in range(0, len(items), size)]


def _evaluate_doc_with_both_tiers(
    moderator: ContentModerator,
    *,
    url: str,
    title: str,
    intro: str,
    content: str,
) -> ModerationResult:
    url_res = moderator.check_url_moderation(url)
    doc_res = moderator.moderate_document(
        url=url,
        title=title,
        intro=intro,
        content=content,
    )
    rank = {"APPROVED": 0, "QUARANTINED": 1, "REJECTED": 2}
    final_status = doc_res.status if rank[doc_res.status] >= rank[url_res.status] else url_res.status
    final_score = max(doc_res.score, url_res.score)
    merged_reasons = tuple(dict.fromkeys((*url_res.reasons, *doc_res.reasons)))
    return ModerationResult(status=final_status, score=final_score, reasons=merged_reasons)


def _load_documents_for_audit(
    cur: Any,
    *,
    subdomain: str | None = None,
    limit: int | None = None,
) -> list[tuple[Any, ...]]:
    conditions: list[str] = []
    params: list[Any] = []
    if subdomain:
        conditions.append("subdomain = %s")
        params.append(subdomain.strip().lower())
    where_sql = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    limit_sql = f"LIMIT {int(limit)}" if limit is not None and limit >= 0 else ""
    sql = f"""
        SELECT doc_id,
               canonical_url,
               subdomain,
               title_raw,
               intro_raw,
               content_raw,
               sync_status,
               COALESCE(moderation_status, 'APPROVED') AS moderation_status
        FROM crawled_documents
        {where_sql}
        ORDER BY subdomain ASC, canonical_url ASC
        {limit_sql}
    """
    if params:
        cur.execute(sql, tuple(params))
    else:
        cur.execute(sql)
    return cur.fetchall()


def _load_frontier_for_audit(
    cur: Any,
    *,
    subdomain: str | None = None,
) -> list[tuple[Any, ...]]:
    conditions = ["status IN ('PENDING', 'LEASED', 'FAILED')"]
    params: list[Any] = []
    if subdomain:
        conditions.append("subdomain = %s")
        params.append(subdomain.strip().lower())
    where_sql = f"WHERE {' AND '.join(conditions)}"
    sql = f"""
        SELECT doc_id, canonical_url, subdomain, status
        FROM crawl_frontier
        {where_sql}
        ORDER BY subdomain ASC, canonical_url ASC
    """
    try:
        if params:
            cur.execute(sql, tuple(params))
        else:
            cur.execute(sql)
        return cur.fetchall()
    except Exception:
        return []


def run_moderation_audit(
    *,
    apply: bool = False,
    moderator: ContentModerator | None = None,
    subdomain: str | None = None,
    limit: int | None = None,
    search_service_base_url: str | None = None,
    internal_api_key: str | None = None,
    skip_lucene: bool = False,
    batch_size: int = MAX_BATCH_SIZE,
    dsn: str | None = None,
    conn: Any | None = None,
    conn_factory: Callable[[], Any] | None = None,
    client: httpx.Client | None = None,
) -> ModerationAuditReport:
    """Scan crawled_documents and crawl_frontier; optionally apply DB, link, frontier, and Lucene cleanup."""
    active_mod = moderator or get_default_moderator()
    report = ModerationAuditReport(mode="apply" if apply else "dry-run")

    base_url = (
        search_service_base_url
        if search_service_base_url is not None
        else os.getenv("SEARCH_SERVICE_BASE_URL", DEFAULT_SEARCH_SERVICE_URL)
    )
    api_key = (
        internal_api_key
        if internal_api_key is not None
        else os.getenv("INTERNAL_API_KEY", DEFAULT_INTERNAL_API_KEY)
    )

    with _db_module.use_db(
        dsn=dsn,
        conn=conn,
        conn_factory=conn_factory,
        ensure_schema=True,
        commit=apply,
    ) as db_conn:
        with db_conn.cursor() as cur:
            doc_rows = _load_documents_for_audit(cur, subdomain=subdomain, limit=limit)
            frontier_rows = _load_frontier_for_audit(cur, subdomain=subdomain)

        report.total_docs_scanned = len(doc_rows)
        for row in doc_rows:
            doc_id = str(row[0]).strip()
            canonical_url = str(row[1] or "").strip()
            sub = str(row[2] or "").strip().lower()
            title_raw = str(row[3] or "")
            intro_raw = str(row[4] or "")
            content_raw = str(row[5] or "")
            old_sync_status = str(row[6] or "")
            old_mod_status = str(row[7] or "APPROVED")

            res = _evaluate_doc_with_both_tiers(
                active_mod,
                url=canonical_url,
                title=title_raw,
                intro=intro_raw,
                content=content_raw,
            )
            if res.status == "REJECTED":
                report.rejected_count += 1
                report.flagged_docs.append(
                    FlaggedDocument(
                        doc_id=doc_id,
                        canonical_url=canonical_url,
                        subdomain=sub,
                        title_raw=title_raw,
                        old_sync_status=old_sync_status,
                        old_moderation_status=old_mod_status,
                        new_status=res.status,
                        score=res.score,
                        reasons=res.reasons,
                    )
                )
            elif res.status == "QUARANTINED":
                report.quarantined_count += 1
                report.flagged_docs.append(
                    FlaggedDocument(
                        doc_id=doc_id,
                        canonical_url=canonical_url,
                        subdomain=sub,
                        title_raw=title_raw,
                        old_sync_status=old_sync_status,
                        old_moderation_status=old_mod_status,
                        new_status=res.status,
                        score=res.score,
                        reasons=res.reasons,
                    )
                )
            else:
                report.approved_count += 1

        report.frontier_scanned = len(frontier_rows)
        for row in frontier_rows:
            f_doc_id = str(row[0]).strip()
            f_url = str(row[1] or "").strip()
            f_sub = str(row[2] or "").strip().lower()
            f_status = str(row[3] or "")
            f_res = active_mod.check_url_moderation(f_url)
            if f_res.is_blocked:
                report.frontier_flagged_count += 1
                report.flagged_frontier.append(
                    FlaggedFrontierUrl(
                        doc_id=f_doc_id,
                        canonical_url=f_url,
                        subdomain=f_sub,
                        old_status=f_status,
                        score=f_res.score,
                        reasons=f_res.reasons,
                    )
                )

        if not apply:
            return report

        # 1. Update crawled_documents (leave sync_status as PENDING_DELETE until Lucene confirms delete)
        pending_delete_ids: list[str] = []
        blocked_doc_ids: list[str] = []
        with db_conn.cursor() as cur:
            for item in report.flagged_docs:
                reason_str = item.reason_text[:1000] if item.reason_text else None
                cur.execute(
                    """
                    UPDATE crawled_documents
                    SET moderation_status = %s,
                        moderation_score = %s,
                        moderation_reason = %s,
                        sync_status = CASE
                            WHEN sync_status = 'DELETED' THEN 'DELETED'
                            ELSE 'PENDING_DELETE'
                        END,
                        updated_at = NOW()
                    WHERE doc_id = %s
                    """,
                    (item.new_status, item.score, reason_str, item.doc_id),
                )
                report.docs_updated += 1
                blocked_doc_ids.append(item.doc_id)
                if item.old_sync_status != "DELETED":
                    pending_delete_ids.append(item.doc_id)

        # 2. Delete document_links in BOTH directions (source_doc_id OR target_doc_id)
        affected_targets: set[str] = set()
        blocked_set = set(blocked_doc_ids)
        if blocked_doc_ids:
            with db_conn.cursor() as cur:
                for chunk in _chunked(blocked_doc_ids, _CHUNK_SIZE):
                    cur.execute(
                        """
                        SELECT DISTINCT target_doc_id
                        FROM document_links
                        WHERE source_doc_id = ANY(%s)
                          AND target_doc_id IS NOT NULL
                        """,
                        (chunk,),
                    )
                    for r in cur.fetchall():
                        if r and r[0]:
                            tid = str(r[0]).strip()
                            if tid and tid not in blocked_set:
                                affected_targets.add(tid)

                    cur.execute(
                        """
                        SELECT COUNT(*)
                        FROM document_links
                        WHERE source_doc_id = ANY(%s) OR target_doc_id = ANY(%s)
                        """,
                        (chunk, chunk),
                    )
                    cnt_row = cur.fetchone()
                    report.links_deleted += int(cnt_row[0]) if cnt_row and cnt_row[0] else 0

                    cur.execute(
                        """
                        DELETE FROM document_links
                        WHERE source_doc_id = ANY(%s) OR target_doc_id = ANY(%s)
                        """,
                        (chunk, chunk),
                    )

            # 3. Refresh affected APPROVED targets' inlinks
            if affected_targets:
                report.targets_refreshed = refresh_inlinks_for_documents(
                    sorted(affected_targets),
                    conn=db_conn,
                )

        # 4. Mark crawl_frontier rows SKIPPED for both blocked docs and queued bad URLs
        skip_groups: dict[str, list[str]] = {}
        for item in report.flagged_docs:
            primary = item.reasons[0] if item.reasons else item.new_status.lower()
            skip_groups.setdefault(f"moderation_blocked:{primary}", []).append(item.doc_id)
        for f_item in report.flagged_frontier:
            primary = f_item.reasons[0] if f_item.reasons else "url_blocked"
            skip_groups.setdefault(f"moderation_blocked:{primary}", []).append(f_item.doc_id)

        for reason, ids in skip_groups.items():
            report.frontier_skipped += mark_frontier_skipped(ids, reason=reason, conn=db_conn)

        # 5. Send DELETE /internal/documents/batch to Lucene (leaving PENDING_DELETE on failure/skip)
        if pending_delete_ids and not skip_lucene:
            delete_stats = sync_pending_deletes_to_search_service(
                pending_delete_ids,
                search_service_base_url=base_url,
                internal_api_key=api_key,
                batch_size=batch_size,
                update_db=True,
                conn=db_conn,
                client=client,
            )
            report.lucene_deleted = int(delete_stats.get("deleted", 0))
            report.lucene_failed = int(delete_stats.get("failed", 0))
        elif pending_delete_ids and skip_lucene:
            report.lucene_failed = 0

    return report


def format_audit_report(report: ModerationAuditReport, *, max_list_items: int = 200) -> str:
    """Format a readable audit report for human review."""
    lines = [
        f"=== Content Moderation Audit ({report.mode.upper()}) ===",
        f"Documents scanned : {report.total_docs_scanned}",
        f"  APPROVED        : {report.approved_count}",
        f"  QUARANTINED     : {report.quarantined_count}",
        f"  REJECTED        : {report.rejected_count}",
        f"Frontier scanned  : {report.frontier_scanned}",
        f"  FLAGGED URLs    : {report.frontier_flagged_count}",
    ]

    if report.mode == "apply":
        lines.extend(
            [
                "Apply summary:",
                f"  docs_updated      : {report.docs_updated}",
                f"  links_deleted     : {report.links_deleted}",
                f"  targets_refreshed : {report.targets_refreshed}",
                f"  frontier_skipped  : {report.frontier_skipped}",
                f"  lucene_deleted    : {report.lucene_deleted}",
                f"  lucene_failed     : {report.lucene_failed}",
            ]
        )

    sub_counts = Counter(d.subdomain for d in report.flagged_docs)
    if sub_counts:
        lines.append("\nFlagged documents by subdomain:")
        for sub, cnt in sub_counts.most_common():
            lines.append(f"  {sub}: {cnt}")

    reason_counts = Counter(
        r.split(":", 1)[0] for d in report.flagged_docs for r in d.reasons
    )
    if reason_counts:
        lines.append("\nTop rule categories triggered:")
        for rname, cnt in reason_counts.most_common(15):
            lines.append(f"  {rname}: {cnt}")

    for status_label in ("QUARANTINED", "REJECTED"):
        bucket = sorted(
            (d for d in report.flagged_docs if d.new_status == status_label),
            key=lambda x: (-x.score, x.canonical_url),
        )
        if not bucket:
            continue
        lines.append(f"\n--- {status_label} ({len(bucket)}) ---")
        for item in bucket[:max_list_items]:
            title_preview = (item.title_raw or "").replace("\n", " ").strip()[:80]
            lines.append(
                f"  [{item.score:5.1f}] {item.canonical_url}\n"
                f"          title: {title_preview}\n"
                f"          reasons: {item.reason_text}"
            )
        if len(bucket) > max_list_items:
            lines.append(f"  ... ({len(bucket) - max_list_items} more {status_label} documents)")

    if report.flagged_frontier:
        f_sub_counts = Counter(f.subdomain for f in report.flagged_frontier)
        lines.append(f"\n--- FLAGGED FRONTIER URLs ({len(report.flagged_frontier)}) ---")
        for sub, cnt in f_sub_counts.most_common(15):
            lines.append(f"  {sub}: {cnt}")
        for f_item in report.flagged_frontier[:20]:
            lines.append(
                f"  [{f_item.score:5.1f}] ({f_item.old_status}) {f_item.canonical_url} -> {', '.join(f_item.reasons)}"
            )
        if len(report.flagged_frontier) > 20:
            lines.append(f"  ... ({len(report.flagged_frontier) - 20} more frontier URLs)")

    return "\n".join(lines)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Post-crawl Content Moderation Gate auditor and cleanup CLI."
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--dry-run",
        action="store_true",
        help="Scan and print report without modifying PostgreSQL or Lucene (default).",
    )
    mode_group.add_argument(
        "--apply",
        action="store_true",
        help="Persist moderation status, clean document_links (both ways), skip frontier, and delete from Lucene.",
    )
    parser.add_argument(
        "--rules",
        type=Path,
        default=None,
        help="Optional path to custom moderation_rules.json.",
    )
    parser.add_argument(
        "--subdomain",
        type=str,
        default=None,
        help="Optional subdomain filter (e.g. bme.hust.edu.vn).",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Optional limit on number of crawled_documents scanned.",
    )
    parser.add_argument(
        "--search-url",
        type=str,
        default=os.getenv("SEARCH_SERVICE_BASE_URL", DEFAULT_SEARCH_SERVICE_URL),
        help="Base URL of search-service for DELETE /internal/documents/batch.",
    )
    parser.add_argument(
        "--api-key",
        type=str,
        default=os.getenv("INTERNAL_API_KEY", DEFAULT_INTERNAL_API_KEY),
        help="Internal API key sent via X-Internal-Api-Key header.",
    )
    parser.add_argument(
        "--skip-lucene",
        action="store_true",
        help="In --apply mode, skip Lucene HTTP deletes (leaves sync_status='PENDING_DELETE' to avoid drift).",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=MAX_BATCH_SIZE,
        help=f"Lucene batch delete size (1..{MAX_BATCH_SIZE}).",
    )
    parser.add_argument(
        "--output-json",
        type=Path,
        default=None,
        help="Optional path to write full JSON audit report.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    moderator = ContentModerator.from_rules_file(args.rules) if args.rules else None
    report = run_moderation_audit(
        apply=bool(args.apply),
        moderator=moderator,
        subdomain=args.subdomain,
        limit=args.limit,
        search_service_base_url=args.search_url,
        internal_api_key=args.api_key,
        skip_lucene=bool(args.skip_lucene),
        batch_size=args.batch_size,
    )
    if args.output_json is not None:
        args.output_json.parent.mkdir(parents=True, exist_ok=True)
        args.output_json.write_text(
            json.dumps(report.to_dict(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    print(format_audit_report(report))
    if args.apply and report.lucene_failed > 0:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
