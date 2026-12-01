import re
import unicodedata

from fastapi import FastAPI
from pydantic import BaseModel

_TOKEN_PATTERN = re.compile(r"[\w]+", flags=re.UNICODE)

app = FastAPI(title="HUST Crawler & NLP Service", version="0.1.0")


class TokenizeRequest(BaseModel):
    text: str
    remove_stopwords: bool = False


class TokenizeResponse(BaseModel):
    segmented: str
    ascii: str
    tokens: list[str]
    ascii_tokens: list[str]


def _strip_vietnamese_diacritics(text: str) -> str:
    # 'đ'/'Đ' does not decompose under Unicode NFD, so map it explicitly first.
    mapped = text.replace("đ", "d").replace("Đ", "D")
    nfd = unicodedata.normalize("NFD", mapped)
    stripped = "".join(ch for ch in nfd if unicodedata.category(ch) != "Mn")
    return unicodedata.normalize("NFC", stripped)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "UP", "service": "crawler-nlp"}


@app.post("/tokenize", response_model=TokenizeResponse)
def tokenize_stub(request: TokenizeRequest) -> TokenizeResponse:
    normalized = unicodedata.normalize("NFC", request.text).lower()
    tokens = _TOKEN_PATTERN.findall(normalized)
    ascii_tokens = [_strip_vietnamese_diacritics(token) for token in tokens]
    return TokenizeResponse(
        segmented=" ".join(tokens),
        ascii=" ".join(ascii_tokens),
        tokens=tokens,
        ascii_tokens=ascii_tokens,
    )
