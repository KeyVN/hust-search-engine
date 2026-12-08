from __future__ import annotations

import re
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from crawler_nlp.nlp import normalize_and_tokenize
from crawler_nlp.url_utils import (
    canonicalize_url,
    compute_doc_id,
    detect_doc_type,
    is_allowed_hust_url,
)

DEFAULT_BOILERPLATE_MAX_DOC_FREQ_RATIO: float = 0.05
DEFAULT_BOILERPLATE_MIN_SOURCE_DOCS: int = 20
DEFAULT_MAX_EXTENDED_TEXT_CHARS: int = 240
DEFAULT_MAX_SAPO_CHARS: int = 400
DEFAULT_MAX_INLINK_TEXT_CHARS: int = 800
DEFAULT_MAX_INTRO_CHARS: int = 1200

_PUNCT_STRIP_CHARS = " .,:;!?-–—>•»«[]()|/\u00a0"
_NUKEVIET_HEADER_DATE_RE = re.compile(
    r"(?:Thứ\s+\S+|Chủ\s+nhật|Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday)"
    r"\s*-\s*\d{2}/\d{2}/\d{4}(?:\s+\d{2}:\d{2})?\s+",
    re.IGNORECASE,
)
_LEADING_URLS_RE = re.compile(r"^(?:https?://\S+\s+)+", re.IGNORECASE)
_CTA_STRIP_RE = re.compile(
    r"\b(?:vào đây|tại đây|bấm vào đây|nhấn vào đây|xem thêm|xem chi tiết|chi tiết|"
    r"đọc thêm|đọc tiếp|click here|read more|view more|learn more|see more)\b",
    re.IGNORECASE,
)
_TAG_CLOUD_PREFIX_RE = re.compile(r"^(?:tags|từ khóa)\s*:", re.IGNORECASE)

JUNK_EXACT_PHRASES: frozenset[str] = frozenset(
    {
        "vào đây",
        "tại đây",
        "bấm vào đây",
        "nhấn vào đây",
        "xem tại đây",
        "tải tại đây",
        "đọc tại đây",
        "xem thêm",
        "xem chi tiết",
        "chi tiết",
        "đọc thêm",
        "đọc tiếp",
        "tìm hiểu thêm",
        "xem tiếp",
        "more",
        "read more",
        "view more",
        "details",
        "see more",
        "learn more",
        "click here",
        "here",
        "click here to remain logged",
        "bấm vào đây để duy trì trạng thái đăng nhập",
        "xem sơ đồ website",
        "xem sơ đồ trang",
        "view sitemap",
        "sơ đồ website",
        "sơ đồ trang",
        "sitemap",
        "english",
        "tiếng việt",
        "vietnamese",
        "en",
        "vi",
        "email",
        "ehust",
        "e-hust",
        "trang chủ",
        "trang nhất",
        "home",
        "homepage",
        "liên hệ",
        "contact",
        "skip to content",
        "media",
    }
)

JUNK_SUBSTRINGS: tuple[str, ...] = (
    "trình duyệt của bạn đã tắt chức năng hỗ trợ javascript",
    "chức năng hỗ trợ javascript",
    "bật javascript",
    "enable javascript",
    "turn on javascript",
    "requires javascript",
    "click here to remain logged",
    "you did not use the site",
    "bấm vào đây để duy trì trạng thái đăng nhập",
    "duy trì trạng thái đăng nhập",
    "bạn đã không sử dụng site",
    "bạn cần đăng nhập với tư cách",
    "xem sơ đồ website",
    "xem sơ đồ trang",
    "view sitemap",
)


@dataclass(frozen=True, slots=True)
class DocumentLinkRecord:
    """Canonicalized, cleaned link edge ready for document_links persistence and aggregation."""

    source_doc_id: str
    target_doc_id: str
    target_url: str
    anchor_text: str = ""
    extended_text: str = ""


@dataclass(frozen=True, slots=True)
class ThreePartDocumentFields:
    """Normalized and PyVi-tokenized fields for the 3-part HUST search structure."""

    title_raw: str
    title_segmented: str
    title_ascii: str
    intro_raw: str
    intro_segmented: str
    intro_ascii: str
    content_raw: str
    content_segmented: str
    content_ascii: str
    inlink_text_raw: str
    structured_search_text: str


