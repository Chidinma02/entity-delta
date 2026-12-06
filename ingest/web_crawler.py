"""Async web crawler + signature-based technology detection."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
from lxml import etree
from pyquery import PyQuery

from db.diff_engine import sync_state
from db.resolver import normalize_domain, resolve_company

SIGNATURES_PATH = Path(__file__).resolve().parent.parent / "signatures" / "web_tech.json"
USER_AGENT = "EntityDeltaBot/0.1 (+research crawler)"
MAX_BODY = 2_000_000


def load_signatures(path: Path = SIGNATURES_PATH) -> dict[str, dict]:
    return json.loads(path.read_text())["technologies"]


def parse_html(html: str) -> PyQuery:
    """Parse an HTML document with pyquery; broken or empty markup yields an empty document."""
    try:
        return PyQuery((html or "").strip() or "<html></html>", parser="html")
    except (etree.ParserError, ValueError):
        return PyQuery("<html></html>", parser="html")


def page_title(doc: PyQuery) -> str | None:
    text = doc("title").eq(0).text().strip()
    return text[:300] or None


def _any(patterns: list[str], haystacks: list[str]) -> str | None:
    for p in patterns:
        rx = re.compile(p, re.I)
        for h in haystacks:
            if rx.search(h):
                return h
    return None


def detect_technologies(
    html: str,
    headers: Mapping[str, str],
    cookies: Mapping[str, str],
    signatures: Mapping[str, Mapping[str, Any]],
) -> dict[str, dict]:
    """Return {tech: {"category": str, "evidence": [str, ...]}} for every signature that matches."""
    doc = parse_html(html)
    assets = [el.get("src") or "" for el in doc("script[src]")]
    assets += [el.get("href") or "" for el in doc("link[href]")]
    metas = {(el.get("name") or "").lower(): el.get("content") or "" for el in doc("meta[name]")}
    hdrs = {k.lower(): v for k, v in headers.items()}
    cookie_names = list(cookies)

    found: dict[str, dict] = {}
    for tech, sig in signatures.items():
        evidence: list[str] = []
        if hit := _any(sig.get("scripts", []), assets):
            evidence.append(f"script:{hit[:120]}")
        for p in sig.get("html", []):
            if m := re.search(p, html or "", re.I):
                evidence.append(f"html:{m.group(0)[:80]}")
                break
        for name, p in sig.get("meta", {}).items():
            if (v := metas.get(name.lower())) is not None and re.search(p, v, re.I):
                evidence.append(f"meta:{name}={v[:60]}")
        for name, p in sig.get("headers", {}).items():
            if (v := hdrs.get(name.lower())) is not None and re.search(p, v, re.I):
                evidence.append(f"header:{name}={v[:60]}")
        if hit := _any(sig.get("cookies", []), cookie_names):
            evidence.append(f"cookie:{hit}")
        if evidence:
            found[tech] = {"category": sig.get("category"), "evidence": evidence[:5]}
    return found


@dataclass
class CrawlResult:
    domain: str
    ok: bool
    status_code: int | None = None
    final_url: str | None = None
    title: str | None = None
    error: str | None = None
    technologies: dict[str, dict] = field(default_factory=dict)


async def crawl_domain(
    client: httpx.AsyncClient, domain: str, signatures: Mapping[str, Mapping[str, Any]]
) -> CrawlResult:
    last_err = "unreachable"
    for scheme in ("https", "http"):
        try:
            resp = await client.get(f"{scheme}://{domain}/")
        except httpx.HTTPError as e:
            last_err = f"{type(e).__name__}: {e}"[:300]
            continue
        html = resp.text[:MAX_BODY]
        title = page_title(parse_html(html))
        # 4xx/5xx pages (bot walls, errors) say little about the real stack: don't diff against them.
        ok = resp.status_code < 400
        return CrawlResult(
            domain=domain,
            ok=ok,
            status_code=resp.status_code,
            final_url=str(resp.url),
            title=title,
            error=None if ok else f"HTTP {resp.status_code}",
            technologies=detect_technologies(html, resp.headers, dict(resp.cookies), signatures) if ok else {},
        )
    return CrawlResult(domain=domain, ok=False, error=last_err)


async def persist_result(pool, result: CrawlResult) -> dict:
    """Store the scan; diff technologies only when the fetch succeeded."""
    async with pool.connection() as conn:
        company_id = await resolve_company(conn, domain=result.domain)
        await conn.execute(
            """
            INSERT INTO web_scans (company_id, domain, ok, status_code, final_url, title, error)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            """,
            (company_id, result.domain, result.ok, result.status_code, result.final_url, result.title, result.error),
        )
        added = removed = 0
        if result.ok:
            observed = {("technology", t): v for t, v in result.technologies.items()}
            diff = await sync_state(conn, company_id, "web", result.domain, observed)
            added, removed = len(diff.added), len(diff.removed)
    return {
        "domain": result.domain,
        "company_id": company_id,
        "ok": result.ok,
        "added": added,
        "removed": removed,
        "error": result.error,
    }


def read_domains(path: Path) -> list[str]:
    out: list[str] = []
    for line in path.read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            try:
                out.append(normalize_domain(line))
            except ValueError:
                continue
    return list(dict.fromkeys(out))


async def crawl_all(
    pool,
    domains: list[str],
    concurrency: int = 20,
    timeout: float = 15.0,
    transport: httpx.AsyncBaseTransport | None = None,  # injectable for tests
) -> list[dict]:
    signatures = load_signatures()
    sem = asyncio.Semaphore(concurrency)
    limits = httpx.Limits(max_connections=concurrency * 2)
    async with httpx.AsyncClient(
        follow_redirects=True,
        timeout=timeout,
        limits=limits,
        transport=transport,
        headers={"User-Agent": USER_AGENT, "Accept": "text/html,*/*;q=0.8"},
    ) as client:

        async def one(d: str) -> dict:
            async with sem:
                res = await crawl_domain(client, d, signatures)
            return await persist_result(pool, res)

        return await asyncio.gather(*(one(d) for d in domains))
