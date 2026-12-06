"""CLI commands via typer's CliRunner, against the test database."""

import json

from test_apk_scanner import make_apk
from typer.testing import CliRunner

import cli

runner = CliRunner()


def invoke(*args):
    r = runner.invoke(cli.app, list(args))
    assert r.exit_code == 0, r.output + repr(r.exception)
    return r


def test_help_lists_commands():
    out = invoke("--help").output
    for cmd in ("init-db", "crawl", "scan-apks", "export-changes", "serve"):
        assert cmd in out


def test_init_db_is_idempotent(db):
    assert "schema applied" in invoke("init-db").output
    assert "schema applied" in invoke("init-db").output


def test_crawl_reports_summary_and_failures(db, tmp_path, monkeypatch):
    async def fake_crawl_all(pool, domains, concurrency):
        assert domains == ["acme.com", "down.com"]
        return [
            {"domain": "acme.com", "ok": True, "added": 3, "removed": 1, "error": None},
            {"domain": "down.com", "ok": False, "added": 0, "removed": 0, "error": "timeout"},
        ]

    monkeypatch.setattr("ingest.web_crawler.crawl_all", fake_crawl_all)
    f = tmp_path / "d.txt"
    f.write_text("acme.com\ndown.com\n")
    r = invoke("crawl", "--domains", str(f))
    assert "1/2 fetched | +3 -1" in r.output
    assert "failed down.com: timeout" in r.output


def test_scan_apks_and_export(db, tmp_path):
    apk = make_apk(tmp_path, dex_classes=["okhttp3/A"])
    apk.with_suffix(".meta.json").write_text(json.dumps({"name": "Example", "website": "example.com"}))
    (tmp_path / "broken.apk").write_bytes(b"nope")

    r = invoke("scan-apks", str(tmp_path))
    assert "com.example.app: 1 SDKs" in r.output
    assert "skip broken.apk" in r.output

    out = tmp_path / "changes.jsonl"
    invoke("export-changes", "--hours", "1", "--source", "mobile", "--out", str(out))
    rows = [json.loads(l) for l in out.read_text().splitlines()]
    assert rows and all(r["source"] == "mobile" for r in rows)
    assert ("sdk", "OkHttp") in {(r["entity_type"], r["entity"]) for r in rows}

    stdout = invoke("export-changes", "--since", "2000-01-01T00:00:00").output
    assert stdout.count("\n") == len(rows)


def test_crawl_every_repeats_until_interrupted(db, tmp_path, monkeypatch):
    runs = []

    async def fake_crawl_all(pool, domains, concurrency):
        runs.append(domains)
        if len(runs) == 2:
            raise RuntimeError("db restarting")  # a failed run is logged, the loop keeps going
        return [{"domain": d, "ok": True, "added": 0, "removed": 0, "error": None} for d in domains]

    sleeps = []

    def fake_sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 3:
            raise KeyboardInterrupt

    monkeypatch.setattr("ingest.web_crawler.crawl_all", fake_crawl_all)
    monkeypatch.setattr("cli.time.sleep", fake_sleep)
    f = tmp_path / "d.txt"
    f.write_text("acme.com\n")
    out = invoke("crawl", "--domains", str(f), "--every", "0.5").output
    assert len(runs) == 3 and sleeps == [30.0, 30.0, 30.0]
    assert "crawl failed: RuntimeError" in out and "stopped" in out
