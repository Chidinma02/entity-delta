"""resolver + diff_engine + persistence against a real PostgreSQL."""

from datetime import UTC, datetime, timedelta

import pytest
from test_apk_scanner import make_apk

from db.diff_engine import fetch_changes, sync_state
from db.resolver import resolve_company
from ingest.apk_scanner import persist_scan, scan_apk
from ingest.web_crawler import CrawlResult, persist_result

pytestmark = pytest.mark.usefixtures("db")


def techs(*names):
    return {n: {"category": "c", "evidence": [f"e:{n}"]} for n in names}


def ok(domain, *names):
    return CrawlResult(domain, True, 200, f"https://{domain}/", "t", None, techs(*names))


async def _q(pool, sql, params=()):
    async with pool.connection() as conn:
        cur = await conn.execute(sql, params)
        return await cur.fetchall()


# ---------------------------------------------------------------- resolver


def test_same_domain_same_company(run_db):
    async def t(pool):
        async with pool.connection() as conn:
            a = await resolve_company(conn, domain="https://www.acme.com")
            b = await resolve_company(conn, domain="blog.acme.com")
            c = await resolve_company(conn, domain="other.com")
        return a, b, c

    a, b, c = run_db(t)
    assert a == b != c


def test_package_links_to_existing_domain_company(run_db):
    async def t(pool):
        async with pool.connection() as conn:
            web = await resolve_company(conn, domain="spotify.com")
            app = await resolve_company(conn, package="com.spotify.music")
            again = await resolve_company(conn, package="com.spotify.music")
        ids = await _q(pool, "SELECT kind, value FROM company_identifiers WHERE company_id = %s ORDER BY kind", (web,))
        return web, app, again, ids

    web, app, again, ids = run_db(t)
    assert web == app == again
    assert {"kind": "android_package", "value": "com.spotify.music"} in ids


def test_explicit_domain_does_not_attach_guessed_domain(run_db):
    async def t(pool):
        async with pool.connection() as conn:
            await resolve_company(conn, package="com.example.app", domain="acme.com")
        return await _q(pool, "SELECT value FROM company_identifiers WHERE kind = 'domain'")

    assert [r["value"] for r in run_db(t)] == ["acme.com"]


def test_resolve_requires_identifier(run_db):
    async def t(pool):
        async with pool.connection() as conn:
            await resolve_company(conn)

    with pytest.raises(ValueError):
        run_db(t)


# ---------------------------------------------------------------- diff engine


def test_sync_state_lifecycle(run_db):
    async def t(pool):
        since = datetime.now(UTC) - timedelta(seconds=5)
        async with pool.connection() as conn:
            cid = await resolve_company(conn, domain="acme.com")
            obs = lambda *n: {("technology", x): {"category": "c", "evidence": []} for x in n}
            d1 = await sync_state(conn, cid, "web", "acme.com", obs("A", "B"))
            d2 = await sync_state(conn, cid, "web", "acme.com", obs("A", "B"))
            d3 = await sync_state(conn, cid, "web", "acme.com", obs("A", "C"))
            d4 = await sync_state(conn, cid, "web", "acme.com", obs("A", "B", "C"))
            events = await fetch_changes(conn, since)
        state = await _q(pool, "SELECT entity, active, removed_at IS NULL AS live FROM entity_state ORDER BY entity")
        return d1, d2, d3, d4, events, state

    d1, d2, d3, d4, events, state = run_db(t)
    assert len(d1.added) == 2 and d2.empty
    assert d3.added == (("technology", "C"),) and d3.removed == (("technology", "B"),)
    assert d4.added == (("technology", "B"),)
    assert [(e["change_type"], e["entity"]) for e in events] == [
        ("added", "A"),
        ("added", "B"),
        ("added", "C"),
        ("removed", "B"),
        ("added", "B"),
    ]
    assert all(r["active"] and r["live"] for r in state)
    assert events[3]["category"] == "c"  # removed events keep the category


