from __future__ import annotations

from pathlib import Path

import pytest

from crawler_nlp.build_synonyms import (
    DEFAULT_RULES_PATH,
    classify_lexical_relation,
    compute_proper_noun_ratios,
    generate_synonyms_file,
    is_valid_synonym_token,
    load_curated_rules,
    mine_gensim_synonyms,
    split_segmented_into_sentences,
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


def test_split_segmented_into_sentences_preserves_titles_and_splits_boundaries() -> None:
    raw = (
        "PGS. Nguyễn Văn A công bố đề tài mới. "
        "Sinh viên Bách khoa nhận học bổng khuyến khích! "
        "Xem thêm thông tin tại trang đào tạo."
    )
    seg = (
        "pgs nguyễn văn a công_bố đề_tài mới "
        "sinh_viên bách_khoa nhận học_bổng khuyến_khích "
        "xem thêm thông_tin tại trang đào_tạo"
    )
    sents = split_segmented_into_sentences(raw, seg)
    assert len(sents) == 3
    assert "công_bố" in sents[0]
    assert "học_bổng" in sents[1]
    assert "đào_tạo" in sents[2]


@pytest.mark.parametrize(
    "noisy_token",
    [
        "the",
        "is",
        "https",
        "www",
        "edu",
        "ph1131",
        "em7361",
        "k68",
        "ngành1",
        "nguyễn",
        "ab",
    ],
)
def test_is_valid_synonym_token_rejects_noise_codes_urls_and_names(noisy_token: str) -> None:
    assert not is_valid_synonym_token(noisy_token)


def test_is_valid_synonym_token_accepts_clean_vietnamese_compounds() -> None:
    assert is_valid_synonym_token("học_bổng", require_vietnamese=True)
    assert is_valid_synonym_token("tuyển_sinh", require_vietnamese=True)
    assert not is_valid_synonym_token("education", require_vietnamese=True)


def test_classify_lexical_relation_and_proper_noun_filtering() -> None:
    assert classify_lexical_relation("kỹ_năng", "kĩ_năng") == "orthographic"
    assert classify_lexical_relation("phá_hủy", "phá_huỷ") == "orthographic"
    assert classify_lexical_relation("liệt_sỹ", "liệt_sĩ") == "orthographic"
    assert classify_lexical_relation("vĩ_mô", "vi_mô") is None

    assert classify_lexical_relation("tận_tâm", "tận_tình") == "shared_syllable"
    assert classify_lexical_relation("lắp_ráp", "lắp_đặt") == "shared_syllable"
    assert classify_lexical_relation("chất_thải", "rác_thải") == "shared_syllable"

    # Reject antonyms, co-hyponyms, unrelated terms, and cross-position overlap
    assert classify_lexical_relation("dân_sự", "hình_sự") is None
    assert classify_lexical_relation("con_trai", "con_gái") is None
    assert classify_lexical_relation("cầu_lông", "bóng_bàn") is None
    assert classify_lexical_relation("đúng_đắn", "thù_địch") is None
    assert classify_lexical_relation("hấp_phụ", "phụ_gia") is None
    assert classify_lexical_relation("xi_măng", "thủy_điện") is None
    assert classify_lexical_relation("nhiệt_độ", "ma_sát") is None
    assert classify_lexical_relation("bao_giờ", "cha_mẹ") is None

    raw_docs = [
        "Hội nghị tại Quảng Trị có ông Hồng Quân tham dự. Hôm sau Hồng Quân tới Quảng Trị. "
        "Nhiều sinh viên từ Quảng Trị. Đề tài của Hồng Quân ở Quảng Trị. "
        "Ông Hồng Quân làm việc tại Quảng Trị. Trường chào đón ông Hồng Quân."
    ]
    ratios = compute_proper_noun_ratios(raw_docs)
    assert ratios["quảng"] >= 0.8
    assert ratios["quân"] >= 0.8
