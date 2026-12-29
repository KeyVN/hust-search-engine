from __future__ import annotations

import argparse
import os
import re
import sys
import unicodedata
from collections import Counter
from pathlib import Path
from typing import Iterable, Mapping, Sequence

from gensim.models import FastText, Word2Vec

from crawler_nlp.db import connect_db, ensure_schema_once
from crawler_nlp.nlp import VIETNAMESE_STOPWORDS

DEFAULT_RULES_PATH = Path(__file__).resolve().parent / "hust_synonyms.txt"
DEFAULT_OUTPUT_PATH = Path(os.getenv("SYNONYMS_FILE_PATH", "/shared/synonyms/synonyms.txt"))

_VALID_TOKEN_RE = re.compile(r"[^\W\d_]{2,}(?:_[^\W\d_]+)*", flags=re.UNICODE)
_ASCII_ONLY_RE = re.compile(r"^[a-z]+$")
_WORD_RE = re.compile(r"[^\W_]+", flags=re.UNICODE)
_ABBR_DOT_RE = re.compile(
    r"\b(gs|pgs|ts|ths|ks|tp|mr|ms|mrs|dr|vs|eg|ie|st|no)\.",
    flags=re.IGNORECASE,
)
_SENT_SPLIT_RE = re.compile(r"[.!?\n;|•·]+")

# Common English function words, URL/email/file tokens, and web boilerplate excluded from mined synonyms.
_ENGLISH_AND_WEB_NOISE: frozenset[str] = frozenset(
    {
        "the", "and", "for", "that", "with", "this", "from", "are", "was", "were",
        "have", "has", "had", "been", "will", "would", "could", "should", "can", "may",
        "might", "not", "but", "its", "our", "their", "your", "his", "her", "all",
        "any", "more", "most", "some", "such", "into", "over", "after", "before",
        "between", "through", "during", "about", "against", "above", "below", "how",
        "what", "why", "who", "when", "where", "which", "while", "also", "only",
        "other", "than", "then", "both", "each", "very", "just", "one", "two", "three",
        "use", "used", "using", "per", "via", "etc", "none", "you", "she", "him",
        "out", "off", "own", "too", "now", "new", "old", "get", "got", "set", "put",
        "http", "https", "www", "com", "org", "net", "edu", "gov", "html", "htm",
        "php", "pdf", "doc", "docx", "xls", "xlsx", "ppt", "pptx", "jpg", "jpeg",
        "png", "gif", "svg", "css", "xml", "json", "mailto", "tel", "fax", "url",
        "email", "web", "site", "page", "link", "click", "home", "view", "true",
        "false", "null", "error", "login", "logout", "admin", "index", "default",
        "search", "about", "news", "event", "events", "data", "info", "list", "form",
        "file", "files", "type", "name", "date", "time", "year", "years", "term",
        "note", "text", "user", "code", "part", "line", "case", "role", "plan",
        "area", "rate", "risk", "work", "team", "high", "well", "like", "make",
        "made", "take", "give", "come", "back", "down", "good", "best", "much",
        "many", "same", "even", "next", "last", "first", "second", "third", "based",
        "level", "study", "paper", "basic", "results", "result", "course", "courses",
        "system", "method", "model", "models", "review", "report", "journal", "volume",
        "issue", "press", "books", "ebook", "central", "global", "world", "local",
        "total", "order", "point", "table", "chart", "graph", "value", "values",
        "group", "groups", "number", "source", "rights", "reserved", "copyright",
        "policy", "privacy", "contact", "follow", "share", "media", "video", "audio",
        "image", "photo",
    }
)

# Common Vietnamese surnames and given names that frequently co-occur in staff/student lists.
_COMMON_VN_NAMES: frozenset[str] = frozenset(
    {
        "nguyễn", "trần", "lê", "phạm", "huỳnh", "hoàng", "phan", "vũ", "võ", "đặng",
        "bùi", "đỗ", "hồ", "ngô", "dương", "lý", "đinh", "trịnh", "đào", "đoàn",
        "lương", "chu", "phùng", "mai", "trương", "tạ", "quách", "nghiêm", "kiều",
        "thị", "văn", "minh", "anh", "hùng", "dũng", "tuấn", "huy", "duy", "linh",
        "hương", "lan", "nga", "hoa", "thu", "hà", "trang", "thảo", "phương", "hiền",
        "ngọc", "nhung", "quỳnh", "tâm", "tú", "nam", "sơn", "hải", "đức", "hoàn",
        "quang", "long", "phong", "đạt", "kiên", "cường", "thành", "tùng", "bình",
        "khánh", "hòa", "thắng", "huyền", "diễm",
        "nguyen", "tran", "pham", "hoang", "dinh", "bui", "dang", "ngo", "duong",
        "doan", "luong", "truong", "van", "thi", "hung", "dung", "tuan", "huong",
        "thao", "phuong",
    }
)


