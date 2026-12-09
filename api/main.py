"""EntityDelta HTTP API.  Run: python cli.py serve  (or uvicorn api.main:app --reload)"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, StreamingResponse
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from pydantic import BaseModel, Field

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


DESCRIPTION = """
Look up what a company runs on its website and in its Android app, and what changed.

Example: VLC's Android app uses the OkHttp SDK. Old changes are never edited or deleted.
Open [`/`](/) for the dashboard.
"""

TAGS = [
    {"name": "companies", "description": "Look up companies and their current web and mobile facts."},
    {"name": "changes", "description": "The change feed. Only successful observations ever produce changes."},
    {"name": "entities", "description": "Technologies, SDKs, permissions and versions across all companies."},
    {"name": "meta", "description": "Health and summary numbers."},
]

app = FastAPI(title="EntityDelta", version="0.1.0", description=DESCRIPTION, openapi_tags=TAGS, lifespan=lifespan)


class ChangeOut(BaseModel):
    model_config = {
        "json_schema_extra": {
            "example": {
                "id": 1396,
                "company_id": 114,
                "canonical_name": "duckduckgo.com",
                "primary_domain": "duckduckgo.com",
                "source": "mobile",
                "subject": "com.duckduckgo.mobile.android",
                "entity_type": "sdk",
                "entity": "OkHttp",
                "category": "Networking",
                "change_type": "added",
                "detail": {"evidence": ["package:okhttp3"]},
                "detected_at": "2026-11-29T01:27:06.202305Z",
            }
        }
    }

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


class CompanyUsingOut(BaseModel):
    id: int
    canonical_name: str
    primary_domain: str | None
    source: Source
    subject: str
    first_seen: datetime


class EntityCountOut(BaseModel):
    entity_type: str
    entity: str
    category: str | None
    companies: int


class StatsOut(BaseModel):
    companies: int
    active_facts: int
    web_facts: int
    mobile_facts: int
    changes_total: int
    changes_24h: int
    last_change_id: int | None
    last_change_at: datetime | None
    last_web_scan_at: datetime | None
    apps: int
    websites: int  # companies whose website was fetched successfully at least once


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


INDEX_PATH = Path(__file__).parent / "index.html"

_CHANGE_COLS = """
    e.id, e.company_id, c.canonical_name, c.primary_domain, e.source, e.subject,
    e.entity_type, e.entity, e.category, e.change_type, e.detail, e.detected_at
