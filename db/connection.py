"""Async PostgreSQL connection helpers (psycopg v3, raw SQL, no ORM)."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

DEFAULT_DSN = "postgresql://entity:entity@localhost:5434/entitydelta"
SCHEMA_PATH = Path(__file__).with_name("schema.sql")


def get_dsn() -> str:
    dsn = os.environ.get("DATABASE_URL") or DEFAULT_DSN
   
    if dsn.startswith("postgres://"):
        dsn = "postgresql://" + dsn[len("postgres://") :]
    return dsn


@asynccontextmanager
async def open_pool(dsn: str | None = None, max_size: int = 10) -> AsyncIterator[AsyncConnectionPool]:
    pool = AsyncConnectionPool(
        dsn or get_dsn(),
        min_size=1,
        max_size=max_size,
        kwargs={"row_factory": dict_row},
        open=False,
    )
    await pool.open(wait=True, timeout=15)
    try:
        yield pool
    finally:
        await pool.close()


async def init_db(pool: AsyncConnectionPool) -> None:
    """Apply db/schema.sql (idempotent)."""
    sql = SCHEMA_PATH.read_text()
    async with pool.connection() as conn:
        await conn.execute(sql)