_VI_TONE_MARKS: frozenset[str] = frozenset({"\u0300", "\u0301", "\u0309", "\u0303", "\u0323"})

# Common Vietnamese antonym/contrast syllable pairs rejected when mining shared-syllable synonyms.
_ANTONYM_CONTRAST_PAIRS: frozenset[frozenset[str]] = frozenset(
    frozenset(pair)
    for pair in (
        ("dân", "hình"),
        ("trai", "gái"),
        ("nam", "nữ"),
        ("cầu", "đối"),
        ("dự", "quyết"),
        ("hạch", "quyết"),
        ("tính", "nghĩa"),
        ("tăng", "giảm"),
        ("lớn", "nhỏ"),
        ("cao", "thấp"),
        ("đầu", "cuối"),
        ("nội", "ngoại"),
        ("xuất", "nhập"),
        ("vĩ", "vi"),
        ("mở", "đóng"),
        ("tốt", "xấu"),
        ("đúng", "sai"),
        ("trước", "sau"),
        ("trên", "dưới"),
        ("bắt", "kết"),
        ("công", "tư"),
        ("cứng", "mềm"),
        ("nóng", "lạnh"),
        ("tĩnh", "động"),
        ("thuận", "ngược"),
        ("đại", "tiểu"),
        ("đa", "đơn"),
        ("khách", "chủ"),
        ("bán", "mua"),
        ("thu", "chi"),
        ("nhân", "quả"),
        ("gián", "trực"),
        ("vô", "hữu"),
        ("siêu", "vi"),
        ("sớm", "muộn"),
        ("mạnh", "yếu"),
        ("nhanh", "chậm"),
        ("ngắn", "dài"),
        ("mới", "cũ"),
        ("chủ", "bị"),
        ("tích", "tiêu"),
    )
)

# Specific whole-compound contrast pairs excluded from mined synonym output.
_EXCLUDED_COMPOUND_PAIRS: frozenset[frozenset[str]] = frozenset(
    frozenset(pair)
    for pair in (
        ("tối_đa", "tối_thiểu"),
        ("thành_công", "thất_bại"),
        ("đúng_đắn", "thù_địch"),
        ("định_tính", "định_nghĩa"),
        ("tiền_mặt", "tiền_gửi"),
        ("dự_toán", "quyết_toán"),
        ("hạch_toán", "quyết_toán"),
        ("bước_tiến", "bước_ngoặt"),
        ("cơ_sở", "cơ_quan"),
        ("kỹ_thuật", "kỹ_sư"),
        ("phụ_gia", "phụ_phẩm"),
    )
)

def _syllable_orthography_key(syllable: str) -> tuple[str, str]:
    """Return (base_without_tone_with_y_folded_to_i, tone_mark) for Vietnamese spelling variants."""
    nfd = unicodedata.normalize("NFD", syllable.replace("đ", "d").replace("Đ", "D"))
    tones = "".join(ch for ch in nfd if ch in _VI_TONE_MARKS)
    base = "".join(ch for ch in nfd if ch not in _VI_TONE_MARKS)
    base = unicodedata.normalize("NFC", base).lower().replace("y", "i")
    return base, tones


def classify_lexical_relation(a: str, b: str) -> str | None:
    """Classify strict lexical relationship between two Vietnamese compound tokens.

    Returns:
      - 'orthographic' for tone-placement / i-y spelling variants (e.g. kỹ_năng/kĩ_năng, phá_hủy/phá_huỷ).
      - 'shared_syllable' for 2-syllable compounds sharing one syllable at the SAME position
        (excluding known antonym/contrast pairs).
      - None otherwise (rejects co-hyponyms like cầu_lông/bóng_bàn and unrelated Word2Vec neighbors).
    """
    if not a or not b or a == b:
        return None
    if frozenset((a, b)) in _EXCLUDED_COMPOUND_PAIRS:
        return None

    pa, pb = a.split("_"), b.split("_")
    if len(pa) != len(pb):
        return None

    keys_a = [_syllable_orthography_key(s) for s in pa]
    keys_b = [_syllable_orthography_key(s) for s in pb]
    if keys_a == keys_b:
        return "orthographic"

    if len(pa) == 2:
        if pa[0] == pb[0] and pa[1] != pb[1]:
            if frozenset((pa[1], pb[1])) in _ANTONYM_CONTRAST_PAIRS:
                return None
            return "shared_syllable"
        if pa[1] == pb[1] and pa[0] != pb[0]:
            if frozenset((pa[0], pb[0])) in _ANTONYM_CONTRAST_PAIRS:
                return None
            return "shared_syllable"
    return None


