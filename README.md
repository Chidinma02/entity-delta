# EntityDelta

I built this to track what tech companies use on their websites and in their Android apps, and to record when that changes.

It crawls sites, reads APK files, puts both under one company ID, and only stores what changed. You can get the changes as hourly NDJSON files or from the API.

```
                 ┌──────────────┐
 domains.txt ───►│ web_crawler  │──┐
                 └──────────────┘  │   ┌──────────┐   ┌─────────────┐   ┌────────────┐   ┌──────────────────────┐
                                   ├──►│ resolver │──►│ diff_engine │──►│ PostgreSQL │──►│ FastAPI + CLI export │
                 ┌──────────────┐  │   └──────────┘   └─────────────┘   └────────────┘   └──────────────────────┘
 *.apk ─────────►│ apk_scanner  │──┘
                 └──────────────┘
```

## Example

I crawled duckduckgo.com and scanned the DuckDuckGo APK from F-Droid. Both ended up as company 35:

```
GET /companies/lookup?domain=duckduckgo.com

web     technology  Next.js     evidence: html:id="__NEXT_DATA__"
web     technology  nginx       evidence: header:server=nginx
mobile  sdk         OkHttp      evidence: package:okhttp3
mobile  sdk         SQLCipher   evidence: lib:libsqlcipher.so
mobile  version     5.303.0     evidence: sha256:1183270e3a11d01a
```

I keep the evidence on every row so you can see why something was detected.

If a later run finds something new, or something gone, it writes one `added` or `removed` event. Old events are never edited or deleted.

## Detection rules

The rules are JSON files in `signatures/`. `web_tech.json` has 44 web technologies, matched on headers, cookies, HTML and script URLs. `mobile_sdks.json` has 41 Android SDKs, matched on class packages in the dex files and on `.so` libraries.

```json
"Cloudflare": {"category": "CDN", "headers": {"server": "^cloudflare$", "cf-ray": "."}, "cookies": ["^__cf_bm$"]}
"OkHttp":     {"category": "Networking", "packages": ["okhttp3"]}
```

Every site and every app gets checked against the same rules. To add a new technology I just add an entry to the JSON. No code change is needed.

## Running it

You need [Nix](https://nixos.org/download) with flakes. It provides Python, Postgres and ruff.

```bash
nix develop
./scripts/dev-db.sh start          # Postgres on localhost:5434, data in .pgdata/
python cli.py init-db
python cli.py crawl
python cli.py crawl --every 60     # optional: re-crawl every 60 minutes
python scripts/fetch_fdroid_apks.py --packages data/fdroid_packages.txt
python cli.py scan-apks data/apks
python cli.py export-changes --hours 24 --out changes.jsonl
python cli.py serve                # dashboard at http://127.0.0.1:8000, API docs at /docs
```

The dashboard shows changes as they come in and the most used technologies and SDKs. You can search by domain or package name. The endpoints are documented in [docs/API.md](docs/API.md). For running it on a server, `deploy/` has a systemd service and timer that run the crawl every hour.

## Results

I ran it on 144 websites and 36 F-Droid APKs. 129 sites loaded (the rest were bot walls or timeouts), all 36 APKs parsed, and 18 apps matched a crawled website. I ran it again straight after and got 0 changes. That was the main thing I wanted to check.

## Design notes

- Failed fetches get logged but never diffed. Otherwise a single 403 would look like a company dropping its whole stack.
- The diff and the state update run in one transaction, so the change log can't drift from the current state.
- I'd rather miss a company match than merge two companies by mistake. My first real run put three unrelated apps under `github.io`, so shared hosts like `github.io` and `netlify.app` are now treated as suffixes.
- APKs are only read, never installed or run. The manifest is decoded with pyaxmlparser, and SDKs are matched from dex class names and `.so` files.
- I used plain SQL, no ORM. There aren't many queries, and they're easier to read as plain SQL.

## Tests

```bash
pytest           # 87 tests, no network needed
pytest -m live   # hits real sites and a real F-Droid APK
```

The sync engine is fuzz-tested with Hypothesis. It feeds in random sequences of scans and checks that replaying the change log always gives back the current state.

## Next

- Headless browser fallback for sites that block plain HTTP
- Handle obfuscated (R8/ProGuard) apps
- Follow redirects and aliases when matching companies
- Use the full Public Suffix List
