from __future__ import annotations

import argparse
import json
import sys
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from crawler_nlp.link_processing import (
    DEFAULT_BOILERPLATE_MAX_DOC_FREQ_RATIO,
    DEFAULT_BOILERPLATE_MIN_SOURCE_DOCS,
    _contains_phrase,
    _normalize_dedup_key,
    extract_local_extended_context,
    is_junk_link_text,
    normalize_inline_text,
    safe_canonicalize_hust_url,
)
from crawler_nlp.url_utils import canonicalize_url, detect_doc_type

_REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_INPUT_PATH = _REPO_ROOT / "all_extracted_results.json"
DEFAULT_OUTPUT_PATH = _REPO_ROOT / "all_extracted_results_enriched.json"


@dataclass(frozen=True, slots=True)
class LinkGraphStats:
    """Summary statistics for link-graph enrichment."""

    original_count: int
    added_count: int
    total_blinks: int
    doc_type_distribution: dict[str, int]


def _extract_olink_fields(raw_link: Mapping[str, Any]) -> tuple[str | None, str, str]:
    raw_dest = raw_link.get("dest") or raw_link.get("target_url") or raw_link.get("url")
    raw_atext = raw_link.get("atext") if raw_link.get("atext") is not None else raw_link.get("anchor_text")
    raw_etext = raw_link.get("etext") if raw_link.get("etext") is not None else raw_link.get("extended_text")
    return (
        str(raw_dest) if isinstance(raw_dest, str) else None,
        normalize_inline_text(raw_atext),
        normalize_inline_text(raw_etext),
    )


def _merge_clean_descriptions(segments: Sequence[str]) -> str:
    """Join clean, non-duplicate text segments without length truncation."""
    chosen: list[str] = []
    chosen_keys: list[str] = []

    for seg in segments:
        norm_seg = normalize_inline_text(seg)
        key = _normalize_dedup_key(norm_seg)
        if not key:
            continue
        if any(_contains_phrase(existing, key) for existing in chosen_keys):
            continue

        super_idx = next(
            (i for i, existing in enumerate(chosen_keys) if _contains_phrase(key, existing)),
            None,
        )
        if super_idx is not None:
            chosen[super_idx] = norm_seg
            chosen_keys[super_idx] = key
            continue

        chosen.append(norm_seg)
        chosen_keys.append(key)

    return "; ".join(chosen)


def _clean_edge_texts(atext: str, etext: str) -> tuple[str, str]:
    clean_atext = "" if is_junk_link_text(atext) else atext
    clean_etext = extract_local_extended_context(clean_atext, etext)
    return clean_atext, clean_etext


def _clear_boilerplate_texts(
    edges: list[tuple[str, str, str, str]],
    *,
    total_source_docs: int,
    max_doc_freq_ratio: float,
    min_source_docs: int,
) -> list[tuple[str, str, str, str]]:
    if total_source_docs < min_source_docs or not (0.0 < max_doc_freq_ratio < 1.0):
        return edges

    pair_sources: dict[tuple[str, str], set[str]] = defaultdict(set)
    anchor_sources: dict[str, set[str]] = defaultdict(set)
    ext_sources: dict[str, set[str]] = defaultdict(set)

    for src_url, dst_url, atext, etext in edges:
        if atext:
            a_key = atext.lower()
            pair_sources[(dst_url, a_key)].add(src_url)
            anchor_sources[a_key].add(src_url)
        if etext:
            ext_sources[etext.lower()].add(src_url)

    max_allowed = total_source_docs * max_doc_freq_ratio
    cleaned: list[tuple[str, str, str, str]] = []
    for src_url, dst_url, atext, etext in edges:
        new_a = atext
        new_e = etext
        if new_a:
            a_key = new_a.lower()
            if (
                len(pair_sources[(dst_url, a_key)]) > max_allowed
                or len(anchor_sources[a_key]) > max_allowed
            ):
                new_a = ""
        if new_e and len(ext_sources[new_e.lower()]) > max_allowed:
            new_e = ""
        cleaned.append((src_url, dst_url, new_a, new_e))
    return cleaned