"""


@app.get("/", response_class=HTMLResponse, include_in_schema=False)
async def index():
    """Browser UI: live stats, company lookup and the change feed. Swagger stays at /docs."""
    return INDEX_PATH.read_text()


@app.get("/health", tags=["meta"], summary="Liveness and database check")
async def health(request: Request):
    async with request.app.state.pool.connection() as conn:
        await conn.execute("SELECT 1")
    return {"ok": True}


@app.get("/stats", response_model=StatsOut, tags=["meta"], summary="Summary numbers for the dashboard")
async def stats(request: Request):
    """Counts of companies, active facts and changes, plus the newest change id (used to poll for new ones)."""
    async with request.app.state.pool.connection() as conn:
        cur = await conn.execute(
            """
            SELECT
              (SELECT count(*) FROM companies)                                         AS companies,
              (SELECT count(*) FROM entity_state WHERE active)                         AS active_facts,
              (SELECT count(*) FROM entity_state WHERE active AND source = 'web')      AS web_facts,
              (SELECT count(*) FROM entity_state WHERE active AND source = 'mobile')   AS mobile_facts,
              (SELECT count(*) FROM change_events)                                     AS changes_total,
              (SELECT count(*) FROM change_events WHERE detected_at > now() - interval '24 hours') AS changes_24h,
              (SELECT max(id) FROM change_events)                                      AS last_change_id,
              (SELECT max(detected_at) FROM change_events)                             AS last_change_at,
              (SELECT max(scanned_at) FROM web_scans)                                  AS last_web_scan_at,
              (SELECT count(*) FROM mobile_apps)                                       AS apps,
              (SELECT count(DISTINCT company_id) FROM web_scans WHERE ok)              AS websites
            """
        )
        return await cur.fetchone()


@app.get(
    "/companies/lookup",
    response_model=CompanyOut,
    tags=["companies"],
    summary="Find the company behind a domain or Android package",
    responses={404: {"description": "No company has this identifier"}, 422: {"description": "Neither given"}},
)
async def lookup(
    request: Request,
    domain: str | None = Query(
        None,
        description="Any URL or host; normalised to the registrable domain.",
        examples=["https://www.duckduckgo.com"],
    ),
    package: str | None = Query(None, description="Android package name.", examples=["org.videolan.vlc"]),
):
    """Give exactly one of `domain` or `package`. Returns the company with all its active facts."""
    if not (domain or package):
        raise HTTPException(422, "provide domain or package")
    try:
        kind, value = ("domain", normalize_domain(domain)) if domain else ("android_package", package)
    except ValueError as e:
        raise HTTPException(422, str(e)) from e
    async with request.app.state.pool.connection() as conn:
        cur = await conn.execute(
            "SELECT company_id FROM company_identifiers WHERE kind = %s AND value = %s", (kind, value)
        )
        row = await cur.fetchone()
    if not row:
        raise HTTPException(404, f"no company for {kind}={value}")
    return await _company(request.app.state.pool, row["company_id"])


class CompanyRow(BaseModel):
    id: int
    name: str
    domain: str | None
    fact_count: int
    sources: list[Literal["web", "mobile"]] = Field(description="Feeds this company has data from")
    last_crawled_at: datetime | None = Field(description="Latest successful web crawl or APK scan")
    crawl_error: str | None = Field(
        description="Why the latest web crawl failed, e.g. `HTTP 403`; null if it worked or never ran",
        examples=["HTTP 403"],
    )


@app.get("/companies", response_model=list[CompanyRow], tags=["companies"], summary="List tracked companies")
async def list_companies(
    request: Request,
    q: str | None = Query(None, max_length=200, description="Part of a name, domain or package.", examples=["duck"]),
    limit: int = Query(500, ge=1, le=5000),
):
    """Every company with its active fact count, most facts first. `q` matches any of its domains or packages."""
    pattern = None
    if q and q.strip():
        pattern = "%" + q.strip().lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    async with request.app.state.pool.connection() as conn:
        cur = await conn.execute(
            """
            SELECT c.id, c.canonical_name AS name, c.primary_domain AS domain,
                   (SELECT count(*) FROM entity_state e WHERE e.company_id = c.id AND e.active) AS fact_count,
                   ARRAY_REMOVE(ARRAY[
                       CASE WHEN EXISTS (SELECT 1 FROM web_scans w WHERE w.company_id = c.id AND w.ok) THEN 'web' END,
                       CASE WHEN EXISTS (SELECT 1 FROM mobile_apps m WHERE m.company_id = c.id) THEN 'mobile' END
                   ], NULL) AS sources,
                   GREATEST(
                       (SELECT max(scanned_at) FROM web_scans w WHERE w.company_id = c.id AND w.ok),
                       (SELECT max(last_scanned) FROM mobile_apps m WHERE m.company_id = c.id)
                   ) AS last_crawled_at,
                   (SELECT CASE WHEN w.ok THEN NULL ELSE coalesce(w.error, 'HTTP ' || w.status_code) END
                    FROM web_scans w WHERE w.company_id = c.id ORDER BY w.scanned_at DESC LIMIT 1) AS crawl_error
            FROM companies c
            WHERE %(p)s::text IS NULL OR c.canonical_name ILIKE %(p)s OR EXISTS (
                SELECT 1 FROM company_identifiers i WHERE i.company_id = c.id AND i.value ILIKE %(p)s)
            ORDER BY fact_count DESC, c.canonical_name
            LIMIT %(limit)s
            """,
            {"p": pattern, "limit": limit},
        )
        return await cur.fetchall()


class SearchHit(BaseModel):
    company_id: int
    canonical_name: str
    kind: str
    value: str


@app.get(
    "/companies/search",
    response_model=list[SearchHit],
    tags=["companies"],
    summary="Find companies by part of a domain or package",
)
async def search_companies(
    request: Request,
    q: str = Query(..., min_length=1, max_length=200, examples=["duck"]),
    limit: int = Query(10, ge=1, le=50),
):
    """Matches anywhere in a domain or package name. Values that start with `q` come first."""
    pattern = "%" + q.strip().lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    async with request.app.state.pool.connection() as conn:
        cur = await conn.execute(
            """
            SELECT i.company_id, c.canonical_name, i.kind, i.value
            FROM company_identifiers i JOIN companies c ON c.id = i.company_id
            WHERE i.kind IN ('domain', 'android_package') AND i.value ILIKE %s
            ORDER BY (i.value ILIKE %s) DESC, length(i.value), i.value
            LIMIT %s
            """,
            (pattern, pattern[1:], limit),
        )
        return await cur.fetchall()


@app.get(
    "/companies/{company_id}",
    response_model=CompanyOut,
    tags=["companies"],
    summary="One company with its identifiers and active facts",
    responses={404: {"description": "Unknown company id"}},
)
async def get_company(request: Request, company_id: int):
    return await _company(request.app.state.pool, company_id)


@app.get(
    "/companies/{company_id}/changes",
    response_model=list[ChangeOut],
    tags=["companies"],
    summary="Change history for one company, oldest first",
)
async def company_changes(
    request: Request,
    company_id: int,
    since: datetime = Query(
        default_factory=lambda: datetime.now(UTC) - timedelta(days=7), description="Default: 7 days ago."
    ),
    limit: int = Query(500, ge=1, le=10_000),
):
    async with request.app.state.pool.connection() as conn:
        return await fetch_changes(conn, since, company_id=company_id, limit=limit)


@app.get("/changes", response_model=list[ChangeOut], tags=["changes"], summary="Change feed for a time window")
async def changes(
    request: Request,
    since: datetime = Query(
        default_factory=lambda: datetime.now(UTC) - timedelta(hours=1), description="Inclusive. Default: 1 hour ago."
    ),
    until: datetime | None = Query(None, description="Exclusive. Default: now."),
    source: Source | None = Query(None, description="Only `web` or only `mobile` changes."),
    limit: int = Query(1000, ge=1, le=10_000),
):
    """Changes with `since <= detected_at < until`, ordered by id (oldest first), stable for paging."""
    async with request.app.state.pool.connection() as conn:
        return await fetch_changes(conn, since, until, source=source, limit=limit)


@app.get("/changes/recent", response_model=list[ChangeOut], tags=["changes"], summary="Newest changes first")
async def recent_changes(
    request: Request,
    limit: int = Query(50, ge=1, le=500),
    after_id: int | None = Query(None, description="Only changes with a larger id. Poll with the last id you saw."),
    before_id: int | None = Query(None, description="Older than this id; page back with the oldest id you have."),
    source: Source | None = Query(None, description="Only `web` or only `mobile` changes."),
    entity: str | None = Query(None, description="Only changes to this technology / SDK.", examples=["Cloudflare"]),
):
    async with request.app.state.pool.connection() as conn:
        cur = await conn.execute(
            f"""
            SELECT {_CHANGE_COLS}
            FROM change_events e JOIN companies c ON c.id = e.company_id
            WHERE (%(after)s::bigint IS NULL OR e.id > %(after)s)
              AND (%(before)s::bigint IS NULL OR e.id < %(before)s)
              AND (%(source)s::text IS NULL OR e.source = %(source)s)
              AND (%(entity)s::text IS NULL OR e.entity = %(entity)s)
            ORDER BY e.id DESC LIMIT %(limit)s
            """,
            {"after": after_id, "before": before_id, "source": source, "entity": entity, "limit": limit},
        )
        return await cur.fetchall()


@app.get(
    "/updates/hourly",
    tags=["changes"],
    summary="NDJSON update file for one UTC hour",
    response_class=StreamingResponse,
    responses={200: {"content": {"application/x-ndjson": {}}, "description": "One change per line."}},
)
async def hourly_update(
    request: Request,
    hour: datetime | None = Query(None, description="Any time inside the hour. Default: the last complete hour."),
    source: Source | None = None,
):
    """What downstream systems ingest: one JSON object per line, same fields as `/changes`."""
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


@app.get(
    "/entities/top",
    response_model=list[EntityCountOut],
    tags=["entities"],
    summary="Most common technologies / SDKs right now",
)
async def top_entities(
    request: Request,
    source: Source | None = None,
    entity_type: str | None = Query(None, examples=["technology", "sdk", "permission"]),
    limit: int = Query(10, ge=1, le=100),
):
    async with request.app.state.pool.connection() as conn:
        cur = await conn.execute(
            """
            SELECT entity_type, entity, max(category) AS category, count(DISTINCT company_id) AS companies
            FROM entity_state
            WHERE active AND (%(source)s::text IS NULL OR source = %(source)s)
              AND (%(type)s::text IS NULL OR entity_type = %(type)s)
            GROUP BY entity_type, entity
            ORDER BY companies DESC, entity
            LIMIT %(limit)s
            """,
            {"source": source, "type": entity_type, "limit": limit},
        )
        return await cur.fetchall()


@app.get(
    "/entities/{entity_type}/{entity}/companies",
    response_model=list[CompanyUsingOut],
    tags=["entities"],
    summary="Reverse lookup: which companies use this?",
)
async def companies_using(request: Request, entity_type: str, entity: str, limit: int = Query(100, ge=1, le=1000)):
    """For example `/entities/sdk/OkHttp/companies` or `/entities/technology/Cloudflare/companies`."""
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
