"""Static APK analysis. Nothing is executed or installed: the APK is only read as a zip.

Extracts from each APK:
  * AndroidManifest.xml (binary AXML, decoded with pyaxmlparser): package, version, SDK levels, permissions, components
  * classes*.dex: class descriptors (`Lcom/foo/Bar;`) found in the raw bytes
  * lib/<abi>/*.so: bundled native library names
and matches them against signatures/mobile_sdks.json.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import logging
import re
import zipfile
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pyaxmlparser.axmlprinter import AXMLPrinter

SIGNATURES_PATH = Path(__file__).resolve().parent.parent / "signatures" / "mobile_sdks.json"

MAX_MANIFEST = 20 * 1024 * 1024
MAX_DEX = 100 * 1024 * 1024  # per dex file; guards against zip bombs

_ANDROID_NS = "{http://schemas.android.com/apk/res/android}"

_DEX_CLASS_RE = re.compile(rb"L((?:[A-Za-z_$][\w$]*/)+[A-Za-z_$][\w$]*);")
_COMPONENT_TAGS = {"activity", "activity-alias", "service", "receiver", "provider"}


class ApkError(Exception):
    pass


@dataclass
class Manifest:
    package: str | None = None
    version_name: str | None = None
    version_code: int | None = None
    min_sdk: int | None = None
    target_sdk: int | None = None
    permissions: list[str] = field(default_factory=list)
    components: list[str] = field(default_factory=list)


@dataclass
class ApkScan:
    path: str
    sha256: str
    manifest: Manifest
    class_count: int
    native_libs: list[str]
    sdks: dict[str, dict]


# ---------------------------------------------------------------- manifest

# pyaxmlparser logs every quirk it meets in a manifest; we only care whether it parsed.
logging.getLogger("pyaxmlparser").setLevel(logging.CRITICAL)


def _int(v: str | None) -> int | None:
    """Manifest numbers arrive as text; SDK levels can also be codenames like "S"."""
    try:
        return int(v, 0) if v is not None else None
    except ValueError:
        return None


def parse_manifest(data: bytes) -> Manifest:
    """Parse a binary AndroidManifest.xml."""
    try:
        axml = AXMLPrinter(data)
        root = axml.get_xml_obj() if axml.is_valid() else None
    except Exception as e:  # the library raises assorted errors on corrupt input
        raise ApkError(f"unreadable binary manifest: {e}") from e
    if root is None or root.tag != "manifest":
        raise ApkError("not a binary AXML manifest")

    def attr(el, name: str) -> str | None:
        # Real APKs put attributes in the android: namespace; "package" never is.
        return el.get(_ANDROID_NS + name, el.get(name))

    m = Manifest(
        package=root.get("package"),
        version_name=attr(root, "versionName"),
        version_code=_int(attr(root, "versionCode")),
    )
    for sdk in root.iter("uses-sdk"):
        m.min_sdk = _int(attr(sdk, "minSdkVersion"))
        m.target_sdk = _int(attr(sdk, "targetSdkVersion"))
    for el in root.iter("uses-permission", "uses-permission-sdk-23"):
        name = attr(el, "name")
        if name and name not in m.permissions:
            m.permissions.append(name)
    for el in root.iter(*_COMPONENT_TAGS):
        name = attr(el, "name")
        if name:
            m.components.append(m.package + name if name.startswith(".") and m.package else name)
    return m


# ---------------------------------------------------------------- DEX / libs


def dex_class_paths(dex: bytes) -> set[str]:
    """Class paths like 'com/foo/Bar' from the type descriptors present in a dex file."""
    return {m.group(1).decode("ascii") for m in _DEX_CLASS_RE.finditer(dex)}


def _prefix_index(class_paths: set[str]) -> set[str]:
    """Every directory prefix and class path, so 'com/foo' can be matched in O(1)."""
    idx: set[str] = set()
    for c in class_paths:
        idx.add(c)
        idx.add(c.split("$", 1)[0])
        parts = c.split("/")
        for i in range(1, len(parts)):
            idx.add("/".join(parts[:i]))
    return idx


def load_signatures(path: Path = SIGNATURES_PATH) -> dict[str, dict]:
    return json.loads(path.read_text())["sdks"]


def match_sdks(
    class_paths: set[str],
    native_libs: list[str],
    signatures: Mapping[str, Mapping[str, Any]],
) -> dict[str, dict]:
    idx = _prefix_index(class_paths)
    lib_names = {Path(l).name for l in native_libs}
    found: dict[str, dict] = {}
    for sdk, sig in signatures.items():
        evidence: list[str] = []
        for pref in sig.get("packages", []):
            if pref in idx:
                evidence.append(f"package:{pref.replace('/', '.')}")
        for pat in sig.get("libs", []):
            evidence += [f"lib:{n}" for n in sorted(lib_names) if fnmatch.fnmatch(n, pat)]
        if evidence:
            found[sdk] = {"category": sig.get("category"), "evidence": evidence[:5]}
    return found


# ---------------------------------------------------------------- top level


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _read_member(zf: zipfile.ZipFile, info: zipfile.ZipInfo, limit: int) -> bytes:
    if info.file_size > limit:
        raise ApkError(f"{info.filename} too large ({info.file_size} bytes)")
    with zf.open(info) as f:
        data = f.read(limit + 1)
    if len(data) > limit:
        raise ApkError(f"{info.filename} exceeds {limit} bytes")
    return data


def scan_apk(path: str | Path, signatures: Mapping[str, Mapping[str, Any]] | None = None) -> ApkScan:
    path = Path(path)
    signatures = signatures if signatures is not None else load_signatures()
    try:
        zf = zipfile.ZipFile(path)
    except zipfile.BadZipFile as e:
        raise ApkError(f"{path.name}: not a valid zip/APK") from e
    with zf:
        names = {i.filename: i for i in zf.infolist()}
        if "AndroidManifest.xml" not in names:
            raise ApkError(f"{path.name}: no AndroidManifest.xml")
        manifest = parse_manifest(_read_member(zf, names["AndroidManifest.xml"], MAX_MANIFEST))

        class_paths: set[str] = set()
        for n, info in names.items():
            if re.fullmatch(r"classes\d*\.dex", n):
                class_paths |= dex_class_paths(_read_member(zf, info, MAX_DEX))
        # Manifest components count as evidence too (survives partial obfuscation).
        class_paths |= {c.replace(".", "/") for c in manifest.components}

        native_libs = sorted(n for n in names if re.fullmatch(r"lib/[^/]+/[^/]+\.so", n))

    return ApkScan(
        path=str(path),
        sha256=sha256_file(path),
        manifest=manifest,
        class_count=len(class_paths),
        native_libs=native_libs,
        sdks=match_sdks(class_paths, native_libs, signatures),
    )


def observed_state(scan: ApkScan) -> dict[tuple[str, str], dict]:
    """Flatten a scan into the (entity_type, entity) facts the diff engine tracks."""
    obs: dict[tuple[str, str], dict] = {}
    for sdk, v in scan.sdks.items():
        obs[("sdk", sdk)] = v
    for p in scan.manifest.permissions:
        obs[("permission", p)] = {"category": "permission", "evidence": []}
    m = scan.manifest
    if m.version_name or m.version_code is not None:
        obs[("version", f"{m.version_name or '?'} ({m.version_code})")] = {
            "category": "version",
            "evidence": [f"sha256:{scan.sha256[:16]}"],
        }
    return obs


async def persist_scan(pool, scan: ApkScan, meta: Mapping[str, Any] | None = None) -> dict:
    from db.diff_engine import sync_state
    from db.resolver import resolve_company, website_domain

    meta = meta or {}
    m = scan.manifest
    if not m.package:
        raise ApkError(f"{scan.path}: manifest has no package name")
    async with pool.connection() as conn:
        company_id = await resolve_company(
            conn, package=m.package, domain=website_domain(meta.get("website")), name=meta.get("company") or None
        )
        await conn.execute(
            """
            INSERT INTO mobile_apps (company_id, package_name, app_name, version_name, version_code,
                                     min_sdk, target_sdk, apk_sha256, native_libs, last_scanned)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, now())
            ON CONFLICT (package_name) DO UPDATE SET
                company_id = EXCLUDED.company_id, app_name = COALESCE(EXCLUDED.app_name, mobile_apps.app_name),
                version_name = EXCLUDED.version_name, version_code = EXCLUDED.version_code,
                min_sdk = EXCLUDED.min_sdk, target_sdk = EXCLUDED.target_sdk,
                apk_sha256 = EXCLUDED.apk_sha256, native_libs = EXCLUDED.native_libs, last_scanned = now()
            """,
            (
                company_id,
                m.package,
                meta.get("name"),
                m.version_name,
                m.version_code,
                m.min_sdk,
                m.target_sdk,
                scan.sha256,
                json.dumps(scan.native_libs),
            ),
        )
        diff = await sync_state(conn, company_id, "mobile", m.package, observed_state(scan))
    return {
        "package": m.package,
        "company_id": company_id,
        "sdks": len(scan.sdks),
        "added": len(diff.added),
        "removed": len(diff.removed),
    }
