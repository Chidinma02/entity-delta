#!/usr/bin/env python3
"""Download a sample of open-source APKs from the F-Droid repository for scanning.

    python scripts/fetch_fdroid_apks.py --limit 25 --out data/apks

For each APK a sidecar `<apk>.meta.json` (name, website) is written; `cli.py scan-apks` uses it to
link apps to company domains. APKs are verified against the SHA-256 in the repo index.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

import httpx

REPO = "https://f-droid.org/repo"


def _code(x) -> int:
    try:
        return int(x)
    except (TypeError, ValueError):
        return -1


def pick_version(app: dict, versions: list[dict]) -> dict:
    """The repo's suggested build, else the newest. The index may give version codes as int or str."""
    want = _code(app.get("suggestedVersionCode"))
    return next(
        (x for x in versions if _code(x["versionCode"]) == want), max(versions, key=lambda x: _code(x["versionCode"]))
    )


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--limit", type=int, default=25)
    ap.add_argument("--out", type=Path, default=Path("data/apks"))
    ap.add_argument("--max-mb", type=float, default=40, help="skip APKs larger than this")
    ap.add_argument(
        "--packages",
        type=Path,
        help="file of package names to fetch (one per line) instead of the first N in the index",
    )
    args = ap.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)

    wanted: list[str] | None = None
    if args.packages:
        wanted = [l.split("#", 1)[0].strip() for l in args.packages.read_text().splitlines()]
        wanted = [w for w in wanted if w]

    with httpx.Client(follow_redirects=True, timeout=120, headers={"User-Agent": "EntityDelta/0.1"}) as c:
        print("Fetching F-Droid index ...", file=sys.stderr)
        index = c.get(f"{REPO}/index-v1.json").json()
        packages = index["packages"]
        apps = index["apps"]
        if wanted is not None:
            by_pkg = {a["packageName"]: a for a in apps}
            for w in wanted:
                if w not in by_pkg:
                    print(f"  ! {w} not in F-Droid index", file=sys.stderr)
            apps = [by_pkg[w] for w in wanted if w in by_pkg]
        done = 0
        for app in apps:
            if done >= args.limit:
                break
            pkg = app["packageName"]
            versions = packages.get(pkg) or []
            if not versions:
                continue
            v = pick_version(app, versions)
            if v.get("size", 0) > args.max_mb * 1e6 or not v["apkName"].endswith(".apk"):
                print(f"  - skip {pkg}: {v.get('size', 0) / 1e6:.0f} MB > --max-mb", file=sys.stderr)
                continue
            dest = args.out / v["apkName"]
            if not dest.exists():
                r = c.get(f"{REPO}/{v['apkName']}")
                r.raise_for_status()
                if v.get("hashType") == "sha256" and hashlib.sha256(r.content).hexdigest() != v["hash"]:
                    print(f"  ! hash mismatch, skipping {pkg}", file=sys.stderr)
                    continue
                dest.write_bytes(r.content)
            meta = {"package": pkg, "name": app.get("name"), "website": app.get("webSite")}
            dest.with_suffix(".meta.json").write_text(json.dumps(meta))
            done += 1
            print(f"[{done}/{args.limit}] {pkg} {v['versionName']}", file=sys.stderr)
    print(f"Saved {done} APKs to {args.out}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
