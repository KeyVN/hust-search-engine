from fastapi import FastAPI
from pydantic import BaseModel

from crawler_nlp.nlp import normalize_and_tokenize

app = FastAPI(title="HUST Crawler & NLP Service", version="0.2.0")


class TokenizeRequest(BaseModel):
    text: str
    remove_stopwords: bool = False


class TokenizeResponse(BaseModel):
    segmented: str
    ascii: str
    tokens: list[str]
    ascii_tokens: list[str]


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "UP", "service": "crawler-nlp"}


@app.post("/tokenize", response_model=TokenizeResponse)
def tokenize(request: TokenizeRequest) -> TokenizeResponse:
    result = normalize_and_tokenize(
        request.text,
        remove_stopwords=request.remove_stopwords,
    )
    return TokenizeResponse(
        segmented=result.segmented,
        ascii=result.ascii,
        tokens=result.tokens,
        ascii_tokens=result.ascii_tokens,
    )
