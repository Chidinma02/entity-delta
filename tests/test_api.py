"""HTTP API tests against the test database."""

import json
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from test_apk_scanner import make_apk

from ingest.apk_scanner import persist_scan, scan_apk
from ingest.web_crawler import CrawlResult, persist_result


@pytest.fixture
def client(run_db, tmp_path):
    scan = scan_apk(make_apk(tmp_path, dex_classes=["io/sentry/S"]))

    async def seed(pool):
        t = lambda *n: {x: {"category": "CDN" if x == "Cloudflare" else "c", "evidence": ["e"]} for x in n}
        await persist_result(
            pool, CrawlResult("acme.com", True, 200, "https://acme.com/", "Acme", None, t("Cloudflare", "React"))
        )
        await persist_result(pool, CrawlResult("beta.io", True, 200, "https://beta.io/", "Beta", None, t("Cloudflare")))
        await persist_scan(pool, scan, {"website": "acme.com"})

    run_db(seed)

    from api.main import app

    with TestClient(app) as c:  # lifespan reads DATABASE_URL, set by the `db` fixture
        yield c


def test_health(client):
    assert client.get("/health").json() == {"ok": True}


def test_lookup_by_domain_and_package(client):
    a = client.get("/companies/lookup", params={"domain": "https://www.ACME.com/about"}).json()
    b = client.get("/companies/lookup", params={"package": "com.example.app"}).json()
    assert a["id"] == b["id"] and a["primary_domain"] == "acme.com"
    entities = {(s["source"], s["entity"]) for s in a["current"]}
    assert ("web", "React") in entities and ("mobile", "Sentry") in entities


def test_lookup_errors(client):
    assert client.get("/companies/lookup").status_code == 422
    assert client.get("/companies/lookup", params={"domain": "nobody.com"}).status_code == 404
    assert client.get("/companies/999999").status_code == 404


def test_search_matches_part_of_domain_or_package(client):
    acme = client.get("/companies/lookup", params={"domain": "acme.com"}).json()["id"]
    hits = client.get("/companies/search", params={"q": "ACM"}).json()
    assert hits[0] == {"company_id": acme, "canonical_name": "acme.com", "kind": "domain", "value": "acme.com"}
    by_pkg = client.get("/companies/search", params={"q": "example.app"}).json()
    assert [(h["kind"], h["company_id"]) for h in by_pkg] == [("android_package", acme)]
    assert client.get("/companies/search", params={"q": "%"}).json() == []  # LIKE wildcards are literal
    assert client.get("/companies/search", params={"q": ""}).status_code == 422


def test_list_companies(client):
    rows = client.get("/companies").json()
    assert [r["domain"] for r in rows] == ["acme.com", "beta.io"]  # most facts first
    acme = rows[0]
    assert acme["name"] == "acme.com" and acme["fact_count"] >= 3 and acme["last_crawled_at"]
    assert set(acme) == {"id", "name", "domain", "fact_count", "sources", "last_crawled_at", "crawl_error"}
    assert acme["sources"] == ["web", "mobile"] and rows[1]["sources"] == ["web"]
    assert [r["domain"] for r in client.get("/companies", params={"q": "example.app"}).json()] == ["acme.com"]
    assert [r["domain"] for r in client.get("/companies", params={"q": "BET"}).json()] == ["beta.io"]
    assert client.get("/companies", params={"q": "%"}).json() == []
    assert acme["crawl_error"] is None


def test_list_companies_says_why_a_crawl_failed(client, run_db):
    async def blocked(pool):
        await persist_result(pool, CrawlResult("walled.com", False, 403, error="HTTP 403"))
        await persist_result(pool, CrawlResult("beta.io", False, None, error="ConnectTimeout: "))

    run_db(blocked)
    rows = {r["domain"]: r for r in client.get("/companies").json()}
    assert rows["walled.com"]["crawl_error"] == "HTTP 403" and rows["walled.com"]["last_crawled_at"] is None
    # beta.io worked before, so it keeps its last good crawl and reports the newest failure
    assert rows["beta.io"]["crawl_error"] == "ConnectTimeout: " and rows["beta.io"]["last_crawled_at"]
    assert rows["acme.com"]["crawl_error"] is None


