"""Crawler network behaviour, using httpx.MockTransport (no real network)."""

import asyncio

import httpx

from ingest.web_crawler import crawl_all, crawl_domain, load_signatures, read_domains

SIGS = load_signatures()
PAGE = (
    '<html><head><title> Acme Home </title><script src="https://js.stripe.com/v3/"></script></head><body></body></html>'
)


def run(handler, domain="acme.com"):
    async def main():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True) as c:
            return await crawl_domain(c, domain, SIGS)

    return asyncio.run(main())


def test_success_detects_tech_and_title():
    r = run(lambda req: httpx.Response(200, html=PAGE, headers={"server": "cloudflare"}))
    assert r.ok and r.status_code == 200 and r.title == "Acme Home"
    assert {"Stripe", "Cloudflare"} <= set(r.technologies)


def test_falls_back_to_http():
    def handler(req):
        if req.url.scheme == "https":
            raise httpx.ConnectError("tls failed", request=req)
        return httpx.Response(200, html=PAGE)

    r = run(handler)
    assert r.ok and r.final_url.startswith("http://")


def test_follows_redirects():
    def handler(req):
        if req.url.host == "acme.com":
            return httpx.Response(301, headers={"location": "https://www.acme.com/home"})
        return httpx.Response(200, html=PAGE)

    r = run(handler)
    assert r.ok and r.final_url == "https://www.acme.com/home"


def test_error_status_is_not_ok_and_has_no_techs():
    r = run(lambda req: httpx.Response(403, html=PAGE, headers={"server": "cloudflare"}))
    assert not r.ok and r.status_code == 403 and r.error == "HTTP 403" and r.technologies == {}


def test_unreachable():
    def handler(req):
        raise httpx.ConnectTimeout("slow", request=req)

    r = run(handler)
    assert not r.ok and r.status_code is None and "ConnectTimeout" in r.error


def test_read_domains_normalises_and_dedupes(tmp_path):
    f = tmp_path / "d.txt"
    f.write_text("# comment\nhttps://www.Acme.com/x\nacme.com\n\nblog.beta.io  # trailing\n")
    assert read_domains(f) == ["acme.com", "beta.io"]


def test_crawl_all_end_to_end(run_db):
    transport = httpx.MockTransport(lambda req: httpx.Response(200, html=PAGE))
    results = run_db(lambda pool: crawl_all(pool, ["acme.com", "beta.io"], concurrency=2, transport=transport))
    assert [r["ok"] for r in results] == [True, True]
    assert all(r["added"] >= 1 for r in results)