def compute_proper_noun_ratios(raw_texts: Iterable[str | None]) -> dict[str, float]:
    """Compute mid-sentence capitalization ratio per lowercased word from content_raw."""
    cap_total: Counter[str] = Counter()
    cap_upper: Counter[str] = Counter()
    for raw in raw_texts:
        if not raw:
            continue
        cleaned = _ABBR_DOT_RE.sub(r"\1", raw)
        for segment in _SENT_SPLIT_RE.split(cleaned):
            words = re.findall(r"[^\W\d_]+", segment, flags=re.UNICODE)
            for idx, word in enumerate(words):
                if idx == 0:
                    continue
                wl = unicodedata.normalize("NFC", word).lower()
                cap_total[wl] += 1
                if word[0].isupper():
                    cap_upper[wl] += 1
    return {w: cap_upper[w] / cnt for w, cnt in cap_total.items() if cnt >= 5}


def _is_proper_noun_token(
    token: str,
    proper_noun_ratios: Mapping[str, float] | None,
    max_ratio: float = 0.35,
) -> bool:
    if not proper_noun_ratios:
        return False
    return any(proper_noun_ratios.get(part, 0.0) >= max_ratio for part in token.split("_") if part)


def is_valid_synonym_token(token: str, *, require_vietnamese: bool = False) -> bool:
    """Return True if token is a clean, non-stopword, non-numeric term for synonyms."""
    if not token or len(token) < 3:
        return False
    if token in VIETNAMESE_STOPWORDS:
        return False
    if token in _ENGLISH_AND_WEB_NOISE or token in _COMMON_VN_NAMES:
        return False
    if any(ch in token for ch in (",", "=", ">", " ", "\t", "\r", "\n")):
        return False
    if any(ch.isdigit() for ch in token):
        return False
    if token.count("_") >= 3 or len(token) > 28:
        return False
    if not _VALID_TOKEN_RE.fullmatch(token):
        return False
    if require_vietnamese and _ASCII_ONLY_RE.fullmatch(token):
        return False
    return True


def split_segmented_into_sentences(
    content_raw: str | None,
    content_segmented: str,
    *,
    max_len: int = 40,
) -> list[list[str]]:
    """Split a PyVi-segmented document into sentence token lists aligned with content_raw."""
    tokens = [
        unicodedata.normalize("NFC", tok).lower()
        for tok in str(content_segmented).split()
        if tok.strip()
    ]
    if len(tokens) < 2:
        return []
    if not content_raw or not content_raw.strip():
        return [
            tokens[i : i + max_len]
            for i in range(0, len(tokens), max_len)
            if len(tokens[i : i + max_len]) >= 2
        ]

    cleaned_raw = _ABBR_DOT_RE.sub(r"\1", content_raw)
    parts = _SENT_SPLIT_RE.split(cleaned_raw)
    sentences: list[list[str]] = []
    pos = 0
    for part in parts:
        raw_word_count = len(_WORD_RE.findall(part))
        if raw_word_count < 3:
            continue
        sent: list[str] = []
        consumed = 0
        while pos < len(tokens) and consumed < raw_word_count:
            tok = tokens[pos]
            sent.append(tok)
            consumed += tok.count("_") + 1
            pos += 1
        if 3 <= len(sent) <= 80:
            sentences.append(sent)
        elif len(sent) > 80:
            for i in range(0, len(sent), max_len):
                chunk = sent[i : i + max_len]
                if len(chunk) >= 3:
                    sentences.append(chunk)

    while pos < len(tokens):
        chunk = tokens[pos : pos + max_len]
        if len(chunk) >= 3:
            sentences.append(chunk)
        pos += max_len

    return sentences


