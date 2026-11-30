# EntityDelta

**Company intelligence and change detection across web and mobile, keyed on one company ID.**

EntityDelta watches companies through two very different lenses:
- it crawls their **websites** to find the technologies they run;
- it takes apart their **Android apps** to find the SDKs, permissions and versions they ship.

It resolves both onto a single company record and only reports what **changed**, as
hourly update files that downstream systems can ingest incrementally.

It is modelled on the core of commercial data products like MixRank: *"Six datasets.
One company. One company ID, every feed… ship hourly update files."*

```
                 ┌──────────────┐
 domains.txt ───►│ web_crawler  │──┐
                 └──────────────┘  │   ┌──────────┐   ┌─────────────┐   ┌────────────┐   ┌──────────────────────┐
                                   ├──►│ resolver │──►│ diff_engine │──►│ PostgreSQL │──►│ FastAPI + CLI export │
                 ┌──────────────┐  │   └──────────┘   └─────────────┘   └────────────┘   └──────────────────────┘
 *.apk ─────────►│ apk_scanner  │──┘    one company    added / removed    state + log     queries, hourly files
                 └──────────────┘          ID
```

---

## What it produces

**One company, every feed.** These are real results. `duckduckgo.com` was crawled, and
the DuckDuckGo Android app was downloaded from F-Droid and scanned. Both resolve to
company `114` (the API returns JSON; it's condensed here for readability):

```
GET /companies/lookup?domain=duckduckgo.com

company 114  duckduckgo.com
identifiers  domain=duckduckgo.com, android_package=com.duckduckgo.mobile.android

web     technology  Next.js            evidence: html:id="__NEXT_DATA__"
web     technology  nginx              evidence: header:server=nginx
mobile  sdk         OkHttp             evidence: package:okhttp3
mobile  sdk         Retrofit           evidence: package:retrofit2
mobile  sdk         Room               evidence: package:androidx.room
mobile  sdk         SQLCipher          evidence: lib:libsqlcipher.so
mobile  sdk         Jetpack Compose    evidence: package:androidx.compose
mobile  version     5.303.0 (53030000) evidence: sha256:1183270e3a11d01a
```

Every fact carries its **evidence**, so a claim like "uses SQLCipher" can be traced
back to the exact `.so` file or HTML fragment that triggered it.

**A feed of changes, not snapshots.** Each line of an hourly update file is one change:

```json
{"id":1396,"company_id":114,"canonical_name":"duckduckgo.com","primary_domain":"duckduckgo.com",
 "source":"mobile","subject":"com.duckduckgo.mobile.android","entity_type":"sdk","entity":"OkHttp",
 "category":"Networking","change_type":"added","detail":{"evidence":["package:okhttp3"]},
 "detected_at":"2026-11-29T01:27:06.202305Z"}
```

---

## Results on real data

This was run against **144 real company websites** and **36 real APKs from F-Droid**.
Every APK was hash-verified against the repository index. They include Wikipedia,
DuckDuckGo, Nextcloud, Termux, VLC, OsmAnd, Element and Tuta.

| Metric | Result |
|---|---|
| Companies resolved | **161** |
| Websites fetched | **126 / 144**. The other 18 are bot walls (403/429) or timeouts: logged, never diffed |
| Android apps scanned | **36 / 36**. Every binary manifest parsed, nothing executed |
| Facts tracked | **1,070**: 290 web technologies, 780 mobile SDKs, permissions and versions |
| Apps joined to a crawled website's company | **18**, e.g. DuckDuckGo, Nextcloud, VLC, KDE Connect, Mastodon |
| Spurious changes on an immediate re-crawl and re-scan | **0** |
| Static scan time, all 36 APKs (~1.3 GB) | **2.4 s**, single process, Apple Silicon laptop |

**Most common web technologies:** Next.js (39 sites), Cloudflare (37), Google Tag
Manager (34), Amazon CloudFront (27).

**Most common SDKs:** Kotlin Coroutines (30 apps), Room (23), OkHttp (22), Jetpack
Compose (19).

F-Droid bans tracking SDKs, so Firebase, AppsFlyer, AdMob and similar don't appear in
this dataset. Their signatures are included and fire on commercial APKs.

All 1,070 logged changes are `added`, because nothing has really changed between the
runs so far. The `removed` → re-`added` path is covered against a real Postgres
database by `test_sync_state_lifecycle`.

### A bug only real data could catch

On the first real run, three unrelated F-Droid apps merged into a single company called
`github.io`. Each developer's website was `someone.github.io`, and a naive
"registrable domain" rule reduced all of them to `github.io`. A fourth app, whose
website was a GitHub repo URL, merged into **GitHub itself**.

The fix mirrors the Public Suffix List's private section:
- shared hosts (`github.io`, `netlify.app`, `vercel.app` and others) are treated as
  suffixes, so `alice.github.io` and `bob.github.io` stay separate owners;
- repo URLs on code hosts are not used as identity at all.

`test_apps_on_shared_hosting_are_not_merged` now guards against this. It's the kind of
error that silently corrupts a company graph, and it's why the test suite includes live
tests against real data.

---

## Quick start

You need **Python 3.11+** and **Docker**.

```bash
# 1. Database (PostgreSQL 15 on localhost:5434)
docker compose up -d

# 2. Install
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
python cli.py init-db

# 3. Web feed: crawl the domains in data/domains.txt
python cli.py crawl

# 4. Mobile feed: download real APKs from F-Droid, then scan them statically
python scripts/fetch_fdroid_apks.py --packages data/fdroid_packages.txt --max-mb 200
python cli.py scan-apks data/apks

# 5. Use it
python cli.py export-changes --hours 24 --out changes.jsonl   # update file
python cli.py serve                                           # http://127.0.0.1:8000/docs
```

Run `crawl` again later and only the differences are logged. In production, `crawl` and
`scan-apks` run on a schedule, for example hourly cron.

To run the API in a container as well: `docker compose --profile app up -d --build`.
To point at a different database, set `DATABASE_URL`. The default is
`postgresql://entity:entity@localhost:5434/entitydelta`.

### CLI

| Command | What it does |
|---|---|
| `python cli.py init-db` | Create or upgrade the schema. Safe to re-run |
| `python cli.py crawl [--domains FILE] [--concurrency N]` | Crawl sites, detect technologies, record changes |
| `python cli.py scan-apks [DIR]` | Statically scan every `*.apk` in a folder |
| `python cli.py export-changes [--hours H \| --since ISO] [--source web\|mobile] [--out FILE]` | Write changes as NDJSON |
| `python cli.py serve` | Start the HTTP API |
| `python scripts/fetch_fdroid_apks.py [--packages FILE] [--limit N] [--max-mb MB]` | Download hash-verified APKs from F-Droid |

### API

Interactive docs are at `/docs` once the server is running.

| Endpoint | Returns |
|---|---|
| `GET /companies/lookup?domain=…` or `?package=…` | The company behind any domain or app, with all current facts |
| `GET /companies/{id}` | Identifiers and every active web and mobile fact, with first and last seen times |
| `GET /companies/{id}/changes` | That company's change history |
| `GET /changes?since=&until=&source=` | The change feed across all companies |
| `GET /updates/hourly?hour=` | The NDJSON update file for one UTC hour (defaults to the last complete hour) |
| `GET /entities/{type}/{name}/companies` | Reverse lookup, e.g. `/entities/sdk/OkHttp/companies` |
| `GET /health` | Liveness and database check |

---

## How it works

### Project layout

```
db/schema.sql          Tables, constraints, indexes (plain SQL, idempotent)
db/resolver.py         Domain / package / name → one company ID
db/diff_engine.py      Observed vs stored state → added / removed events
ingest/web_crawler.py  Async crawler + web technology detection
ingest/apk_scanner.py  Static APK analysis (binary manifest, dex, native libs)
signatures/*.json      Detection rules. Add a technology or SDK without touching code
api/main.py            FastAPI service
cli.py                 Typer CLI
scripts/               F-Droid downloader
tests/                 Unit, Postgres integration, API, CLI and live tests
```

### Data model

```
companies ──< company_identifiers   (kind, value): domain | android_package | name, unique
    │
    ├──< web_scans                  every crawl attempt, including failures
    ├──< mobile_apps                latest build per package
    ├──< entity_state               CURRENT facts: (source, subject, entity_type, entity)
    └──< change_events              APPEND-ONLY log of added / removed, indexed by time
```

Web technologies, SDKs, permissions and app versions all live in the same
`entity_state` table. They're all facts about a subject (a domain or a package), so
**one diff engine serves every feed**, and adding a new feed means writing an ingester,
not a new change-detection system.

### Key design decisions

**1. A failed observation never produces a change.** Timeouts and 4xx/5xx responses
are recorded in `web_scans` but never diffed. Without this, one bot wall would emit
"company removed its whole tech stack" into the feed, and a correction the next hour.
For a change-data product, false deltas are worse than missing ones.

**2. The diff is computed, not inferred.**
- `diff_states` is a pure set difference with no I/O, which makes it trivial to test.
- `sync_state` applies the diff in **one transaction**:
  - inserts the added facts;
  - soft-deletes the removed ones (`active = false`, `removed_at`);
  - bumps `last_seen` on the unchanged ones;
  - writes the events.
- State and log can never disagree. A fact that disappears and returns gets a fresh
  `added` event.

**3. Resolution is conservative on purpose.** Identifiers are checked strongest first:
an explicit domain, then the Android package, then a domain guessed from the package
(`com.spotify.music` → `spotify.com`), then the name.
- A guessed domain is only used when no real website is known, so a guess can never
  merge two companies.
- A merge is hard to undo, while a missed join can be fixed later, so the resolver
  prefers to miss.

**4. APK analysis is fully static.** The APK is read as a zip and nothing is installed
or executed:
- **`AndroidManifest.xml`** is compiled binary XML. It's decoded by a hand-written
  stdlib parser (string pool, element chunks, typed attributes) to get the package,
  version, SDK levels, permissions and components.
- **`classes*.dex`** are scanned for class descriptors (`Lcom/foo/Bar;`), which reveal
  bundled libraries by package name.
- **`lib/<abi>/*.so`** file names reveal native SDKs, such as Flutter, React Native,
  SQLCipher and TensorFlow Lite.
- Size caps on every archive member protect against zip bombs.

The parser is checked against a real F-Droid build in the live tests: every field must
match the official repository index.

**5. Raw SQL, no ORM.**
- Constraints, indexes and query plans stay explicit and `EXPLAIN ANALYZE`-able.
- Every query is parameterised.
- Bulk updates use `unnest(%s::text[], %s::text[])` instead of one round-trip per row.

---

## Testing

```bash
pytest                                  # 76 tests, ~1 s, no internet needed
pytest -m live                          # 6 tests against real websites and a real F-Droid APK
ruff check . && ruff format --check .   # lint
```

Database tests run against real PostgreSQL. They use a separate `entitydelta_test`
database, so your data is never touched, and they skip themselves if Postgres isn't
running.

| Suite | What it proves |
|---|---|
| `test_resolver` | Domain and package normalisation, shared-hosting handling, identifier priority |
| `test_diff_engine` | Diff semantics and the update-file format |
| `test_apk_scanner` | Binary manifest parsing, dex, native-lib and component SDK matching, rejection of bad APKs |
| `test_db_integration` | Company merging, the added → removed → re-added lifecycle, failed crawls produce no deltas, the github.io regression |
| `test_api` | Every endpoint, including error codes and the NDJSON update file |
| `test_web_crawler` | https → http fallback, redirects, 4xx handling, timeouts |
| `test_cli` | Every command, end to end |
| `test_fetch_fdroid` | Version selection, hash verification, size limits, resuming |
| `test_live` | Real sites detected correctly, **back-to-back re-crawls produce zero spurious changes**, a real APK matches F-Droid's index |

**CI** (`.github/workflows/ci.yml`):
- runs lint and the full suite on Python 3.11, 3.12 and 3.13 against a Postgres
  service;
- builds the Docker image;
- runs the live suite weekly to catch real-world drift.

---

## Limitations and what I'd build next

| Limitation | Next step |
|---|---|
| About 12% of commercial sites block plain HTTP clients (403/429) | Headless-browser fallback for blocked domains |
| Only the home page is fetched and JavaScript isn't run, so tags injected at runtime are missed | Render key pages, and crawl a few internal links per site |
| R8/ProGuard obfuscation renames library packages and hides some SDKs | Fingerprint SDKs by string constants and class shapes, not just names |
| Resolution doesn't follow redirects or aliases. Wikipedia's app declares `mediawiki.org`, Termux declares `termux.com` | Record redirect chains and known aliases as extra identifiers |
| Built-in subset of the Public Suffix List | Use the full PSL (e.g. `tldextract`) |
| Single process with asyncio concurrency | Work queue, per-host rate limits and robots.txt handling, monthly partitions on `change_events` |
