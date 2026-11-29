"""APK scanner tests run against a synthetic APK built in-memory (binary AXML + fake dex)."""

import struct
import zipfile

import pytest

from ingest.apk_scanner import ApkError, load_signatures, observed_state, parse_manifest, scan_apk
from ingest.web_crawler import detect_technologies
from ingest.web_crawler import load_signatures as load_web_signatures


# ---- minimal AXML encoder (mirror of what aapt emits, UTF-16 string pool) -----------------
def build_axml(package, version_code, version_name, min_sdk, permissions, components):
    strings: list[str] = []

    def sid(s):
        if s not in strings:
            strings.append(s)
        return strings.index(s)

    def start(tag, attrs):
        # attrs: (name, kind, value) kind in {"s","i"}
        body = b""
        for name, kind, val in attrs:
            if kind == "s":
                body += struct.pack("<iiiHBBI", -1, sid(name), sid(val), 8, 0, 0x03, sid(val))
            else:
                body += struct.pack("<iiiHBBI", -1, sid(name), -1, 8, 0, 0x10, val)
        head = struct.pack("<HHIII", 0x0102, 16, 36 + len(body), 1, 0xFFFFFFFF)
        ext = struct.pack("<iiHHHHHH", -1, sid(tag), 20, 20, len(attrs), 0, 0, 0)
        return head + ext + body

    def end(tag):
        return struct.pack("<HHIIIiI", 0x0103, 16, 24, 1, 0xFFFFFFFF, -1, sid(tag))[:24]

    nodes = start(
        "manifest", [("package", "s", package), ("versionCode", "i", version_code), ("versionName", "s", version_name)]
    )
    nodes += start("uses-sdk", [("minSdkVersion", "i", min_sdk)]) + end("uses-sdk")
    for p in permissions:
        nodes += start("uses-permission", [("name", "s", p)]) + end("uses-permission")
    nodes += start("application", [])
    for c in components:
        nodes += start("activity", [("name", "s", c)]) + end("activity")
    nodes += end("application") + end("manifest")

    pool_strs = b""
    offsets = []
    for s in strings:
        offsets.append(len(pool_strs))
        pool_strs += struct.pack("<H", len(s)) + s.encode("utf-16-le") + b"\x00\x00"
    pool_strs += b"\x00" * (-len(pool_strs) % 4)
    strings_start = 28 + 4 * len(strings)
    pool = struct.pack("<HHIIIIII", 0x0001, 28, strings_start + len(pool_strs), len(strings), 0, 0, strings_start, 0)
    pool += struct.pack(f"<{len(offsets)}I", *offsets) + pool_strs
    body = pool + nodes
    return struct.pack("<HHI", 0x0003, 8, 8 + len(body)) + body


def make_apk(
    tmp_path,
    *,
    dex_classes,
    libs=(),
    version_code=42,
    permissions=("android.permission.INTERNET",),
    components=("com.example.app.MainActivity",),
):
    p = tmp_path / "app.apk"
    dex = b"dex\n035\x00" + b"\x00".join(f"L{c};".encode() for c in dex_classes)
    with zipfile.ZipFile(p, "w") as z:
        z.writestr(
            "AndroidManifest.xml", build_axml("com.example.app", version_code, "1.2.3", 21, permissions, components)
        )
        z.writestr("classes.dex", dex)
        for lib in libs:
            z.writestr(f"lib/arm64-v8a/{lib}", b"\x7fELF")
    return p


def test_parse_manifest_fields(tmp_path):
    apk = make_apk(tmp_path, dex_classes=[], permissions=("android.permission.INTERNET", "android.permission.CAMERA"))
    with zipfile.ZipFile(apk) as z:
        m = parse_manifest(z.read("AndroidManifest.xml"))
    assert m.package == "com.example.app"
    assert m.version_name == "1.2.3" and m.version_code == 42
    assert m.min_sdk == 21
    assert m.permissions == ["android.permission.INTERNET", "android.permission.CAMERA"]
    assert m.components == ["com.example.app.MainActivity"]


def test_scan_detects_sdks_from_dex_and_libs(tmp_path):
    apk = make_apk(
        tmp_path,
        dex_classes=["com/google/firebase/analytics/FirebaseAnalytics", "okhttp3/OkHttpClient", "com/example/app/Main"],
        libs=["libflutter.so", "libopencv_java4.so"],
    )
    scan = scan_apk(apk)
    assert {"Firebase Analytics", "OkHttp", "Flutter", "OpenCV"} <= set(scan.sdks)
    assert "Sentry" not in scan.sdks
    assert scan.native_libs == ["lib/arm64-v8a/libflutter.so", "lib/arm64-v8a/libopencv_java4.so"]
    assert len(scan.sha256) == 64
    assert any(
        e.startswith("package:com.google.firebase.analytics") for e in scan.sdks["Firebase Analytics"]["evidence"]
    )


def test_prefix_matching_respects_boundaries(tmp_path):
    # 'io/sentryfake' must not match the 'io/sentry' signature.
    scan = scan_apk(make_apk(tmp_path, dex_classes=["io/sentryfake/Thing"]))
    assert "Sentry" not in scan.sdks


def test_component_names_count_as_evidence(tmp_path):
    scan = scan_apk(make_apk(tmp_path, dex_classes=[], components=("com.onesignal.NotificationOpenedActivity",)))
    assert "OneSignal" in scan.sdks


def test_observed_state_flattens(tmp_path):
    scan = scan_apk(make_apk(tmp_path, dex_classes=["okhttp3/OkHttpClient"]))
    obs = observed_state(scan)
    assert ("sdk", "OkHttp") in obs
    assert ("permission", "android.permission.INTERNET") in obs
    assert ("version", "1.2.3 (42)") in obs


def test_version_bump_shows_up_as_diff(tmp_path):
    from db.diff_engine import diff_states

    a = observed_state(scan_apk(make_apk(tmp_path, dex_classes=["okhttp3/A"], version_code=1)))
    b = observed_state(scan_apk(make_apk(tmp_path, dex_classes=["okhttp3/A", "io/sentry/S"], version_code=2)))
    d = diff_states(a.keys(), b.keys())
    assert ("sdk", "Sentry") in d.added
    assert ("version", "1.2.3 (2)") in d.added and ("version", "1.2.3 (1)") in d.removed


def test_rejects_non_apk(tmp_path):
    bad = tmp_path / "x.apk"
    bad.write_bytes(b"not a zip")
    with pytest.raises(ApkError):
        scan_apk(bad)
    empty = tmp_path / "y.apk"
    with zipfile.ZipFile(empty, "w") as z:
        z.writestr("hello.txt", "x")
    with pytest.raises(ApkError):
        scan_apk(empty)


def test_signature_files_are_valid():
    assert len(load_signatures()) > 20
    assert len(load_web_signatures()) > 20


def test_web_detection():
    html = (
        '<html><head><meta name="generator" content="WordPress 6.4">'
        '<script src="https://cdn.segment.com/analytics.js/v1/x/analytics.min.js"></script></head>'
        '<body><link href="/wp-content/themes/a.css"></body></html>'
    )
    found = detect_technologies(html, {"Server": "nginx/1.25", "CF-Ray": "abc"}, {"_ga": "1"}, load_web_signatures())
    assert {"WordPress", "Segment", "nginx", "Cloudflare", "Google Analytics"} <= set(found)
    assert "Shopify" not in found
