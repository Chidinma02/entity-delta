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
