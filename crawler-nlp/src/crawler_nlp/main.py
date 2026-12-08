from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI
from pydantic import BaseModel

from crawler_nlp.config import CrawlerSettings
from crawler_nlp.nlp import normalize_and_tokenize
from crawler_nlp.scheduler import create_crawl_scheduler


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Start APScheduler on startup when ENABLE_SCHEDULER=true and shut down cleanly."""
    settings = CrawlerSettings.from_env()
    scheduler: Any = None
    started = False
    try:
        if settings.enable_scheduler:
            scheduler = create_crawl_scheduler(settings)
            if not getattr(scheduler, "running", False):
                scheduler.start()
            started = True
            app.state.scheduler = scheduler
        else:
            app.state.scheduler = None
        yield
    finally:
        if scheduler is not None and (started or getattr(scheduler, "running", False)):
            scheduler.shutdown(wait=False)
        app.state.scheduler = None


app = FastAPI(
    title="HUST Crawler & NLP Service",
    version="0.2.0",
    lifespan=lifespan,
)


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
