from __future__ import annotations

import json
import re
import threading
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import unquote, urlsplit

ModerationStatus = Literal["APPROVED", "QUARANTINED", "REJECTED"]

DEFAULT_RULES_PATH = Path(__file__).resolve().parent / "moderation_rules.json"

_URL_EXTRACT_RE = re.compile(r"https?://[^\s<>\"'()\[\]{}]+", re.IGNORECASE)
_WORD_RE = re.compile(r"\w+", re.UNICODE)
_ASCII_TOKEN_CHAR_RE = re.compile(r"^[a-z0-9]$", re.IGNORECASE)


def _normalize_text(text: str | None) -> str:
    if not text:
        return ""
    return unicodedata.normalize("NFC", str(text))


def _compile_boundary_term_regex(term: str, *, slug_mode: bool = False) -> re.Pattern[str]:
    """Compile a case-insensitive regex with strict word/slug boundaries around term."""
    norm = unicodedata.normalize("NFC", term.strip())
    escaped = re.escape(norm)
    if slug_mode:
        # In URLs, hyphens/underscores/slashes act as delimiters; prevent matching substrings inside words.
        escaped = escaped.replace(r"\-", r"[-_\s/]+")
        return re.compile(rf"(?<![a-z0-9]){escaped}(?![a-z0-9])", re.IGNORECASE)

    # For text: match flexible whitespace/hyphens between multi-word terms with Unicode word boundaries.
    escaped = re.sub(r"\\[\s]+", r"\\s+", escaped)
    left = r"(?<!\w)" if norm and norm[0].isalnum() else ""
    right = r"(?!\w)" if norm and norm[-1].isalnum() else ""
    return re.compile(f"{left}{escaped}{right}", re.IGNORECASE | re.UNICODE)


def _is_hust_host(host: str) -> bool:
    cleaned = host.strip().lower().rstrip(".")
    return cleaned == "hust.edu.vn" or cleaned.endswith(".hust.edu.vn")


def _extract_host(url: str) -> str:
    try:
        return (urlsplit(url.strip()).hostname or "").lower().rstrip(".")
    except ValueError:
        return ""


def _extract_link_url(entry: Any) -> str:
    if isinstance(entry, str):
        return entry.strip()
    if isinstance(entry, Mapping):
        for key in ("target_url", "url", "href"):
            val = entry.get(key)
            if val:
                return str(val).strip()
        return ""
    for attr in ("target_url", "url", "href"):
        val = getattr(entry, attr, None)
        if val:
            return str(val).strip()
    return ""


def _extract_link_anchor(entry: Any) -> str:
    if isinstance(entry, Mapping):
        return str(entry.get("anchor_text") or "").strip()
    return str(getattr(entry, "anchor_text", "") or "").strip()


def _is_benign_external_host(host: str, benign_domains: frozenset[str]) -> bool:
    cleaned = host.strip().lower().rstrip(".")
    if not cleaned:
        return True
    for domain in benign_domains:
        if cleaned == domain or cleaned.endswith(f".{domain}"):
            return True
    return False


@dataclass(frozen=True, slots=True)
class ModerationResult:
    """Result returned by URL-tier or document-tier moderation checks."""

    status: ModerationStatus
    score: float
    reasons: tuple[str, ...] = ()

    @property
    def is_approved(self) -> bool:
        return self.status == "APPROVED"

    @property
    def is_blocked(self) -> bool:
        return self.status in ("QUARANTINED", "REJECTED")

    @property
    def primary_reason(self) -> str:
        return self.reasons[0] if self.reasons else "none"


@dataclass(frozen=True, slots=True)
class _CompiledUrlRuleGroup:
    name: str
    category: str
    weight: float
    patterns: tuple[tuple[str, re.Pattern[str]], ...]


@dataclass(frozen=True, slots=True)
class _CompiledContentCategory:
    name: str
    weight_per_match: float
    unique_bonus: float
    max_score: float
    patterns: tuple[tuple[str, re.Pattern[str]], ...]


