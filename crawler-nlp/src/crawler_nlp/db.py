from __future__ import annotations

import os
from contextlib import contextmanager
from typing import Iterator

import psycopg


def get_database_dsn() -> str:
    """Build PostgreSQL connection string from environment variables."""
    if os.getenv("DATABASE_URL"):
        return os.environ["DATABASE_URL"]
    host = os.getenv("POSTGRES_HOST", "localhost")
    port = os.getenv("POSTGRES_PORT", "5432")
    dbname = os.getenv("POSTGRES_DB", "hust_search")
    user = os.getenv("POSTGRES_USER", "hust_search")
    password = os.getenv("POSTGRES_PASSWORD", "changeme_local_dev_only")
    return f"postgresql://{user}:{password}@{host}:{port}/{dbname}"


@contextmanager
def connect_db(dsn: str | None = None) -> Iterator[psycopg.Connection]:
    """Open a PostgreSQL connection with autocommit disabled."""
    conn = psycopg.connect(dsn or get_database_dsn())
    try:
        yield conn
    finally:
        conn.close()
