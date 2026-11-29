"""F-Droid download script, with the network replaced by httpx.MockTransport."""

import hashlib
import importlib.util
import json
import sys
from pathlib import Path

import httpx
import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "fetch_fdroid_apks.py"
GOOD, BAD = b"good-apk-bytes", b"tampered"


def load_script():
    spec = importlib.util.spec_from_file_location("fetch_fdroid_apks", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def fdroid(monkeypatch):
    sha = lambda b: hashlib.sha256(b).hexdigest()
    index = {
        "apps": [
            {"packageName": "a.good", "name": "Good", "webSite": "https://good.org", "suggestedVersionCode": 2},
            {"packageName": "b.badhash", "name": "Bad"},
            {"packageName": "c.huge", "name": "Huge"},
            {"packageName": "d.noversions", "name": "None"},
            {"packageName": "e.second", "name": "Second"},
        ],
        "packages": {
            "a.good": [
                {"versionCode": 1, "versionName": "1", "apkName": "a_1.apk", "hashType": "sha256", "hash": "x"},
                {"versionCode": 2, "versionName": "2", "apkName": "a_2.apk", "hashType": "sha256", "hash": sha(GOOD)},
            ],
            "b.badhash": [
                {"versionCode": 1, "versionName": "1", "apkName": "b.apk", "hashType": "sha256", "hash": sha(GOOD)}
            ],
            "c.huge": [{"versionCode": 1, "versionName": "1", "apkName": "c.apk", "size": 999e6}],
            "e.second": [
                {"versionCode": 1, "versionName": "1", "apkName": "e.apk", "hashType": "sha256", "hash": sha(GOOD)}
            ],
        },
    }
    requested = []

    def handler(req):
        requested.append(req.url.path)
        if req.url.path.endswith("index-v1.json"):
            return httpx.Response(200, json=index)
        return httpx.Response(200, content=BAD if req.url.path.endswith("b.apk") else GOOD)

    real = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    return requested


def run(monkeypatch, *args):
    monkeypatch.setattr(sys, "argv", ["fetch_fdroid_apks.py", *args])
    return load_script().main()


def test_downloads_verifies_and_writes_meta(fdroid, tmp_path, monkeypatch):
    assert run(monkeypatch, "--limit", "5", "--out", str(tmp_path)) == 0
    assert sorted(p.name for p in tmp_path.glob("*.apk")) == ["a_2.apk", "e.apk"]  # suggested version picked
    assert not (tmp_path / "b.apk").exists()  # hash mismatch rejected
    assert "/repo/c.apk" not in fdroid  # oversize skipped before download
    meta = json.loads((tmp_path / "a_2.meta.json").read_text())
    assert meta == {"package": "a.good", "name": "Good", "website": "https://good.org"}


def test_pick_version_handles_str_and_int_codes():
    pick = load_script().pick_version
    vs = [{"versionCode": "3"}, {"versionCode": 5}, {"versionCode": "4"}]
    assert pick({"suggestedVersionCode": 3}, vs) == {"versionCode": "3"}
    assert pick({"suggestedVersionCode": "4"}, vs) == {"versionCode": "4"}
    assert pick({}, vs) == {"versionCode": 5}  # no suggestion -> newest


def test_respects_limit_and_skips_existing(fdroid, tmp_path, monkeypatch):
    (tmp_path / "a_2.apk").write_bytes(GOOD)
    run(monkeypatch, "--limit", "1", "--out", str(tmp_path))
    assert "/repo/a_2.apk" not in fdroid  # already on disk
    assert not (tmp_path / "e.apk").exists()  # limit reached