def test_get_company_and_its_changes(client):
    cid = client.get("/companies/lookup", params={"domain": "acme.com"}).json()["id"]
    c = client.get(f"/companies/{cid}").json()
    assert {"kind": "domain", "value": "acme.com"} in c["identifiers"]
    changes = client.get(f"/companies/{cid}/changes").json()
    assert changes and all(ch["company_id"] == cid for ch in changes)


def test_changes_filters(client):
    since = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    allc = client.get("/changes", params={"since": since}).json()
    web = client.get("/changes", params={"since": since, "source": "web"}).json()
    assert len(web) == 3 and len(allc) > len(web)
    assert all(c["change_type"] == "added" for c in allc)
    assert client.get("/changes", params={"source": "bogus"}).status_code == 422


def test_hourly_update_file(client):
    hour = datetime.now(UTC).replace(minute=0, second=0, microsecond=0).isoformat()
    r = client.get("/updates/hourly", params={"hour": hour})
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/x-ndjson")
    assert "attachment" in r.headers["content-disposition"]
    lines = [json.loads(l) for l in r.text.splitlines()]
    assert lines and {"entity", "change_type", "detected_at"} <= set(lines[0])
    empty = client.get("/updates/hourly", params={"hour": "2000-01-01T00:00:00Z"})
    assert empty.text == ""


def test_reverse_lookup(client):
    rows = client.get("/entities/technology/Cloudflare/companies").json()
    assert sorted(r["primary_domain"] for r in rows) == ["acme.com", "beta.io"]
    assert client.get("/entities/sdk/Sentry/companies").json()[0]["subject"] == "com.example.app"
    assert client.get("/entities/technology/Nope/companies").json() == []


def test_index_page_and_docs(client):
    r = client.get("/")
    assert r.status_code == 200 and "text/html" in r.headers["content-type"]
    assert all(u in r.text for u in ("/companies/lookup", "/changes/recent", "/stats", "/entities/top"))
    assert client.get("/docs").status_code == 200


def test_recent_changes_newest_first(client):
    rows = client.get("/changes/recent?limit=3").json()
    assert len(rows) == 3
    assert [r["id"] for r in rows] == sorted((r["id"] for r in rows), reverse=True)


def test_recent_changes_after_id_polls_only_newer(client):
    newest = client.get("/changes/recent?limit=5").json()
    cursor = newest[2]["id"]
    newer = client.get(f"/changes/recent?after_id={cursor}").json()
    assert [r["id"] for r in newer] == [r["id"] for r in newest[:2]]
    assert client.get(f"/changes/recent?after_id={newest[0]['id']}").json() == []


def test_recent_changes_before_id_pages_back_through_everything(client):
    everything = [r["id"] for r in client.get("/changes/recent?limit=500").json()]
    seen, cursor = [], None
    while True:
        page = client.get("/changes/recent", params={"limit": 2, **({"before_id": cursor} if cursor else {})}).json()
        if not page:
            break
        seen += [r["id"] for r in page]
        cursor = page[-1]["id"]
    assert seen == everything and len(everything) > 2  # every change once, newest first, no gaps


def test_recent_changes_filtered_by_entity(client):
    rows = client.get("/changes/recent", params={"entity": "Cloudflare"}).json()
    assert {r["canonical_name"] for r in rows} == {"acme.com", "beta.io"}
    assert all(r["entity"] == "Cloudflare" for r in rows)


def test_stats(client):
    s = client.get("/stats").json()
    assert s["companies"] == 2  # acme.com (web + app) and beta.io
    assert s["websites"] == 2 and s["apps"] == 1
    assert s["web_facts"] == 3 and s["mobile_facts"] > 0
    assert s["active_facts"] == s["web_facts"] + s["mobile_facts"]
    assert s["changes_total"] == s["changes_24h"] > 0
    assert s["last_change_id"] == client.get("/changes/recent?limit=1").json()[0]["id"]


def test_top_entities(client):
    rows = client.get("/entities/top?source=web&entity_type=technology").json()
    assert rows[0] == {"entity_type": "technology", "entity": "Cloudflare", "category": "CDN", "companies": 2}
    assert {"entity": "React", "companies": 1}.items() <= rows[1].items()


def test_openapi_documents_every_endpoint(client):
    spec = client.get("/openapi.json").json()
    for path, ops in spec["paths"].items():
        for op in ops.values():
            assert op.get("tags"), f"{path} has no tag"
            assert op.get("summary"), f"{path} has no summary"