def validate_solr_synonym_line(line: str, line_no: int = 1) -> None:
    """Validate a single Solr/Lucene synonym rule line (mirrors search-service pre-validator)."""
    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
        return

    if "=>" in stripped:
        parts = stripped.split("=>")
        if len(parts) != 2:
            raise ValueError(f"Line {line_no}: multiple '=>' operators: {line!r}")
        lhs, rhs = parts[0].strip(), parts[1].strip()
        if not lhs or not rhs:
            raise ValueError(f"Line {line_no}: empty side around '=>': {line!r}")
        for side in (lhs, rhs):
            tokens = [tok.strip() for tok in side.split(",")]
            if any(not tok for tok in tokens):
                raise ValueError(f"Line {line_no}: empty token around ',': {line!r}")
    else:
        tokens = [tok.strip() for tok in stripped.split(",")]
        if len(tokens) < 2 or any(not tok for tok in tokens):
            raise ValueError(f"Line {line_no}: invalid symmetric synonym rule: {line!r}")


def validate_solr_synonym_lines(lines: Iterable[str]) -> int:
    """Validate all lines and return count of active (non-comment, non-empty) rules."""
    rule_count = 0
    for idx, line in enumerate(lines, start=1):
        validate_solr_synonym_line(line, line_no=idx)
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            rule_count += 1
    return rule_count


