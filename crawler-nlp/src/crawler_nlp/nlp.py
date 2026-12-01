from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from pyvi import ViTokenizer

# Match tokens made of Unicode letters/digits, optionally joined by single underscores
# (matches Lucene VietnameseSegmentedAnalyzer: LetterOrDigit || '_').
_TOKEN_PATTERN = re.compile(r"[^\W_]+(?:_[^\W_]+)*", flags=re.UNICODE)

# Curated Vietnamese stopwords (NFC, lowercase, PyVi-segmented forms).
# Excludes domain-significant HUST terms (học, sinh_viên, trường, thông_báo, đào_tạo, ...).
_RAW_VIETNAMESE_STOPWORDS: tuple[str, ...] = (
    "và",
    "của",
    "là",
    "các",
    "những",
    "một",
    "một_số",
    "một_cách",
    "trong",
    "cho",
    "với",
    "được",
    "tại",
    "từ",
    "có",
    "không",
    "này",
    "đó",
    "ấy",
    "kia",
    "nọ",
    "như",
    "như_vậy",
    "như_là",
    "về",
    "theo",
    "khi",
    "đến",
    "để",
    "vào",
    "ra",
    "lên",
    "xuống",
    "nên",
    "cho_nên",
    "nhưng",
    "tuy_nhiên",
    "hoặc",
    "hay",
    "nếu",
    "thì",
    "vì",
    "bởi_vì",
    "do",
    "do_đó",
    "bằng",
    "qua",
    "trên",
    "dưới",
    "sau",
    "trước",
    "giữa",
    "nhiều",
    "ít",
    "rất",
    "quá",
    "đã",
    "đang",
    "sẽ",
    "vẫn",
    "còn",
    "cũng",
    "chỉ",
    "mới",
    "nhất",
    "hơn",
    "nữa",
    "lại",
    "rồi",
    "mà",
    "bị",
    "phải",
    "cần",
    "muốn",
    "nào",
    "gì",
    "ai",
    "đâu",
    "sao",
    "bao_nhiêu",
    "thế_nào",
    "tại_sao",
    "mọi",
    "mỗi",
    "từng",
    "cả",
    "tất_cả",
    "khác",
    "vừa",
    "ngay",
    "luôn",
    "thường",
    "đều",
    "cùng",
    "nhằm",
    "đối_với",
    "bởi",
    "về_việc",
    "trong_đó",
    "ngoài_ra",
    "tuy",
    "dù",
    "mặc_dù",
    "thậm_chí",
    "vì_vậy",
    "vì_thế",
    "nói_chung",
    "đồng_thời",
    "bên_cạnh",
    "thông_qua",
    "trở_lên",
    "trở_xuống",
    "ở",
    "đây",
    "đấy",
    "thế",
    "vậy",
    "chưa",
    "chẳng",
    "chớ",
    "hãy",
    "xin",
    "ạ",
    "nhé",
    "nhỉ",
    "ơi",
    "à",
    "ừ",
    "thôi",
    "chính",
    "tự",
    "riêng",
    "bản_thân",
)

VIETNAMESE_STOPWORDS: frozenset[str] = frozenset(
    unicodedata.normalize("NFC", word).lower() for word in _RAW_VIETNAMESE_STOPWORDS
)


@dataclass(frozen=True, slots=True)
class TokenizeResult:
    segmented: str
    ascii: str
    tokens: list[str]
    ascii_tokens: list[str]


def strip_vietnamese_diacritics(text: str) -> str:
    """Strip Vietnamese diacritics after explicit đ/Đ -> d/D mapping."""
    if not text:
        return ""
    mapped = text.replace("đ", "d").replace("Đ", "D")
    nfd = unicodedata.normalize("NFD", mapped)
    stripped = "".join(ch for ch in nfd if unicodedata.category(ch) != "Mn")
    return unicodedata.normalize("NFC", stripped)


def normalize_and_tokenize(
    text: str,
    *,
    remove_stopwords: bool = False,
) -> TokenizeResult:
    """Run invariant pipeline: NFC -> lowercase -> ViTokenizer.tokenize() -> ASCII.

    Shared by both POST /tokenize and the document ingestion pipeline so index-time
    and query-time segmentation remain strictly aligned.
    """
    if not text or not text.strip():
        return TokenizeResult(segmented="", ascii="", tokens=[], ascii_tokens=[])

    # Invariant order: NFC -> lowercase -> ViTokenizer.tokenize()
    normalized = unicodedata.normalize("NFC", text).lower()
    raw_segmented = ViTokenizer.tokenize(normalized)
    tokens = _TOKEN_PATTERN.findall(raw_segmented)

    if remove_stopwords:
        tokens = [tok for tok in tokens if tok not in VIETNAMESE_STOPWORDS]

    ascii_tokens = [strip_vietnamese_diacritics(tok) for tok in tokens]
    return TokenizeResult(
        segmented=" ".join(tokens),
        ascii=" ".join(ascii_tokens),
        tokens=tokens,
        ascii_tokens=ascii_tokens,
    )