def enrich_link_graph(
    records: Sequence[Mapping[str, Any]],
    *,
    boilerplate_max_doc_freq_ratio: float = DEFAULT_BOILERPLATE_MAX_DOC_FREQ_RATIO,
    boilerplate_min_source_docs: int = DEFAULT_BOILERPLATE_MIN_SOURCE_DOCS,
) -> tuple[list[dict[str, Any]], LinkGraphStats]:
    """Build a -> b link graph, enrich existing records, and create missing target records."""
    existing_by_url: dict[str, dict[str, Any]] = {}
    ordered_urls: list[str] = []

    for raw_item in records:
        raw_url = str(raw_item.get("url") or "").strip()
        if not raw_url:
            continue
        try:
            canon_url = canonicalize_url(raw_url)
        except ValueError:
            continue
        if canon_url not in existing_by_url:
            record_copy = dict(raw_item)
            record_copy["url"] = canon_url
            existing_by_url[canon_url] = record_copy
            ordered_urls.append(canon_url)

    raw_edges: list[tuple[str, str, str, str]] = []
    for src_url in ordered_urls:
        olinks = existing_by_url[src_url].get("olinks")
        if not isinstance(olinks, Sequence) or isinstance(olinks, (str, bytes)):
            continue
        for raw_link in olinks:
            if not isinstance(raw_link, Mapping):
                continue
            raw_dest, atext, etext = _extract_olink_fields(raw_link)
            if not raw_dest:
                continue
            target_url = safe_canonicalize_hust_url(raw_dest)
            if target_url is None or target_url == src_url:
                continue
            clean_a, clean_e = _clean_edge_texts(atext, etext)
            raw_edges.append((src_url, target_url, clean_a, clean_e))

    cleaned_edges = _clear_boilerplate_texts(
        raw_edges,
        total_source_docs=len(ordered_urls),
        max_doc_freq_ratio=boilerplate_max_doc_freq_ratio,
        min_source_docs=boilerplate_min_source_docs,
    )

    blinks_by_target: dict[str, list[dict[str, str]]] = defaultdict(list)
    seen_blinks: dict[str, set[tuple[str, str, str]]] = defaultdict(set)
    text_segments_by_target: dict[str, list[str]] = defaultdict(list)
    new_target_order: list[str] = []
    seen_new_targets: set[str] = set()

    for src_url, dst_url, clean_a, clean_e in cleaned_edges:
        if dst_url not in existing_by_url and dst_url not in seen_new_targets:
            seen_new_targets.add(dst_url)
            new_target_order.append(dst_url)

        sig = (src_url, clean_a, clean_e)
        if sig not in seen_blinks[dst_url]:
            seen_blinks[dst_url].add(sig)
            blinks_by_target[dst_url].append(
                {"src": src_url, "atext": clean_a, "etext": clean_e}
            )

        if clean_a and clean_e:
            if clean_a.lower() in clean_e.lower():
                text_segments_by_target[dst_url].append(clean_e)
            else:
                text_segments_by_target[dst_url].extend((clean_a, clean_e))
        elif clean_a:
            text_segments_by_target[dst_url].append(clean_a)
        elif clean_e:
            text_segments_by_target[dst_url].append(clean_e)

    enriched_records: list[dict[str, Any]] = []
    total_blinks = 0

    for src_url in ordered_urls:
        rec = dict(existing_by_url[src_url])
        target_blinks = blinks_by_target.get(src_url, [])
        total_blinks += len(target_blinks)
        rec["blinks"] = target_blinks

        segments: list[str] = []
        existing_desc = normalize_inline_text(rec.get("description") or "")
        if existing_desc:
            segments.append(existing_desc)
        segments.extend(text_segments_by_target.get(src_url, []))
        rec["description"] = _merge_clean_descriptions(segments)
        enriched_records.append(rec)

    doc_type_counter: Counter[str] = Counter()
    for dst_url in new_target_order:
        target_blinks = blinks_by_target[dst_url]
        total_blinks += len(target_blinks)
        inferred_doc_type = detect_doc_type(dst_url) or "html"
        doc_type_counter[inferred_doc_type] += 1
        enriched_records.append(
            {
                "url": dst_url,
                "title": "",
                "content": "",
                "olinks": [],
                "blinks": target_blinks,
                "description": _merge_clean_descriptions(text_segments_by_target.get(dst_url, [])),
                "doc_type": inferred_doc_type,
            }
        )

    stats = LinkGraphStats(
        original_count=len(ordered_urls),
        added_count=len(new_target_order),
        total_blinks=total_blinks,
        doc_type_distribution=dict(sorted(doc_type_counter.items())),
    )
    return enriched_records, stats


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Build a -> b link graph and enrich HUST extracted JSON records.",
    )
    parser.add_argument(
        "--input",
        type=Path,
        default=DEFAULT_INPUT_PATH,
        help=f"Path to input JSON file (default: {DEFAULT_INPUT_PATH})",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_OUTPUT_PATH,
        help=f"Path to output enriched JSON file (default: {DEFAULT_OUTPUT_PATH})",
    )
    parser.add_argument(
        "--boilerplate-ratio",
        type=float,
        default=DEFAULT_BOILERPLATE_MAX_DOC_FREQ_RATIO,
        help="Max fraction of source pages an anchor/etext may appear on before being treated as boilerplate.",
    )
    parser.add_argument(
        "--boilerplate-min-docs",
        type=int,
        default=DEFAULT_BOILERPLATE_MIN_SOURCE_DOCS,
        help="Minimum source document count before cross-page boilerplate filtering triggers.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    input_path: Path = args.input.resolve()
    output_path: Path = args.output.resolve()
    if input_path == output_path:
        print("Error: --output must not overwrite --input.", file=sys.stderr)
        return 2

    if not input_path.is_file():
        print(f"Error: Input file not found: {input_path}", file=sys.stderr)
        return 1

    raw_records = json.loads(input_path.read_text(encoding="utf-8"))
    if not isinstance(raw_records, list):
        print("Error: Input JSON must be a list of document objects.", file=sys.stderr)
        return 1

    enriched, stats = enrich_link_graph(
        raw_records,
        boilerplate_max_doc_freq_ratio=args.boilerplate_ratio,
        boilerplate_min_source_docs=args.boilerplate_min_docs,
    )

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(enriched, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    print(f"Original records: {stats.original_count}")
    print(f"Added target records (b): {stats.added_count}")
    print(f"Total enriched records: {stats.original_count + stats.added_count}")
    print(f"Total blinks: {stats.total_blinks}")
    print(f"Added doc_type distribution: {json.dumps(stats.doc_type_distribution, ensure_ascii=False)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