def test_subjects_and_sources_are_isolated(run_db):
    async def t(pool):
        async with pool.connection() as conn:
            cid = await resolve_company(conn, domain="acme.com")
            await sync_state(conn, cid, "web", "acme.com", {("technology", "X"): {}})
            d = await sync_state(conn, cid, "mobile", "com.acme.app", {("sdk", "Y"): {}})
            d2 = await sync_state(conn, cid, "web", "shop.acme.com", {})
        return d, d2

    d, d2 = run_db(t)
    assert d.removed == () and d2.removed == ()


def test_fetch_changes_filters(run_db):
    async def t(pool):
        async with pool.connection() as conn:
            a = await resolve_company(conn, domain="a.com")
            b = await resolve_company(conn, domain="b.com")
            await sync_state(conn, a, "web", "a.com", {("technology", "X"): {}})
            await sync_state(conn, b, "mobile", "com.b.app", {("sdk", "Y"): {}})
            old = datetime.now(UTC) - timedelta(hours=1)
            future = datetime.now(UTC) + timedelta(hours=1)
            return (
                await fetch_changes(conn, old),
                await fetch_changes(conn, old, source="web"),
                await fetch_changes(conn, old, company_id=b),
                await fetch_changes(conn, future),
                await fetch_changes(conn, old, limit=1),
            )

    allc, web, comp_b, none, lim = run_db(t)
    assert len(allc) == 2 and [r["source"] for r in web] == ["web"]
    assert [r["entity"] for r in comp_b] == ["Y"] and none == [] and len(lim) == 1


# ---------------------------------------------------------------- persistence


def test_failed_crawl_is_logged_but_not_diffed(run_db):
    async def t(pool):
        await persist_result(pool, ok("acme.com", "A", "B"))
        r = await persist_result(pool, CrawlResult("acme.com", False, 503, None, None, "HTTP 503"))
        scans = await _q(pool, "SELECT ok, error FROM web_scans ORDER BY id")
        active = await _q(pool, "SELECT count(*) AS n FROM entity_state WHERE active")
        return r, scans, active

    r, scans, active = run_db(t)
    assert r["removed"] == 0 and not r["ok"]
    assert [s["ok"] for s in scans] == [True, False] and scans[1]["error"] == "HTTP 503"
    assert active[0]["n"] == 2


def test_apk_persist_and_rescan(run_db, tmp_path):
    v1 = scan_apk(make_apk(tmp_path, dex_classes=["okhttp3/A"], version_code=1))
    v2 = scan_apk(make_apk(tmp_path, dex_classes=["okhttp3/A", "io/sentry/S"], version_code=2))

    async def t(pool):
        r1 = await persist_scan(pool, v1, {"website": "https://example.com", "name": "Example"})
        r2 = await persist_scan(pool, v2, {})
        app = await _q(pool, "SELECT company_id, app_name, version_code, apk_sha256 FROM mobile_apps")
        return r1, r2, app

    r1, r2, app = run_db(t)
    assert r1["company_id"] == r2["company_id"]
    assert r2["added"] == 2 and r2["removed"] == 1  # +Sentry +version 2, -version 1
    assert len(app) == 1 and app[0]["version_code"] == 2 and app[0]["app_name"] == "Example"
    assert app[0]["apk_sha256"] == v2.sha256


def test_apps_on_shared_hosting_are_not_merged(run_db, tmp_path):
    """Regression: three unrelated F-Droid apps once merged into one 'github.io' company,
    and an app whose website was a GitHub repo merged into GitHub itself."""
    import dataclasses

    base = scan_apk(make_apk(tmp_path, dex_classes=[]))

    def app(pkg):
        return dataclasses.replace(base, manifest=dataclasses.replace(base.manifest, package=pkg))

    async def t(pool):
        gh = await persist_result(pool, ok("github.com", "React"))
        a = await persist_scan(pool, app("com.alice.clock"), {"website": "https://alice.github.io/clock"})
        b = await persist_scan(pool, app("com.bob.notes"), {"website": "https://bob.github.io"})
        c = await persist_scan(pool, app("dev.carol.verify"), {"website": "https://github.com/carol/verify"})
        return gh, a, b, c

    gh, a, b, c = run_db(t)
    ids = [gh["company_id"], a["company_id"], b["company_id"], c["company_id"]]
    assert len(set(ids)) == 4
