"""Static APK analysis. Nothing is executed or installed: the APK is only read as a zip.

Extracts from each APK:
  * AndroidManifest.xml (binary AXML, parsed here): package, version, SDK levels, permissions, components
  * classes*.dex: class descriptors (`Lcom/foo/Bar;`) found in the raw bytes
  * lib/<abi>/*.so: bundled native library names
and matches them against signatures/mobile_sdks.json.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import re
import struct
import zipfile
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

SIGNATURES_PATH = Path(__file__).resolve().parent.parent / "signatures" / "mobile_sdks.json"

MAX_MANIFEST = 20 * 1024 * 1024
MAX_DEX = 100 * 1024 * 1024  # per dex file; guards against zip bombs

# AXML chunk types
_RES_XML = 0x0003
_STRING_POOL = 0x0001
_START_ELEMENT = 0x0102
# typed value data types
_T_STRING, _T_DEC, _T_HEX, _T_BOOL = 0x03, 0x10, 0x11, 0x12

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


# ---------------------------------------------------------------- AXML parsing


def _read_string_pool(buf: bytes, start: int) -> list[str]:
    header_size = struct.unpack_from("<H", buf, start + 2)[0]
    count, _styles, flags, strings_start = struct.unpack_from("<IIII", buf, start + 8)
    utf8 = bool(flags & 0x100)
    offsets = struct.unpack_from(f"<{count}I", buf, start + header_size)
    base = start + strings_start
    out: list[str] = []
    for off in offsets:
        p = base + off
        if utf8:
            n = buf[p]
            p += 1
            if n & 0x80:
                n = ((n & 0x7F) << 8) | buf[p]
                p += 1
            blen = buf[p]
            p += 1
            if blen & 0x80:
                blen = ((blen & 0x7F) << 8) | buf[p]
                p += 1
            out.append(buf[p : p + blen].decode("utf-8", "replace"))
        else:
            n = struct.unpack_from("<H", buf, p)[0]
            p += 2
            if n & 0x8000:
                n = ((n & 0x7FFF) << 16) | struct.unpack_from("<H", buf, p)[0]
                p += 2
            out.append(buf[p : p + n * 2].decode("utf-16-le", "replace"))
    return out


def parse_manifest(data: bytes) -> Manifest:
    """Parse a binary AndroidManifest.xml."""
    if len(data) < 8 or struct.unpack_from("<H", data, 0)[0] != _RES_XML:
        raise ApkError("not a binary AXML manifest")
    strings: list[str] = []
    m = Manifest()
    pos = struct.unpack_from("<H", data, 2)[0]  # header size (8)
    total = min(struct.unpack_from("<I", data, 4)[0], len(data))

    def s(i: int) -> str | None:
        return strings[i] if 0 <= i < len(strings) else None

    while pos + 8 <= total:
        ctype, _hsize, csize = struct.unpack_from("<HHI", data, pos)
        if csize < 8:
            break
        if ctype == _STRING_POOL:
            strings = _read_string_pool(data, pos)
        elif ctype == _START_ELEMENT:
            name_idx = struct.unpack_from("<i", data, pos + 20)[0]
            attr_start, attr_size, attr_count = struct.unpack_from("<HHH", data, pos + 24)
            tag = s(name_idx)
            attrs: dict[str, Any] = {}
            for i in range(attr_count):
                a = pos + 16 + attr_start + i * attr_size
                _ns, an, raw = struct.unpack_from("<iii", data, a)
                _sz, _res, dtype, dval = struct.unpack_from("<HBBI", data, a + 12)
                if raw != -1:
                    val: Any = s(raw)
                elif dtype == _T_STRING:
                    val = s(dval)
                elif dtype == _T_DEC:
                    val = struct.unpack("<i", struct.pack("<I", dval))[0]
                elif dtype == _T_HEX:
                    val = dval
                elif dtype == _T_BOOL:
                    val = bool(dval)
                else:
                    val = dval
                if (key := s(an)) is not None:
                    attrs[key] = val
            _apply_element(m, tag, attrs)
        pos += csize
    return m


def _apply_element(m: Manifest, tag: str | None, a: dict[str, Any]) -> None:
    if tag == "manifest":
        m.package = a.get("package")
        vn = a.get("versionName")
        m.version_name = str(vn) if vn is not None else None
        vc = a.get("versionCode")
        m.version_code = int(vc) if isinstance(vc, int) else None
    elif tag == "uses-sdk":
        m.min_sdk = a.get("minSdkVersion") if isinstance(a.get("minSdkVersion"), int) else None
        m.target_sdk = a.get("targetSdkVersion") if isinstance(a.get("targetSdkVersion"), int) else None
    elif tag in ("uses-permission", "uses-permission-sdk-23"):
        if isinstance(a.get("name"), str) and a["name"] not in m.permissions:
            m.permissions.append(a["name"])
    elif tag in _COMPONENT_TAGS and isinstance(a.get("name"), str):
        name = a["name"]
        if name.startswith(".") and m.package:
            name = m.package + name
        m.components.append(name)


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
