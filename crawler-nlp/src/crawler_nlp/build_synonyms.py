from __future__ import annotations

import argparse
import os
import re
import sys
import unicodedata
from pathlib import Path
from typing import Iterable, Sequence

from gensim.models import FastText, Word2Vec

from crawler_nlp.db import connect_db, ensure_schema_once
from crawler_nlp.nlp import VIETNAMESE_STOPWORDS

DEFAULT_RULES_PATH = Path(__file__).resolve().parent / "hust_synonyms.txt"
DEFAULT_OUTPUT_PATH = Path(os.getenv("SYNONYMS_FILE_PATH", "/shared/synonyms/synonyms.txt"))

_VALID_TOKEN_RE = re.compile(r"[^\W\d_][^\W_]*(?:_[^\W_]+)*", flags=re.UNICODE)


def is_valid_synonym_token(token: str) -> bool:
    """Return True if token is a clean, non-stopword, non-numeric term for synonyms."""
    if not token or len(token) < 2:
        return False
    if token in VIETNAMESE_STOPWORDS:
        return False
    if any(ch in token for ch in (",", "=", ">", " ", "\t", "\r", "\n")):
        return False
    return bool(_VALID_TOKEN_RE.fullmatch(token))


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


def load_segmented_corpus_from_db(dsn: str | None = None) -> list[list[str]]:
    """Fetch non-empty content_segmented documents with APPROVED moderation status from PostgreSQL."""
    sentences: list[list[str]] = []
    with connect_db(dsn) as conn:
        ensure_schema_once(conn)
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT content_segmented
                FROM crawled_documents
                WHERE content_segmented IS NOT NULL
                  AND content_segmented <> ''
                  AND COALESCE(moderation_status, 'APPROVED') = 'APPROVED'
                """
            )
            for (content_segmented,) in cur.fetchall():
                tokens = [
                    unicodedata.normalize("NFC", tok).lower()
                    for tok in str(content_segmented).split()
                    if tok.strip()
                ]
                if len(tokens) >= 2:
                    sentences.append(tokens)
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


def mine_gensim_synonyms(
    sentences: Sequence[Sequence[str]],
    *,
    model_type: str = "word2vec",
    vector_size: int = 100,
    window: int = 5,
    min_count: int = 3,
    epochs: int = 10,
    min_similarity: float = 0.72,
    top_k: int = 3,
    max_rules: int = 300,
    seed: int = 42,
) -> list[str]:
    """Train Gensim Word2Vec/FastText on segmented corpus and extract Solr synonym rules."""
    filtered_sentences = [
        [tok for tok in sent if tok]
        for sent in sentences
        if len(sent) >= 2
    ]
    if not filtered_sentences:
        return []

    model_cls = FastText if model_type.lower() == "fasttext" else Word2Vec
    model = model_cls(
        sentences=filtered_sentences,
        vector_size=vector_size,
        window=window,
        min_count=min_count,
        sg=1,
        epochs=epochs,
        workers=1,
        seed=seed,
    )

    kv = model.wv
    candidate_terms = [
        term
        for term in kv.index_to_key
        if is_valid_synonym_token(term)
    ]

    rules: list[str] = []
    for term in candidate_terms:
        if len(rules) >= max_rules:
            break
        try:
            neighbors = kv.most_similar(term, topn=top_k * 3)
        except KeyError:
            continue

        selected: list[str] = []
        for neighbor, score in neighbors:
            if score < min_similarity:
                continue
            if neighbor == term or not is_valid_synonym_token(neighbor):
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
    vector_size: int = 100,
    window: int = 5,
    min_count: int = 3,
    epochs: int = 10,
    min_similarity: float = 0.72,
    top_k: int = 3,
    max_rules: int = 300,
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
    )

    # Deduplicate exact rules while preserving order (curated rules first).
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
    parser.add_argument("--vector-size", type=int, default=100)
    parser.add_argument("--window", type=int, default=5)
    parser.add_argument("--min-count", type=int, default=3)
    parser.add_argument("--epochs", type=int, default=10)
    parser.add_argument("--min-similarity", type=float, default=0.72)
    parser.add_argument("--top-k", type=int, default=3)
    parser.add_argument("--max-rules", type=int, default=300)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    sentences = load_segmented_corpus_from_db()
    print(f"Loaded {len(sentences)} segmented documents from PostgreSQL.")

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
    )
    print(
        f"Wrote {args.output} (curated={stats['curated_rules']}, "
        f"mined={stats['mined_rules']}, total={stats['total_rules']})."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