def load_corpus_and_proper_nouns_from_db(
    dsn: str | None = None,
) -> tuple[list[list[str]], dict[str, float]]:
    """Fetch APPROVED docs from PostgreSQL as segmented sentences plus raw capitalization ratios."""
    sentences: list[list[str]] = []
    raw_texts: list[str | None] = []
    with connect_db(dsn) as conn:
        ensure_schema_once(conn)
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT content_raw, content_segmented
                FROM crawled_documents
                WHERE content_segmented IS NOT NULL
                  AND content_segmented <> ''
                  AND COALESCE(moderation_status, 'APPROVED') = 'APPROVED'
                """
            )
            for content_raw, content_segmented in cur.fetchall():
                raw_texts.append(content_raw)
                sentences.extend(split_segmented_into_sentences(content_raw, content_segmented))
    return sentences, compute_proper_noun_ratios(raw_texts)


def load_segmented_corpus_from_db(dsn: str | None = None) -> list[list[str]]:
    """Fetch APPROVED content_segmented docs from PostgreSQL split into clean sentences."""
    sentences, _ = load_corpus_and_proper_nouns_from_db(dsn)
    return sentences


def load_curated_rules(rules_path: Path | None = DEFAULT_RULES_PATH) -> list[str]:
    """Load and validate curated HUST abbreviation/synonym rules."""
    if rules_path is None or not rules_path.exists():
        return []
    raw_lines = rules_path.read_text(encoding="utf-8").splitlines()
    clean_lines: list[str] = []
    for idx, raw in enumerate(raw_lines, start=1):
        line = unicodedata.normalize("NFC", raw).strip()
        if not line or line.startswith("#"):
            continue
        validate_solr_synonym_line(line, line_no=idx)
        clean_lines.append(line)
    return clean_lines


def _compute_adjacency_stats(
    sentences: Sequence[Sequence[str]],
) -> tuple[Counter[str], Counter[tuple[str, str]], dict[str, Counter[str]], dict[str, Counter[str]]]:
    """Count token frequencies, unordered adjacencies, and left/right neighbor distributions."""
    unigram_counts: Counter[str] = Counter()
    pair_counts: Counter[tuple[str, str]] = Counter()
    right_counts: dict[str, Counter[str]] = {}
    left_counts: dict[str, Counter[str]] = {}
    for sent in sentences:
        n = len(sent)
        for i, tok in enumerate(sent):
            unigram_counts[tok] += 1
            if i + 1 < n:
                nxt = sent[i + 1]
                if tok != nxt:
                    pair = (tok, nxt) if tok < nxt else (nxt, tok)
                    pair_counts[pair] += 1
                    right_counts.setdefault(tok, Counter())[nxt] += 1
                    left_counts.setdefault(nxt, Counter())[tok] += 1
    return unigram_counts, pair_counts, right_counts, left_counts


def _is_truncated_compound(
    token: str,
    unigram_counts: Counter[str],
    right_counts: dict[str, Counter[str]],
    left_counts: dict[str, Counter[str]],
    max_dominant_ratio: float = 0.45,
) -> bool:
    """Reject PyVi-truncated compounds (e.g. 'hệ_truyền' almost always followed by 'động')."""
    count = unigram_counts.get(token, 0)
    if count < 5:
        return False
    for dist in (right_counts.get(token), left_counts.get(token)):
        if dist and (dist.most_common(1)[0][1] / count) >= max_dominant_ratio:
            return True
    return False


def _is_collocation(
    a: str,
    b: str,
    unigram_counts: Counter[str],
    pair_counts: Counter[tuple[str, str]],
    max_ratio: float,
) -> bool:
    pair = (a, b) if a < b else (b, a)
    pc = pair_counts.get(pair, 0)
    if pc == 0:
        return False
    denom = min(unigram_counts.get(a, 1), unigram_counts.get(b, 1))
    return (pc / max(1, denom)) > max_ratio


def _is_substring_variant(a: str, b: str) -> bool:
    return a in b or b in a


def mine_gensim_synonyms(
    sentences: Sequence[Sequence[str]],
    *,
    model_type: str = "word2vec",
    vector_size: int = 128,
    window: int = 4,
    min_count: int = 12,
    epochs: int = 10,
    min_similarity: float = 0.78,
    top_k: int = 1,
    max_rules: int = 100,
    seed: int = 42,
    require_vietnamese: bool | None = None,
    require_compound: bool | None = None,
    require_mutual: bool | None = None,
    require_lexical_relation: bool | None = None,
    max_df_ratio: float | None = None,
    max_collocation_ratio: float | None = None,
    proper_noun_ratios: Mapping[str, float] | None = None,
    workers: int = 2,
) -> list[str]:
    """Train Gensim Word2Vec/FastText on sentence-split corpus and extract high-precision Solr synonyms."""
    filtered_sentences = [
        [tok for tok in sent if tok]
        for sent in sentences
        if len(sent) >= 2
    ]
    if not filtered_sentences:
        return []

    is_large_corpus = len(filtered_sentences) >= 500
    eff_require_vi = is_large_corpus if require_vietnamese is None else require_vietnamese
    eff_require_compound = is_large_corpus if require_compound is None else require_compound
    eff_require_mutual = is_large_corpus if require_mutual is None else require_mutual
    eff_require_lex = is_large_corpus if require_lexical_relation is None else require_lexical_relation
    eff_max_df_ratio = (0.35 if is_large_corpus else None) if max_df_ratio is None else max_df_ratio
    eff_max_colloc = (0.15 if is_large_corpus else None) if max_collocation_ratio is None else max_collocation_ratio

    unigram_counts, pair_counts, right_counts, left_counts = _compute_adjacency_stats(filtered_sentences)
    sent_df: Counter[str] = Counter()
    if eff_max_df_ratio is not None:
        for sent in filtered_sentences:
            sent_df.update(set(sent))
    total_sents = len(filtered_sentences)

    model_cls = FastText if model_type.lower() == "fasttext" else Word2Vec
    model = model_cls(
        sentences=filtered_sentences,
        vector_size=vector_size,
        window=window,
        min_count=min_count,
        sg=1,
        negative=5,
        epochs=epochs,
        workers=workers,
        seed=seed,
    )

    kv = model.wv

    def _eligible(tok: str) -> bool:
        if not is_valid_synonym_token(tok, require_vietnamese=eff_require_vi):
            return False
        if eff_require_compound and "_" not in tok:
            return False
        if eff_max_df_ratio is not None and (sent_df[tok] / total_sents) > eff_max_df_ratio:
            return False
        if _is_proper_noun_token(tok, proper_noun_ratios):
            return False
        if is_large_corpus and _is_truncated_compound(tok, unigram_counts, right_counts, left_counts):
            return False
        return True

    def _is_mutual(a: str, b: str, topn: int = 10) -> bool:
        try:
            return any(nb == a for nb, _ in kv.most_similar(b, topn=topn))
        except KeyError:
            return False

    candidate_terms = [term for term in kv.index_to_key if _eligible(term)]

    rules: list[str] = []
    for term in candidate_terms:
        if len(rules) >= max_rules:
            break
        try:
            neighbors = kv.most_similar(term, topn=max(15, top_k * 8))
        except KeyError:
            continue

        selected: list[str] = []
        for neighbor, score in neighbors:
            if neighbor == term or not _eligible(neighbor):
                continue
            if _is_substring_variant(term, neighbor):
                continue
            if eff_require_lex:
                rel = classify_lexical_relation(term, neighbor)
                if rel is None:
                    continue
                req_sim = min(min_similarity, 0.70) if rel == "orthographic" else min_similarity
                if score < req_sim:
                    continue
            elif score < min_similarity:
                continue
            if eff_max_colloc is not None and _is_collocation(
                term, neighbor, unigram_counts, pair_counts, eff_max_colloc
            ):
                continue
            if eff_require_mutual and not _is_mutual(term, neighbor):
                continue
            if neighbor not in selected:
                selected.append(neighbor)
            if len(selected) >= top_k:
                break

        if selected:
            rule = f"{term} => {', '.join(selected)}"
            validate_solr_synonym_line(rule)
            rules.append(rule)

    return rules


def generate_synonyms_file(
    sentences: Sequence[Sequence[str]],
    *,
    output_path: Path,
    rules_path: Path | None = DEFAULT_RULES_PATH,
    model_type: str = "word2vec",
    vector_size: int = 128,
    window: int = 4,
    min_count: int = 12,
    epochs: int = 10,
    min_similarity: float = 0.78,
    top_k: int = 1,
    max_rules: int = 100,
    proper_noun_ratios: Mapping[str, float] | None = None,
) -> dict[str, int]:
    """Combine curated HUST rules and Gensim-mined rules, validate, and write atomically."""
    curated = load_curated_rules(rules_path)
    mined = mine_gensim_synonyms(
        sentences,
        model_type=model_type,
        vector_size=vector_size,
        window=window,
        min_count=min_count,
        epochs=epochs,
        min_similarity=min_similarity,
        top_k=top_k,
        max_rules=max_rules,
        proper_noun_ratios=proper_noun_ratios,
    )

    seen: set[str] = set()
    output_lines: list[str] = [
        "# HUST Search Engine - Solr/Lucene Synonyms",
        "# Curated HUST domain rules",
    ]
    curated_written = 0
    for rule in curated:
        if rule not in seen:
            seen.add(rule)
            output_lines.append(rule)
            curated_written += 1

    output_lines.append("")
    output_lines.append(
        f"# Gensim {model_type} mined candidates (min_similarity={min_similarity}, top_k={top_k})"
    )
    mined_written = 0
    for rule in mined:
        if rule not in seen:
            seen.add(rule)
            output_lines.append(rule)
            mined_written += 1

    total_rules = validate_solr_synonym_lines(output_lines)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = output_path.with_suffix(output_path.suffix + ".tmp")
    tmp_path.write_text("\n".join(output_lines) + "\n", encoding="utf-8")
    tmp_path.replace(output_path)

    return {
        "curated_rules": curated_written,
        "mined_rules": mined_written,
        "total_rules": total_rules,
    }


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Train Gensim Word2Vec/FastText on PostgreSQL corpus and export Solr synonyms.txt."
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_OUTPUT_PATH,
        help="Output synonyms.txt path (default: SYNONYMS_FILE_PATH or /shared/synonyms/synonyms.txt).",
    )
    parser.add_argument(
        "--rules-file",
        type=Path,
        default=DEFAULT_RULES_PATH,
        help="Optional curated HUST synonym rules file to merge.",
    )
    parser.add_argument(
        "--model",
        choices=("word2vec", "fasttext"),
        default="word2vec",
        help="Gensim embedding model type (default: word2vec).",
    )
    parser.add_argument("--vector-size", type=int, default=128)
    parser.add_argument("--window", type=int, default=4)
    parser.add_argument("--min-count", type=int, default=12)
    parser.add_argument("--epochs", type=int, default=10)
    parser.add_argument("--min-similarity", type=float, default=0.78)
    parser.add_argument("--top-k", type=int, default=1)
    parser.add_argument("--max-rules", type=int, default=100)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    sentences, proper_noun_ratios = load_corpus_and_proper_nouns_from_db()
    print(
        f"Loaded {len(sentences)} segmented sentences and "
        f"{len(proper_noun_ratios)} capitalization stats from PostgreSQL."
    )

    stats = generate_synonyms_file(
        sentences,
        output_path=args.output,
        rules_path=args.rules_file,
        model_type=args.model,
        vector_size=args.vector_size,
        window=args.window,
        min_count=args.min_count,
        epochs=args.epochs,
        min_similarity=args.min_similarity,
        top_k=args.top_k,
        max_rules=args.max_rules,
        proper_noun_ratios=proper_noun_ratios,
    )
    print(
        f"Wrote {args.output} (curated={stats['curated_rules']}, "
        f"mined={stats['mined_rules']}, total={stats['total_rules']})."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
