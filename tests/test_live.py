"""Live tests: real websites and real F-Droid APKs. Opt-in, they need internet:

    pytest -m live

These catch what fakes can't: real HTML, real headers, real binary manifests from aapt2/R8 builds.
"""

import asyncio
import hashlib

import httpx
import pytest

from ingest.apk_scanner import scan_apk
from ingest.web_crawler import USER_AGENT, crawl_all, crawl_domain, load_signatures

pytestmark = pytest.mark.live


def pick_version(app, versions):
    from test_fetch_fdroid import load_script

    return load_script().pick_version(app, versions)


SIGS = load_signatures()


def crawl(domain):
    async def main():
        async with httpx.AsyncClient(follow_redirects=True, timeout=20, headers={"User-Agent": USER_AGENT}) as c:
            return await crawl_domain(c, domain, SIGS)

    r = asyncio.run(main())
    if not r.ok:
        pytest.skip(f"{domain} unreachable from here: {r.error}")
    return r


def test_live_wordpress_org_runs_wordpress():
    r = crawl("wordpress.org")
    assert "WordPress" in r.technologies
    assert r.final_url.startswith("https://")


def test_live_github_detected_with_title():
    r = crawl("github.com")
    assert "GitHub" in (r.title or "")
    assert r.status_code == 200


def test_live_cloudflare_served_site():
    r = crawl("cloudflare.com")
    assert "Cloudflare" in r.technologies


def test_live_recrawl_produces_no_spurious_changes(run_db):
    """Two back-to-back crawls of real sites must not flap (stable detection = trustworthy deltas)."""
    domains = ["wordpress.org", "python.org", "github.com"]
    first = run_db(lambda pool: crawl_all(pool, domains, concurrency=3))
    second = run_db(lambda pool: crawl_all(pool, domains, concurrency=3))
    ok = [d for d, a, b in zip(domains, first, second, strict=True) if a["ok"] and b["ok"]]
    if not ok:
        pytest.skip("no site reachable")
    assert sum(r["added"] for r in first if r["domain"] in ok) > 0
    for r in second:
        if r["domain"] in ok:
            assert (r["added"], r["removed"]) == (0, 0), r


@pytest.fixture(scope="module")
def real_apk(tmp_path_factory):
    """Download F-Droid's own client APK (verified against the repo index hash)."""
    with httpx.Client(follow_redirects=True, timeout=120, headers={"User-Agent": USER_AGENT}) as c:
        try:
            index = c.get("https://f-droid.org/repo/index-v1.json").json()
        except httpx.HTTPError as e:
            pytest.skip(f"F-Droid unreachable: {e}")
        app = next(a for a in index["apps"] if a["packageName"] == "org.fdroid.fdroid")
        v = pick_version(app, index["packages"]["org.fdroid.fdroid"])
        data = c.get(f"https://f-droid.org/repo/{v['apkName']}").content
    assert hashlib.sha256(data).hexdigest() == v["hash"]
    path = tmp_path_factory.mktemp("apk") / v["apkName"]
    path.write_bytes(data)
    return path, v


def test_live_real_apk_manifest_parses(real_apk):
    path, v = real_apk
    s = scan_apk(path)
    m = s.manifest
    assert m.package == "org.fdroid.fdroid"
    assert m.version_code == int(v["versionCode"]) and m.version_name == v["versionName"]
    assert m.min_sdk and m.target_sdk and m.target_sdk >= m.min_sdk
    assert "android.permission.INTERNET" in m.permissions
    assert m.components, "real apps declare activities/services"
    assert s.class_count > 100


def test_live_real_apk_sdks(real_apk):
    s = scan_apk(real_apk[0])
    # F-Droid's client is a modern AndroidX/Kotlin app and ships no trackers.
    assert not {"Firebase Analytics", "Google Mobile Ads", "Facebook SDK", "AppsFlyer"} & set(s.sdks)
    assert s.sdks, "expected at least one library (e.g. Kotlin Coroutines, OkHttp, Room)"
