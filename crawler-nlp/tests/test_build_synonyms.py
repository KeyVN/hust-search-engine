from __future__ import annotations

from pathlib import Path

import pytest

from crawler_nlp.build_synonyms import (
    DEFAULT_RULES_PATH,
    generate_synonyms_file,
    load_curated_rules,
    mine_gensim_synonyms,
    validate_solr_synonym_line,
    validate_solr_synonym_lines,
)


def test_default_hust_curated_rules_are_valid_solr_syntax() -> None:
    rules = load_curated_rules(DEFAULT_RULES_PATH)
    assert len(rules) >= 20
    assert any(rule.startswith("cntt =>") for rule in rules)
    assert any("bkhn" in rule and "hust" in rule for rule in rules)
    assert any(rule.startswith("sv => sinh_viên") for rule in rules)
    assert validate_solr_synonym_lines(rules) == len(rules)


@pytest.mark.parametrize(
    "bad_line",
    [
        "=> foo_bar",
        "foo_bar =>",
        "foo_bar => ",
        "a => b => c",
        "a, , b",
        "a => b, ",
        "single_token_without_comma",
    ],
)
def test_validate_solr_synonym_line_rejects_malformed_rules(bad_line: str) -> None:
    with pytest.raises(ValueError):
        validate_solr_synonym_line(bad_line)


def test_gensim_word2vec_and_fasttext_pipeline_generates_valid_synonyms_file(
    tmp_path: Path,
) -> None:
    sample_corpus = [
        ["sinh_viên", "bách_khoa", "nhận", "học_bổng", "khuyến_khích", "học_tập"],
        ["sinh_viên", "đại_học", "bách_khoa", "đăng_ký", "học_bổng", "tài_trợ"],
        ["trường", "công_nghệ", "thông_tin", "tuyển_sinh", "khoa_học", "máy_tính"],
        ["trường", "công_nghệ", "thông_tin", "đào_tạo", "trí_tuệ", "nhân_tạo"],
        ["kỳ_thi", "đánh_giá", "tư_duy", "tuyển_sinh", "đại_học", "bách_khoa"],
        ["giảng_viên", "nghiên_cứu", "khoa_học", "công_nghệ", "bách_khoa"],
    ] * 8

    mined_w2v = mine_gensim_synonyms(
        sample_corpus,
        model_type="word2vec",
        vector_size=24,
        window=3,
        min_count=2,
        epochs=15,
        min_similarity=0.1,
        top_k=2,
    )
    assert len(mined_w2v) > 0
    assert validate_solr_synonym_lines(mined_w2v) == len(mined_w2v)

    output_file = tmp_path / "synonyms.txt"
    stats = generate_synonyms_file(
        sample_corpus,
        output_path=output_file,
        rules_path=DEFAULT_RULES_PATH,
        model_type="fasttext",
        vector_size=24,
        window=3,
        min_count=2,
        epochs=10,
        min_similarity=0.1,
        top_k=2,
        max_rules=20,
    )
    assert output_file.exists()
    assert stats["curated_rules"] >= 20
    assert stats["mined_rules"] > 0
    assert stats["total_rules"] == stats["curated_rules"] + stats["mined_rules"]

    written_lines = output_file.read_text(encoding="utf-8").splitlines()
    assert validate_solr_synonym_lines(written_lines) == stats["total_rules"]