@dataclass(frozen=True, slots=True)
class _CompiledScriptRule:
    name: str
    regex: re.Pattern[str]
    min_chars: int
    min_ratio: float
    base_score: float
    dominant_ratio: float
    dominant_score: float
    spam_combo_bonus: float


@dataclass(frozen=True, slots=True)
class _CompiledDefaceErrorRule:
    name: str
    weight: float
    discountable: bool
    regexes: tuple[re.Pattern[str], ...]
    check_title_and_head_chars: int | None


class ContentModerator:
    """Two-tier weighted content & URL moderation engine backed by JSON rules."""

    def __init__(self, rules: Mapping[str, Any]) -> None:
        self.raw_rules: Mapping[str, Any] = rules
        thresholds = rules.get("thresholds") or {}
        self.quarantine_threshold: float = float(thresholds.get("quarantine", 40.0))
        self.reject_threshold: float = float(thresholds.get("reject", 70.0))
        self.url_block_threshold: float = float(thresholds.get("url_block", 50.0))

        # Compile Tier-1 URL rules
        url_groups: list[_CompiledUrlRuleGroup] = []
        raw_url_rules = rules.get("url_rules") or {}
        for group_name, cfg in raw_url_rules.items():
            if not isinstance(cfg, Mapping):
                continue
            compiled_pats: list[tuple[str, re.Pattern[str]]] = []
            for term in cfg.get("patterns") or ():
                label = str(term).strip()
                if label:
                    compiled_pats.append((label, _compile_boundary_term_regex(label, slug_mode=True)))
            for rx in cfg.get("regexes") or ():
                rx_str = str(rx).strip()
                if rx_str:
                    compiled_pats.append((rx_str, re.compile(rx_str, re.IGNORECASE)))
            url_groups.append(
                _CompiledUrlRuleGroup(
                    name=str(group_name),
                    category=str(cfg.get("category") or group_name),
                    weight=float(cfg.get("weight", 50.0)),
                    patterns=tuple(compiled_pats),
                )
            )
        self._url_groups: tuple[_CompiledUrlRuleGroup, ...] = tuple(url_groups)

        # Compile Group A (SEO spam)
        content_rules = rules.get("content_rules") or {}
        group_a = content_rules.get("group_a_seo_spam") or {}
        self._title_intro_multiplier: float = float(group_a.get("title_intro_multiplier", 1.8))
        self._url_match_bonus: float = float(group_a.get("url_match_bonus", 35.0))
        seo_categories: list[_CompiledContentCategory] = []
        for cat_name, cfg in (group_a.get("categories") or {}).items():
            if not isinstance(cfg, Mapping):
                continue
            pats = tuple(
                (str(t).strip(), _compile_boundary_term_regex(str(t), slug_mode=False))
                for t in (cfg.get("terms") or ())
                if str(t).strip()
            )
            seo_categories.append(
                _CompiledContentCategory(
                    name=str(cat_name),
                    weight_per_match=float(cfg.get("weight_per_match", 15.0)),
                    unique_bonus=float(cfg.get("unique_bonus", 8.0)),
                    max_score=float(cfg.get("max_score", 90.0)),
                    patterns=pats,
                )
            )
        self._seo_categories: tuple[_CompiledContentCategory, ...] = tuple(seo_categories)

        # Compile Group B (Foreign scripts)
        group_b = content_rules.get("group_b_foreign_script_hack") or {}
        scripts: list[_CompiledScriptRule] = []
        for s_name, cfg in (group_b.get("scripts") or {}).items():
            if not isinstance(cfg, Mapping):
                continue
            scripts.append(
                _CompiledScriptRule(
                    name=str(s_name),
                    regex=re.compile(str(cfg["regex"])),
                    min_chars=int(cfg.get("min_chars", 20)),
                    min_ratio=float(cfg.get("min_ratio", 0.08)),
                    base_score=float(cfg.get("base_score", 30.0)),
                    dominant_ratio=float(cfg.get("dominant_ratio", 0.35)),
                    dominant_score=float(cfg.get("dominant_score", 55.0)),
                    spam_combo_bonus=float(cfg.get("spam_combo_bonus", 25.0)),
                )
            )
        self._script_rules: tuple[_CompiledScriptRule, ...] = tuple(scripts)

        # Compile Group C (Deface / errors / placeholders)
        group_c = content_rules.get("group_c_deface_and_errors") or {}
        deface_rules: list[_CompiledDefaceErrorRule] = []
        for r_name, cfg in group_c.items():
            if not isinstance(cfg, Mapping):
                continue
            head_chars = cfg.get("check_title_and_head_chars")
            deface_rules.append(
                _CompiledDefaceErrorRule(
                    name=str(r_name),
                    weight=float(cfg.get("weight", 70.0)),
                    discountable=bool(cfg.get("discountable", False)),
                    regexes=tuple(re.compile(str(rx)) for rx in (cfg.get("regexes") or ())),
                    check_title_and_head_chars=int(head_chars) if head_chars is not None else None,
                )
            )
        self._deface_error_rules: tuple[_CompiledDefaceErrorRule, ...] = tuple(deface_rules)

        # Compile Group D (Link farm)
        group_d = content_rules.get("group_d_link_farm") or {}
        self._min_external_links: int = int(group_d.get("min_external_links", 15))
        self._min_unique_external_domains: int = int(group_d.get("min_unique_external_domains", 8))
        self._max_external_links_per_100_words: float = float(
            group_d.get("max_external_links_per_100_words", 6.0)
        )
        self._low_text_words_threshold: int = int(group_d.get("low_text_words_threshold", 150))
        self._link_farm_base_score: float = float(group_d.get("base_score", 45.0))
        self._link_farm_severe_links: int = int(group_d.get("severe_external_links", 30))
        self._link_farm_severe_domains: int = int(group_d.get("severe_unique_domains", 15))
        self._link_farm_severe_ratio: float = float(
            group_d.get("severe_ratio_per_100_words", 12.0)
        )
        self._link_farm_severe_score: float = float(group_d.get("severe_score", 75.0))
        self._link_farm_spam_domain_bonus: float = float(group_d.get("spam_domain_bonus", 25.0))
        self._benign_external_domains: frozenset[str] = frozenset(
            str(d).strip().lower().rstrip(".")
            for d in (group_d.get("benign_external_domains") or ())
            if str(d).strip()
        )

        # Compile Academic Whitelist
        wl = rules.get("academic_whitelist") or {}
        self._wl_points_per_term: float = float(wl.get("points_per_term", 5.0))
        self._wl_protected_sub_bonus: float = float(wl.get("protected_subdomain_bonus", 8.0))
        self._wl_max_discount: float = float(wl.get("max_discount", 30.0))
        self._wl_protected_subdomains: frozenset[str] = frozenset(
            str(s).strip().lower().rstrip(".")
            for s in (wl.get("protected_subdomains") or ())
            if str(s).strip()
        )
        self._wl_context_patterns: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
            (str(t).strip(), _compile_boundary_term_regex(str(t), slug_mode=False))
            for t in (wl.get("context_terms") or ())
            if str(t).strip()
        )

    @classmethod
    def from_rules_file(cls, rules_path: Path | str = DEFAULT_RULES_PATH) -> ContentModerator:
        """Load moderation rules from a JSON file and return a compiled ContentModerator."""
        path = Path(rules_path)
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, Mapping):
            raise ValueError(f"Expected JSON object in moderation rules file: {path}")
        return cls(raw)

    def _classify_score(self, score: float) -> ModerationStatus:
        if score >= self.reject_threshold:
            return "REJECTED"
        if score >= self.quarantine_threshold:
            return "QUARANTINED"
        return "APPROVED"

    def _compute_academic_discount(self, subdomain: str, combined_text: str) -> float:
        discount = 0.0
        if subdomain and subdomain in self._wl_protected_subdomains:
            discount += self._wl_protected_sub_bonus

        if combined_text:
            sample = combined_text if len(combined_text) <= 20000 else f"{combined_text[:15000]}\n{combined_text[-5000:]}"
            for _label, rx in self._wl_context_patterns:
                if rx.search(sample):
                    discount += self._wl_points_per_term
                    if discount >= self._wl_max_discount:
                        return self._wl_max_discount
        return min(discount, self._wl_max_discount)

    def _evaluate_url_signals(self, url: str, anchor_text: str = "") -> tuple[float, list[str]]:
        if not url and not anchor_text:
            return 0.0, []
        decoded_url = unquote(url or "")
        url_parts = urlsplit(decoded_url) if decoded_url else None
        # Inspect path + query + fragment (and hostname if external)
        url_target = (
            f"{url_parts.path}?{url_parts.query}#{url_parts.fragment}"
            if url_parts is not None
            else decoded_url
        )
        host = (url_parts.hostname or "").lower() if url_parts is not None else ""
        if host and not _is_hust_host(host):
            url_target = f"{host}{url_target}"

        total_score = 0.0
        reasons: list[str] = []
        matched_categories: set[str] = set()

        for group in self._url_groups:
            hits: list[str] = []
            for label, rx in group.patterns:
                if rx.search(url_target):
                    hits.append(label)
            if hits:
                total_score += group.weight
                matched_categories.add(group.category)
                sample = ", ".join(dict.fromkeys(hits[:3]))
                reasons.append(f"{group.category}:{sample}")

        # Inspect anchor text for strong spam phrases (tier-1 early block).
        clean_anchor = _normalize_text(anchor_text)
        if clean_anchor:
            for cat in self._seo_categories:
                anchor_hits = [label for label, rx in cat.patterns if rx.search(clean_anchor)]
                if anchor_hits:
                    anchor_weight = max(cat.weight_per_match * 1.5, 30.0) if cat.name in {
                        "gambling_brands",
                        "adult_18",
                        "illegal_services",
                    } else cat.weight_per_match
                    # Avoid double-adding full score if URL already hit same spam class
                    if f"url_anchor_{cat.name}" not in matched_categories:
                        total_score += min(anchor_weight * len(anchor_hits), 70.0)
                        matched_categories.add(f"url_anchor_{cat.name}")
                        reasons.append(
                            f"anchor_{cat.name}:{', '.join(dict.fromkeys(anchor_hits[:3]))}"
                        )

        return round(total_score, 2), reasons

    def check_url_moderation(self, url: str, anchor_text: str = "") -> ModerationResult:
        """Tier-1 moderation gate checking URL path/query and optional anchor text."""
        score, reasons = self._evaluate_url_signals(url, anchor_text)
        if score >= self.reject_threshold:
            return ModerationResult(status="REJECTED", score=score, reasons=tuple(reasons))
        if score >= self.url_block_threshold:
            return ModerationResult(status="QUARANTINED", score=score, reasons=tuple(reasons))
        return ModerationResult(status="APPROVED", score=score, reasons=tuple(reasons))

    def _collect_external_links(
        self,
        outlinks: Sequence[Any],
        content: str,
    ) -> tuple[list[str], list[str], int]:
        """Return (untrusted_external_urls, untrusted_unique_domains, spam_external_count)."""
        raw_urls: list[tuple[str, str]] = []
        seen_urls: set[str] = set()

        for entry in outlinks or ():
            u = _extract_link_url(entry)
            if not u or not u.lower().startswith(("http://", "https://")):
                continue
            key = u.lower()
            if key in seen_urls:
                continue
            seen_urls.add(key)
            raw_urls.append((u, _extract_link_anchor(entry)))

        if content:
            for match in _URL_EXTRACT_RE.finditer(content):
                u = match.group(0).rstrip(".,;:!?'\"")
                key = u.lower()
                if key in seen_urls:
                    continue
                seen_urls.add(key)
                raw_urls.append((u, ""))

        untrusted_urls: list[str] = []
        unique_domains: set[str] = set()
        spam_count = 0

        for u, anchor in raw_urls:
            host = _extract_host(u)
            if not host or _is_hust_host(host):
                continue
            if _is_benign_external_host(host, self._benign_external_domains):
                continue
            untrusted_urls.append(u)
            unique_domains.add(host)
            url_score, _ = self._evaluate_url_signals(u, anchor)
            if url_score >= self.url_block_threshold:
                spam_count += 1

        return untrusted_urls, sorted(unique_domains), spam_count

    def moderate_document(
        self,
        url: str,
        title: str = "",
        intro: str = "",
        content: str = "",
        outlinks: Sequence[Any] = (),
    ) -> ModerationResult:
        """Tier-2 weighted moderation across URL, SEO spam, foreign scripts, deface/errors, and link farm."""
        norm_title = _normalize_text(title)
        norm_intro = _normalize_text(intro)
        norm_content = _normalize_text(content)
        subdomain = _extract_host(url)

        head_text = f"{norm_title}\n{norm_intro}".strip()
        # Scan head + tail on huge PDFs so scanning stays fast while still catching footer SEO injections.
        body_text = (
            norm_content
            if len(norm_content) <= 40000
            else f"{norm_content[:25000]}\n{norm_content[-15000:]}"
        )
        combined_text = f"{head_text}\n{body_text}".strip()

        discountable_score = 0.0
        non_discountable_score = 0.0
        reasons: list[str] = []
        has_spam_signal = False

        # Tier-1 URL contribution
        url_score, url_reasons = self._evaluate_url_signals(url)
        if url_score >= self.url_block_threshold:
            has_spam_signal = True
            discountable_score += min(url_score, 65.0)
            reasons.extend(url_reasons)
        elif url_score > 0:
            discountable_score += min(url_score, self._url_match_bonus)
            reasons.extend(url_reasons)

        # Group A: SEO spam (gambling, adult 18+, illegal services)
        head_lower = head_text.lower()
        body_lower = body_text.lower()
        for cat in self._seo_categories:
            head_matches = 0
            body_matches = 0
            unique_hits: list[str] = []
            for label, rx in cat.patterns:
                key = label.lower()
                # Fast literal pre-check skips regex engine completely on non-matching terms.
                first_tok = key.split()[0].split("-")[0]
                in_head = first_tok in head_lower
                in_body = first_tok in body_lower
                if not in_head and not in_body:
                    continue
                h_found = len(rx.findall(head_text)) if in_head else 0
                b_found = len(rx.findall(body_text)) if in_body else 0
                if h_found or b_found:
                    unique_hits.append(label)
                    head_matches += h_found
                    body_matches += b_found
            if not unique_hits:
                continue

            raw_cat_score = (
                (head_matches * cat.weight_per_match * self._title_intro_multiplier)
                + (body_matches * cat.weight_per_match)
                + (max(0, len(unique_hits) - 1) * cat.unique_bonus)
            )
            cat_score = min(raw_cat_score, cat.max_score)
            discountable_score += cat_score
            has_spam_signal = True
            reasons.append(
                f"group_a_{cat.name}:{', '.join(unique_hits[:3])}({head_matches + body_matches})"
            )

        # Group B: Foreign Script / Multilingual Keyword Hack
        alpha_chars: int | None = None
        for script in self._script_rules:
            script_hits = script.regex.findall(combined_text)
            script_chars = len(script_hits)
            if script_chars < script.min_chars:
                continue
            if alpha_chars is None:
                alpha_chars = sum(1 for ch in combined_text if ch.isalpha())
            if alpha_chars <= 0:
                break
            ratio = script_chars / alpha_chars
            if ratio < script.min_ratio and not has_spam_signal:
                continue
            if ratio >= script.dominant_ratio:
                s_score = script.dominant_score
            elif ratio >= script.min_ratio:
                s_score = script.base_score
            else:
                # Low ratio alone is tolerated on CVs/syllabi, but flagged when combined with spam.
                s_score = script.base_score * 0.6

            if has_spam_signal:
                s_score += script.spam_combo_bonus
            discountable_score += s_score
            reasons.append(
                f"group_b_{script.name}_script:chars={script_chars},ratio={ratio:.2f}"
            )

        # Group C: Deface, Directory Listing, Server Placeholder, PHP/SQL Stack Traces
        for rule in self._deface_error_rules:
            target = (
                f"{norm_title}\n{norm_content[: rule.check_title_and_head_chars]}"
                if rule.check_title_and_head_chars is not None
                else combined_text
            )
            hit_count = sum(1 for rx in rule.regexes if rx.search(target))
            if hit_count > 0:
                rule_score = rule.weight + (20.0 if hit_count >= 2 and rule.discountable else 0.0)
                if rule.discountable:
                    discountable_score += rule_score
                else:
                    non_discountable_score += rule_score
                reasons.append(f"group_c_{rule.name}")

        # Group D: Link Farm (external non-HUST links only)
        untrusted_urls, unique_domains, spam_ext_count = self._collect_external_links(
            outlinks, body_text
        )
        ext_count = len(untrusted_urls)
        dom_count = len(unique_domains)
        word_count = len(_WORD_RE.findall(combined_text))
        ratio_per_100 = (ext_count / max(word_count, 1)) * 100.0

        link_farm_score = 0.0
        if (
            ext_count >= self._link_farm_severe_links
            and dom_count >= self._link_farm_severe_domains
            and (
                ratio_per_100 >= self._link_farm_severe_ratio
                or word_count < self._low_text_words_threshold
            )
        ):
            link_farm_score = self._link_farm_severe_score
        elif (
            ext_count >= self._min_external_links
            and dom_count >= self._min_unique_external_domains
            and (
                ratio_per_100 >= self._max_external_links_per_100_words
                or word_count < self._low_text_words_threshold
            )
        ):
            link_farm_score = self._link_farm_base_score

        if spam_ext_count >= 2:
            link_farm_score += self._link_farm_spam_domain_bonus
            has_spam_signal = True

        if link_farm_score > 0:
            discountable_score += link_farm_score
            reasons.append(
                f"group_d_link_farm:ext={ext_count},domains={dom_count},per100w={ratio_per_100:.1f}"
            )

        # Academic context discount (only applied to discountable score; never rescues deface/server placeholder/dir listing)
        discount = 0.0
        if discountable_score > 0:
            discount = self._compute_academic_discount(subdomain, combined_text)

        final_score = round(
            non_discountable_score + max(0.0, discountable_score - discount),
            2,
        )
        status = self._classify_score(final_score)
        deduped_reasons = tuple(dict.fromkeys(reasons))
        return ModerationResult(status=status, score=final_score, reasons=deduped_reasons)