def normalize_inline_text(value: Any) -> str:
    """Normalize text to NFC and collapse internal whitespace runs."""
    if value is None:
        return ""
    text = unicodedata.normalize("NFC", str(value))
    return " ".join(text.split())


def _normalize_dedup_key(text: str) -> str:
    cleaned = normalize_inline_text(text).lower().strip(_PUNCT_STRIP_CHARS)
    return " ".join(cleaned.split())


def _contains_phrase(haystack_key: str, needle_key: str) -> bool:
    if not haystack_key or not needle_key:
        return False
    if needle_key == haystack_key:
        return True
    norm_haystack = re.sub(r"[^\w\s]", " ", haystack_key, flags=re.UNICODE)
    norm_needle = re.sub(r"[^\w\s]", " ", needle_key, flags=re.UNICODE)
    haystack_padded = f" {' '.join(norm_haystack.split())} "
    needle_padded = f" {' '.join(norm_needle.split())} "
    return len(needle_padded.strip()) > 0 and needle_padded in haystack_padded


def _truncate_at_word_boundary(text: str, max_chars: int) -> str:
    if max_chars <= 0 or not text:
        return ""
    if len(text) <= max_chars:
        return text
    cutoff = text.rfind(" ", 0, max_chars + 1)
    if cutoff >= max(1, max_chars // 2):
        return text[:cutoff].rstrip(_PUNCT_STRIP_CHARS + " ")
    return text[:max_chars].rstrip()


def safe_canonicalize_hust_url(raw_url: Any) -> str | None:
    """Safely validate and canonicalize a HUST http/https document/page URL."""
    if not isinstance(raw_url, str):
        return None
    cleaned = raw_url.strip()
    if not cleaned:
        return None
    lowered = cleaned.lower()
    if lowered.startswith(("javascript:", "mailto:", "tel:", "data:", "whatsapp:", "about:", "#")):
        return None
    if not is_allowed_hust_url(cleaned):
        return None
    try:
        canon = canonicalize_url(cleaned)
    except ValueError:
        return None
    if not is_allowed_hust_url(canon):
        return None
    if detect_doc_type(canon) is None:
        return None
    return canon


def is_junk_link_text(text: str, *, check_residual_after_cta: bool = False) -> bool:
    """Return True if link anchor/context text is generic CTA, UI boilerplate, or JS notice."""
    normalized = normalize_inline_text(text)
    if not normalized:
        return True
    if "▼" in normalized:
        return True

    key = _normalize_dedup_key(normalized)
    if len(key) < 2 or not any(ch.isalnum() for ch in key):
        return True
    if key in JUNK_EXACT_PHRASES:
        return True

    low = normalized.lower()
    if any(pattern in low for pattern in JUNK_SUBSTRINGS):
        return True

    if check_residual_after_cta:
        residual = _CTA_STRIP_RE.sub("", key)
        residual = " ".join(residual.strip(_PUNCT_STRIP_CHARS).split())
        if len(residual) < 4 or residual in JUNK_EXACT_PHRASES:
            return True
    return False


def bound_context_around_anchor(
    anchor_text: str,
    block_text: str,
    *,
    max_chars: int = DEFAULT_MAX_EXTENDED_TEXT_CHARS,
) -> str:
    """Slice a word-boundary-safe context window around anchor_text inside block_text."""
    clean_block = normalize_inline_text(block_text)
    if not clean_block:
        return ""
    if len(clean_block) <= max_chars:
        return clean_block

    clean_anchor = normalize_inline_text(anchor_text)
    if clean_anchor:
        idx = clean_block.lower().find(clean_anchor.lower())
        if idx != -1:
            half_pad = max(0, (max_chars - len(clean_anchor)) // 2)
            start = max(0, idx - half_pad)
            end = min(len(clean_block), start + max_chars)
            if end - start < max_chars:
                start = max(0, end - max_chars)
            if start > 0:
                next_space = clean_block.find(" ", start)
                if next_space != -1 and next_space < idx:
                    start = next_space + 1
            snippet = clean_block[start:end].strip()
            if end < len(clean_block):
                last_space = snippet.rfind(" ")
                if last_space >= max(1, len(snippet) // 2):
                    snippet = snippet[:last_space].strip()
            return snippet

    return _truncate_at_word_boundary(clean_block, max_chars)


def extract_local_extended_context(
    anchor_text: str,
    extended_text: str,
    *,
    max_chars: int = DEFAULT_MAX_EXTENDED_TEXT_CHARS,
) -> str:
    """Extract clean, bounded local context around an anchor from surrounding block text."""
    clean_ext = normalize_inline_text(extended_text)
    if not clean_ext or is_junk_link_text(clean_ext, check_residual_after_cta=True):
        return ""

    clean_anchor = normalize_inline_text(anchor_text)
    if len(clean_ext) <= max_chars:
        return clean_ext

    if _TAG_CLOUD_PREFIX_RE.match(clean_ext):
        return ""

    if clean_anchor and clean_anchor.lower() in clean_ext.lower():
        return bound_context_around_anchor(clean_anchor, clean_ext, max_chars=max_chars)

    if len(clean_ext) > 1200:
        return ""
    return _truncate_at_word_boundary(clean_ext, max_chars)


def _extract_raw_link_fields(raw_link: Any) -> tuple[str | None, str, str]:
    if isinstance(raw_link, Mapping):
        raw_dest = raw_link.get("dest") or raw_link.get("target_url") or raw_link.get("url")
        raw_anchor = raw_link.get("atext") if raw_link.get("atext") is not None else raw_link.get("anchor_text")
        raw_ext = raw_link.get("etext") if raw_link.get("etext") is not None else raw_link.get("extended_text")
        return (
            str(raw_dest) if isinstance(raw_dest, str) else None,
            normalize_inline_text(raw_anchor),
            normalize_inline_text(raw_ext),
        )

    target_url = getattr(raw_link, "target_url", None) or getattr(raw_link, "url", None)
    if not isinstance(target_url, str):
        return (None, "", "")
    return (
        target_url,
        normalize_inline_text(getattr(raw_link, "anchor_text", "")),
        normalize_inline_text(getattr(raw_link, "extended_text", "")),
    )


def extract_clean_links_from_source(
    source_doc_id: str,
    raw_links: Any,
    *,
    apply_junk_filter: bool = True,
) -> list[DocumentLinkRecord]:
    """Validate, canonicalize, noise-filter, and deduplicate outgoing links from one page."""
    clean_source_id = source_doc_id.strip()
    if not clean_source_id or not isinstance(raw_links, Sequence) or isinstance(raw_links, (str, bytes)):
        return []

    records: list[DocumentLinkRecord] = []
    seen_per_source: set[tuple[str, str, str]] = set()

    for raw_item in raw_links:
        if raw_item is None:
            continue
        raw_dest, anchor_text, extended_text = _extract_raw_link_fields(raw_item)
        target_url = safe_canonicalize_hust_url(raw_dest)
        if target_url is None:
            continue

        target_doc_id = compute_doc_id(target_url)
        if target_doc_id == clean_source_id:
            continue

        if apply_junk_filter:
            if is_junk_link_text(anchor_text):
                anchor_text = ""
            extended_text = extract_local_extended_context(anchor_text, extended_text)
            if not anchor_text and not extended_text:
                continue

        dedup_sig = (target_doc_id, anchor_text.lower(), extended_text.lower())
        if dedup_sig in seen_per_source:
            continue
        seen_per_source.add(dedup_sig)

        records.append(
            DocumentLinkRecord(
                source_doc_id=clean_source_id,
                target_doc_id=target_doc_id,
                target_url=target_url,
                anchor_text=anchor_text,
                extended_text=extended_text,
            )
        )

    return records


def filter_boilerplate_links(
    links: Sequence[DocumentLinkRecord],
    *,
    total_source_docs: int,
    max_doc_freq_ratio: float = DEFAULT_BOILERPLATE_MAX_DOC_FREQ_RATIO,
    min_source_docs: int = DEFAULT_BOILERPLATE_MIN_SOURCE_DOCS,
    apply_junk_filter: bool = True,
) -> list[DocumentLinkRecord]:
    """Filter junk phrases and >5% cross-page boilerplate menu links.

    Frequency filtering only triggers when ``total_source_docs >= min_source_docs``
    (default 20) so small 2-3 page unit-test sets are not over-pruned.
    """
    if not links:
        return []

    cleaned_stage: list[DocumentLinkRecord] = []
    for link in links:
        anchor = normalize_inline_text(link.anchor_text)
        ext = normalize_inline_text(link.extended_text)
        if apply_junk_filter:
            if is_junk_link_text(anchor):
                anchor = ""
            ext = extract_local_extended_context(anchor, ext)
            if not anchor and not ext:
                continue
        if anchor != link.anchor_text or ext != link.extended_text:
            cleaned_stage.append(
                DocumentLinkRecord(
                    source_doc_id=link.source_doc_id,
                    target_doc_id=link.target_doc_id,
                    target_url=link.target_url,
                    anchor_text=anchor,
                    extended_text=ext,
                )
            )
        else:
            cleaned_stage.append(link)

    if total_source_docs < min_source_docs or not (0.0 < max_doc_freq_ratio < 1.0):
        return cleaned_stage

    pair_sources: dict[tuple[str, str], set[str]] = defaultdict(set)
    anchor_sources: dict[str, set[str]] = defaultdict(set)
    ext_sources: dict[str, set[str]] = defaultdict(set)

    for link in cleaned_stage:
        anchor_key = link.anchor_text.lower()
        ext_key = link.extended_text.lower()
        pair_sources[(link.target_url, anchor_key)].add(link.source_doc_id)
        if anchor_key:
            anchor_sources[anchor_key].add(link.source_doc_id)
        if ext_key:
            ext_sources[ext_key].add(link.source_doc_id)

    max_allowed_docs = total_source_docs * max_doc_freq_ratio
    filtered: list[DocumentLinkRecord] = []
    for link in cleaned_stage:
        anchor_key = link.anchor_text.lower()
        ext_key = link.extended_text.lower()
        if len(pair_sources[(link.target_url, anchor_key)]) > max_allowed_docs:
            continue
        if anchor_key and len(anchor_sources[anchor_key]) > max_allowed_docs:
            continue
        if ext_key and len(ext_sources[ext_key]) > max_allowed_docs:
            continue
        filtered.append(link)

    return filtered


def _join_dedup_segments(segments: Sequence[str], *, max_chars: int) -> str:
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
            candidate_chosen = list(chosen)
            candidate_chosen[super_idx] = norm_seg
            if len("; ".join(candidate_chosen)) <= max_chars:
                chosen[super_idx] = norm_seg
                chosen_keys[super_idx] = key
            continue

        if chosen:
            candidate_len = len("; ".join(chosen)) + 2 + len(norm_seg)
            if candidate_len > max_chars:
                break
        elif len(norm_seg) > max_chars:
            clipped = _truncate_at_word_boundary(norm_seg, max_chars)
            if clipped:
                chosen.append(clipped)
            break

        chosen.append(norm_seg)
        chosen_keys.append(key)

    return "; ".join(chosen)


def aggregate_inlink_texts(
    links: Sequence[DocumentLinkRecord],
    *,
    max_chars: int = DEFAULT_MAX_INLINK_TEXT_CHARS,
) -> dict[str, str]:
    """Aggregate clean, deduplicated incoming anchor + extended text per target_doc_id."""
    by_target: dict[str, list[DocumentLinkRecord]] = defaultdict(list)
    for link in links:
        if not link.target_doc_id or link.target_doc_id == link.source_doc_id:
            continue
        by_target[link.target_doc_id].append(link)

    aggregated: dict[str, str] = {}
    for target_doc_id, target_links in by_target.items():
        phrase_counts: Counter[str] = Counter()
        phrase_best_text: dict[str, str] = {}
        phrase_order: list[str] = []

        for link in target_links:
            anchor = normalize_inline_text(link.anchor_text)
            ext = normalize_inline_text(link.extended_text)
            candidates: list[str] = []
            if anchor and ext:
                if anchor.lower() in ext.lower():
                    candidates.append(ext)
                else:
                    candidates.extend((anchor, ext))
            elif anchor:
                candidates.append(anchor)
            elif ext:
                candidates.append(ext)

            for cand in candidates:
                key = _normalize_dedup_key(cand)
                if not key:
                    continue
                phrase_counts[key] += 1
                if key not in phrase_best_text:
                    phrase_best_text[key] = cand
                    phrase_order.append(key)
                elif len(cand) > len(phrase_best_text[key]):
                    phrase_best_text[key] = cand

        order_index = {key: idx for idx, key in enumerate(phrase_order)}
        ranked_keys = sorted(
            phrase_order,
            key=lambda key: (-phrase_counts[key], order_index[key]),
        )
        ranked_segments = [phrase_best_text[key] for key in ranked_keys]
        combined = _join_dedup_segments(ranked_segments, max_chars=max_chars)
        if combined:
            aggregated[target_doc_id] = combined

    return aggregated


def extract_sapo_from_content(
    content_raw: str,
    title_raw: str = "",
    *,
    max_chars: int = DEFAULT_MAX_SAPO_CHARS,
) -> str:
    """Derive a clean lead excerpt (sapo) from flat extracted content when no meta sapo exists."""
    content = normalize_inline_text(content_raw)
    if not content:
        return ""

    head_slice = content[:1600]
    header_match = _NUKEVIET_HEADER_DATE_RE.search(head_slice)
    if header_match:
        candidate = content[header_match.end() :].strip()
    else:
        candidate = content
        title = normalize_inline_text(title_raw)
        if title and candidate.lower().startswith(title.lower()):
            stripped = candidate[len(title) :].lstrip(" -:|–—")
            if stripped:
                candidate = stripped

    candidate = _LEADING_URLS_RE.sub("", candidate).strip()
    if not candidate:
        return ""

    if len(candidate) <= max_chars:
        return candidate

    clipped = _truncate_at_word_boundary(candidate, max_chars)
    for punct in (". ", "! ", "? "):
        last_punct = clipped.rfind(punct)
        if last_punct >= max(60, max_chars // 2):
            return clipped[: last_punct + 1].strip()
    return clipped


def compose_intro_text(
    sapo: str,
    inlink_text_raw: str,
    *,
    max_chars: int = DEFAULT_MAX_INTRO_CHARS,
) -> str:
    """Combine sapo and aggregated inlink_text_raw without duplicate segments."""
    clean_sapo = _truncate_at_word_boundary(normalize_inline_text(sapo), DEFAULT_MAX_SAPO_CHARS)
    clean_inlink = normalize_inline_text(inlink_text_raw)

    if not clean_sapo and not clean_inlink:
        return ""
    if not clean_inlink:
        return _truncate_at_word_boundary(clean_sapo, max_chars)
    if not clean_sapo:
        return _truncate_at_word_boundary(clean_inlink, max_chars)

    sapo_key = _normalize_dedup_key(clean_sapo)
    remaining_segments: list[str] = []
    for seg in clean_inlink.split("; "):
        seg_key = _normalize_dedup_key(seg)
        if not seg_key:
            continue
        if _contains_phrase(sapo_key, seg_key):
            continue
        remaining_segments.append(seg.strip())

    if not remaining_segments:
        return _truncate_at_word_boundary(clean_sapo, max_chars)

    remaining_budget = max(0, max_chars - len(clean_sapo) - 3)
    if remaining_budget < 10:
        return _truncate_at_word_boundary(clean_sapo, max_chars)

    inlink_tail = _join_dedup_segments(remaining_segments, max_chars=remaining_budget)
    if not inlink_tail:
        return _truncate_at_word_boundary(clean_sapo, max_chars)
    return f"{clean_sapo} | {inlink_tail}"


def recover_sapo_from_intro(intro_raw: str | None, inlink_text_raw: str | None) -> str:
    """Recover the sapo prefix from previously stored intro_raw and inlink_text_raw."""
    clean_intro = normalize_inline_text(intro_raw)
    clean_inlink = normalize_inline_text(inlink_text_raw)
    if not clean_intro:
        return ""
    if not clean_inlink:
        return clean_intro

    inlink_keys = {
        _normalize_dedup_key(part)
        for part in clean_inlink.split("; ")
        if _normalize_dedup_key(part)
    }

    search_pos = 0
    while True:
        sep_idx = clean_intro.find(" | ", search_pos)
        if sep_idx == -1:
            break
        suffix = clean_intro[sep_idx + 3 :].strip()
        suffix_parts = [
            _normalize_dedup_key(part)
            for part in suffix.split("; ")
            if _normalize_dedup_key(part)
        ]
        if suffix_parts and all(
            part in inlink_keys or clean_inlink.lower().startswith(part)
            for part in suffix_parts
        ):
            return clean_intro[:sep_idx].strip()
        search_pos = sep_idx + 3

    intro_parts = [
        _normalize_dedup_key(part)
        for part in clean_intro.split("; ")
        if _normalize_dedup_key(part)
    ]
    if intro_parts and all(
        part in inlink_keys or clean_inlink.lower().startswith(part)
        for part in intro_parts
    ):
        return ""
    return clean_intro


def compose_content_for_indexing(body_raw: str, inlink_text_raw: str) -> str:
    """Combine clean body text and non-redundant inlink text for content tokenization."""
    body = normalize_inline_text(body_raw)
    inlink = normalize_inline_text(inlink_text_raw)
    if not body:
        return inlink
    if not inlink:
        return body

    body_key = _normalize_dedup_key(body)
    extra_segments = [
        seg.strip()
        for seg in inlink.split("; ")
        if seg.strip() and not _contains_phrase(body_key, _normalize_dedup_key(seg))
    ]
    if not extra_segments:
        return body
    return f"{body}\n{'; '.join(extra_segments)}"


def build_structured_search_text(
    title_raw: str,
    intro_raw: str,
    content_raw: str,
) -> str:
    """Format the 3-part HUST search document representation for PostgreSQL storage."""
    parts: list[str] = []
    if title_raw.strip():
        parts.append(f"[Tiêu đề]\n{title_raw.strip()}")
    if intro_raw.strip():
        parts.append(f"[Nội dung giới thiệu]\n{intro_raw.strip()}")
    if content_raw.strip():
        parts.append(f"[Nội dung văn bản]\n{content_raw.strip()}")
    return "\n\n".join(parts)


def build_three_part_document_fields(
    *,
    title_raw: str,
    sapo: str,
    body_raw: str,
    inlink_text_raw: str,
    tokenizer: Any | None = None,
) -> ThreePartDocumentFields:
    """Build normalized raw, PyVi-segmented, ASCII, and structured fields for 3-part search."""
    tokenize_fn = tokenizer or normalize_and_tokenize
    clean_title = normalize_inline_text(title_raw)
    clean_body = normalize_inline_text(body_raw)
    clean_inlink = normalize_inline_text(inlink_text_raw)
    clean_sapo = normalize_inline_text(sapo)

    intro_raw = compose_intro_text(clean_sapo, clean_inlink)
    effective_content_raw = clean_body if clean_body else clean_inlink
    content_for_index = compose_content_for_indexing(clean_body, clean_inlink)

    title_tok = tokenize_fn(clean_title)
    intro_tok = tokenize_fn(intro_raw)
    content_tok = tokenize_fn(content_for_index)

    structured = build_structured_search_text(clean_title, intro_raw, effective_content_raw)
    return ThreePartDocumentFields(
        title_raw=clean_title,
        title_segmented=title_tok.segmented,
        title_ascii=title_tok.ascii,
        intro_raw=intro_raw,
        intro_segmented=intro_tok.segmented,
        intro_ascii=intro_tok.ascii,
        content_raw=effective_content_raw,
        content_segmented=content_tok.segmented,
        content_ascii=content_tok.ascii,
        inlink_text_raw=clean_inlink,
        structured_search_text=structured,
    )
