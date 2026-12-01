import unicodedata

from crawler_nlp.nlp import (
    VIETNAMESE_STOPWORDS,
    normalize_and_tokenize,
    strip_vietnamese_diacritics,
)


def test_strip_vietnamese_diacritics_maps_d_stroke_explicitly() -> None:
    assert strip_vietnamese_diacritics("Đại học Bách khoa Đường Trần Đại Nghĩa") == (
        "Dai hoc Bach khoa Duong Tran Dai Nghia"
    )
    assert strip_vietnamese_diacritics("điện_tử viễn_thông") == "dien_tu vien_thong"
    assert strip_vietnamese_diacritics("") == ""


def test_normalize_and_tokenize_real_hust_query() -> None:
    result = normalize_and_tokenize("học bổng sinh viên công nghệ thông tin bách khoa")
    assert "học_bổng" in result.tokens
    assert "sinh_viên" in result.tokens
    assert "công_nghệ" in result.tokens
    assert "bách_khoa" in result.tokens
    assert result.segmented == " ".join(result.tokens)
    assert result.ascii == " ".join(result.ascii_tokens)
    assert all("đ" not in tok for tok in result.ascii_tokens)


def test_normalize_and_tokenize_handles_decomposed_unicode() -> None:
    nfd = unicodedata.normalize("NFD", "Trường Công nghệ Thông tin và Truyền thông")
    nfc = unicodedata.normalize("NFC", "Trường Công nghệ Thông tin và Truyền thông")
    assert normalize_and_tokenize(nfd) == normalize_and_tokenize(nfc)


def test_stopwords_are_normalized_and_preserve_domain_terms() -> None:
    for word in VIETNAMESE_STOPWORDS:
        assert word == unicodedata.normalize("NFC", word).lower()
    for domain_term in ("học_bổng", "sinh_viên", "đào_tạo", "tuyển_sinh", "thông_báo"):
        assert domain_term not in VIETNAMESE_STOPWORDS
