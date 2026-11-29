"""EntityDelta HTTP API.  Run: uvicorn api.main:app --reload"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from pydantic import BaseModel

from db.connection import get_dsn
from db.diff_engine import fetch_changes, to_jsonl
from db.resolver import normalize_domain

Source = Literal["web", "mobile"]


@asynccontextmanager
async def lifespan(app: FastAPI):
    pool = AsyncConnectionPool(get_dsn(), min_size=1, max_size=10, kwargs={"row_factory": dict_row}, open=False)
    await pool.open(wait=True, timeout=15)
    app.state.pool = pool
    yield
    await pool.close()


app = FastAPI(title="EntityDelta", version="0.1.0", lifespan=lifespan)


class ChangeOut(BaseModel):
    id: int
    company_id: int
    canonical_name: str
    primary_domain: str | None
    source: Source
    subject: str
    entity_type: str
    entity: str
    category: str | None
    change_type: Literal["added", "removed"]
    detail: dict[str, Any]
    detected_at: datetime


class StateOut(BaseModel):
    source: Source
    subject: str
    entity_type: str
    entity: str
    category: str | None
    evidence: list[Any]
    first_seen: datetime
    last_seen: datetime


class CompanyOut(BaseModel):
    id: int
    canonical_name: str
    primary_domain: str | None
    identifiers: list[dict[str, str]]
    current: list[StateOut]


async def _company(pool, company_id: int) -> CompanyOut:
    async with pool.connection() as conn:
        cur = await conn.execute(
            "SELECT id, canonical_name, primary_domain FROM companies WHERE id = %s", (company_id,)
        )
        c = await cur.fetchone()
        if not c:
            raise HTTPException(404, "company not found")
        cur = await conn.execute(
            "SELECT kind, value FROM company_identifiers WHERE company_id = %s ORDER BY kind, value", (company_id,)
        )
        ids = await cur.fetchall()
        cur = await conn.execute(
            """
            SELECT source, subject, entity_type, entity, category, evidence, first_seen, last_seen
            FROM entity_state WHERE company_id = %s AND active
            ORDER BY source, subject, entity_type, entity
            """,
            (company_id,),
        )
        state = await cur.fetchall()
    return CompanyOut(**c, identifiers=ids, current=state)


@app.get("/health")
async def health(request: Request):
    async with request.app.state.pool.connection() as conn:
        await conn.execute("SELECT 1")
    return {"ok": True}


@app.get("/companies/lookup", response_model=CompanyOut)
async def lookup(request: Request, domain: str | None = None, package: str | None = None):
    """Resolve a domain or Android package to its company and current state."""
    if not (domain or package):
        raise HTTPException(422, "provide domain or package")
    kind, value = ("domain", normalize_domain(domain)) if domain else ("android_package", package)
    async with request.app.state.pool.connection() as conn:
        cur = await conn.execute(
            "SELECT company_id FROM company_identifiers WHERE kind = %s AND value = %s", (kind, value)
        )
        row = await cur.fetchone()
    if not row:
        raise HTTPException(404, f"no company for {kind}={value}")
    return await _company(request.app.state.pool, row["company_id"])


@app.get("/companies/{company_id}", response_model=CompanyOut)
async def get_company(request: Request, company_id: int):
    return await _company(request.app.state.pool, company_id)


@app.get("/companies/{company_id}/changes", response_model=list[ChangeOut])
async def company_changes(
    request: Request,
    company_id: int,
    since: datetime = Query(default_factory=lambda: datetime.now(UTC) - timedelta(days=7)),
    limit: int = Query(500, ge=1, le=10_000),
):
    async with request.app.state.pool.connection() as conn:
        return await fetch_changes(conn, since, company_id=company_id, limit=limit)


@app.get("/changes", response_model=list[ChangeOut])
async def changes(
    request: Request,
    since: datetime = Query(default_factory=lambda: datetime.now(UTC) - timedelta(hours=1)),
    until: datetime | None = None,
    source: Source | None = None,
    limit: int = Query(1000, ge=1, le=10_000),
):
    async with request.app.state.pool.connection() as conn:
        return await fetch_changes(conn, since, until, source=source, limit=limit)


@app.get("/updates/hourly")
async def hourly_update(request: Request, hour: datetime | None = None, source: Source | None = None):
    """NDJSON update file for one UTC hour (default: the last complete hour)."""
    now = datetime.now(UTC)
    start = (hour or now - timedelta(hours=1)).astimezone(UTC).replace(minute=0, second=0, microsecond=0)
    end = start + timedelta(hours=1)
    async with request.app.state.pool.connection() as conn:
        rows = await fetch_changes(conn, start, end, source=source, limit=1_000_000)
    return StreamingResponse(
        to_jsonl(rows),
        media_type="application/x-ndjson",
        headers={"Content-Disposition": f'attachment; filename="entitydelta-{start:%Y%m%dT%H}.jsonl"'},
    )


@app.get("/entities/{entity_type}/{entity}/companies")
async def companies_using(request: Request, entity_type: str, entity: str, limit: int = Query(100, le=1000)):
    """Reverse lookup: which companies currently use this technology / SDK?"""
    async with request.app.state.pool.connection() as conn:
        cur = await conn.execute(
            """
            SELECT c.id, c.canonical_name, c.primary_domain, s.source, s.subject, s.first_seen
            FROM entity_state s JOIN companies c ON c.id = s.company_id
            WHERE s.active AND s.entity_type = %s AND s.entity = %s
            ORDER BY s.first_seen DESC LIMIT %s
            """,
            (entity_type, entity, limit),
        )
        return await cur.fetchall()