_DEFAULT_MODERATOR_LOCK = threading.Lock()
_DEFAULT_MODERATOR: ContentModerator | None = None


def get_default_moderator() -> ContentModerator:
    """Return process-wide cached ContentModerator loaded from moderation_rules.json."""
    global _DEFAULT_MODERATOR
    if _DEFAULT_MODERATOR is not None:
        return _DEFAULT_MODERATOR
    with _DEFAULT_MODERATOR_LOCK:
        if _DEFAULT_MODERATOR is None:
            _DEFAULT_MODERATOR = ContentModerator.from_rules_file(DEFAULT_RULES_PATH)
        return _DEFAULT_MODERATOR


def reload_default_moderator(rules_path: Path | str | None = None) -> ContentModerator:
    """Reload the cached default moderator from disk (useful for tests or rule updates)."""
    global _DEFAULT_MODERATOR
    path = Path(rules_path) if rules_path is not None else DEFAULT_RULES_PATH
    with _DEFAULT_MODERATOR_LOCK:
        _DEFAULT_MODERATOR = ContentModerator.from_rules_file(path)
        return _DEFAULT_MODERATOR


def check_url_moderation(url: str, anchor_text: str = "") -> ModerationResult:
    """Tier-1 URL moderation gate using the default rules configuration."""
    return get_default_moderator().check_url_moderation(url, anchor_text)


def moderate_document(
    url: str,
    title: str = "",
    intro: str = "",
    content: str = "",
    outlinks: Sequence[Any] = (),
) -> ModerationResult:
    """Tier-2 document moderation gate using the default rules configuration."""
    return get_default_moderator().moderate_document(
        url=url,
        title=title,
        intro=intro,
        content=content,
        outlinks=outlinks,
    )


__all__ = [
    "ContentModerator",
    "DEFAULT_RULES_PATH",
    "ModerationResult",
    "ModerationStatus",
    "check_url_moderation",
    "get_default_moderator",
    "moderate_document",
    "reload_default_moderator",
]
