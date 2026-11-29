# EntityDelta

A multi-source company intelligence and change-detection pipeline.

It crawls company websites and statically analyses Android APKs, resolves every
signal to **one company ID**, and records every **change** (technology added or
removed, SDK added, version bumped, permission requested). Those changes ship as
**hourly NDJSON update files**.

```
                 ┌──────────────┐
 domains.txt ───►│ web_crawler  │──┐
                 └──────────────┘  │   ┌──────────┐   ┌─────────────┐   ┌────────────┐   ┌─────────────────────┐
                                   ├──►│ resolver │──►│ diff_engine │──►│ PostgreSQL │──►│ FastAPI / CLI export│
                 ┌──────────────┐  │   └──────────┘   └─────────────┘   └────────────┘   └─────────────────────┘
 *.apk ─────────►│ apk_scanner  │──┘   one company id   added/removed    state + log      /changes, hourly files
                 └──────────────┘
```

## Results on real data

These come from one run against **144 real company websites** (`data/domains.txt`) and
**36 real, hash-verified APKs from F-Droid** (`data/fdroid_packages.txt` plus a sample).
The APKs include large, recognisable apps: Wikipedia, DuckDuckGo, Nextcloud, Termux,
OsmAnd, Element and Tuta.

| | |
|---|---|
| Companies resolved | 161 |
| Websites fetched OK | 126 / 144. The other 18 are bot walls (403/429) or timeouts; they are logged and never diffed |
| Android apps scanned | 36. Every manifest parsed, nothing executed |
| Facts tracked (technologies, SDKs, permissions, versions) | 1,070 (290 web, 780 mobile) |
| Apps joined to a crawled website's company ID | 18, for example `com.duckduckgo.mobile.android` → `duckduckgo.com` and `com.nextcloud.client` → `nextcloud.com` |
| Spurious changes on an immediate re-run (web and mobile) | **0** |
| Static scan time, all 36 APKs (about 1.3 GB) | **2.4 s** on an Apple Silicon laptop, single process |

Every logged change is an `added` event so far, because nothing real has changed
between runs yet. `removed` and re-`added` events are exercised by
`test_sync_state_lifecycle`, and appear in production as sites and apps change over time.

Resolution follows each app's *declared* website, which is not always the domain you
would guess. Wikipedia's app declares `mediawiki.org` and Termux declares `termux.com`, so
they don't join the crawled `wikipedia.org` and `termux.dev`. Joining those would need
redirect-aware or alias-based matching (see Limitations).

The most common technologies are Next.js (39 sites), Cloudflare (37), Google Tag Manager
(34) and CloudFront (27). The most common SDKs are Kotlin Coroutines (30 apps), Room (23),
OkHttp (22) and Jetpack Compose (19). F-Droid prohibits tracking SDKs, so none appear;
the signatures for Firebase, AppsFlyer, AdMob and others fire on commercial APKs.

**A bug the real data caught.** Early on, three unrelated apps whose websites were
`someone.github.io` all merged into one "github.io" company. An app whose website was a
GitHub repo merged into GitHub itself. Synthetic tests could not have shown this. The fix
treats shared-hosting suffixes as the Public Suffix List does, and ignores repo URLs as
identity. `test_apps_on_shared_hosting_are_not_merged` now guards against it.

## Quick start

Requires Python 3.11+ and Docker.

```bash
docker compose up -d                       # PostgreSQL 15 on localhost:5434
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
python cli.py init-db                      # applies db/schema.sql (idempotent)

python cli.py crawl                                                        # web feed
python scripts/fetch_fdroid_apks.py --packages data/fdroid_packages.txt   # real APKs
python cli.py scan-apks data/apks                                          # mobile feed
python cli.py export-changes --hours 1 --out hourly.jsonl                  # update file
python cli.py serve                                                        # http://127.0.0.1:8000/docs
```

`DATABASE_URL` overrides the default `postgresql://entity:entity@localhost:5434/entitydelta`.
In production, `crawl` and `scan-apks` run on a schedule (e.g. hourly cron). Each run
emits events only for what changed.

To run the API in a container as well: `docker compose --profile app up -d --build`.

## API

| Endpoint | Purpose |
|---|---|
| `GET /companies/lookup?domain=…` / `?package=…` | Resolve any identifier to the company and all its current facts |
| `GET /companies/{id}` | Company, identifiers, active web and mobile facts with first/last seen |
| `GET /companies/{id}/changes` | That company's change history |
| `GET /changes?since=&until=&source=` | Change feed |
| `GET /updates/hourly?hour=` | NDJSON update file for one UTC hour (defaults to the last complete hour) |
| `GET /entities/{type}/{name}/companies` | Reverse lookup, e.g. `/entities/technology/Cloudflare/companies` |
| `GET /health` | Liveness and database check |

## Design

**One table for the current state, one append-only log.** `entity_state` holds every
current fact as `(company, source, subject, entity_type, entity)`, where `subject` is a
domain or a package name. That covers web technologies, SDKs, permissions and app
versions alike, so a single diff engine serves every feed. `change_events` is
append-only, indexed on `detected_at`, and is the source of the update files.

**The diff is computed, not inferred.** `diff_states` is a pure set difference: easy to
test and easy to reason about. `sync_state` applies it in **one transaction**: it
upserts the added facts, soft-deletes the removed ones (`active = false`,
`removed_at`), touches `last_seen` on the unchanged ones, and writes the events. A
fact that disappears and later returns produces a fresh `added` event.

**A failed observation never produces deltas.** Timeouts, 4xx and 5xx responses
(bot walls) are recorded in `web_scans` but are never diffed. Otherwise an outage
would look like "company removed its whole stack" and pollute the feed.

**Entity resolution:**
- Domains are reduced to the registrable domain (`blog.spotify.com` → `spotify.com`).
- Packages map to a domain by reverse DNS (`com.spotify.music` → `spotify.com`), except
  on hosting namespaces such as `io.github.*`.
- F-Droid's declared website wins over that guess. The guessed domain is only used when
  no real one exists, so a guess can never merge two different companies.
- New identifiers attach to whichever company was matched first. That is how an app
  joins the company of an already-crawled website.

**APK analysis is purely static:**
- The APK is opened as a zip. Nothing is installed or executed.
- `AndroidManifest.xml` is binary AXML, decoded by a hand-written parser (string pool,
  start-element chunks, typed attribute values) using only the stdlib.
- SDKs are matched against class descriptors (`Lcom/foo/Bar;`) in every `classes*.dex`,
  manifest component names, and `lib/<abi>/*.so` file names.
- Member size caps guard against zip bombs.
- The parser is verified against real F-Droid builds (see `tests/test_live.py`).

**Raw SQL with psycopg 3, no ORM.** Constraints, indexes and query plans stay explicit.
All queries are parameterised, and multi-key updates use
`unnest(%s::text[], %s::text[])` rather than per-row round-trips.

## Testing

```bash
pytest            # 76 tests, ~1 s, offline. DB tests use a separate entitydelta_test database
pytest -m live    # 6 tests against real websites and a real, hash-verified F-Droid APK
ruff check . && ruff format --check .
```

| Suite | What it proves |
|---|---|
| `test_resolver` | Domain and package normalisation, identifier priority |
| `test_diff_engine` | Set diff semantics and the update-file format |
| `test_apk_scanner` | AXML parsing, dex, lib and component SDK matching, zip validation (synthetic APK built in the test) |
| `test_db_integration` | Real Postgres: company merging, the full added → removed → re-added lifecycle, isolation between subjects and sources, failed crawls produce no deltas |
| `test_api` | Every endpoint, including the error codes and the NDJSON update file |
| `test_web_crawler` | https→http fallback, redirects, 4xx handling, timeouts (mock transport) |
| `test_cli` | Every command, end to end |
| `test_fetch_fdroid` | Version selection, hash verification, size limits, resumability |
| `test_live` | Real sites detected correctly, **back-to-back recrawls produce zero spurious changes**, a real APK manifest matches the F-Droid index |

CI (`.github/workflows/ci.yml`) runs lint and the tests on Python 3.11–3.13 against a
Postgres service, builds the Docker image, and runs the live suite weekly to catch
real-world drift.

## Limitations and next steps

- **Bot walls.** About 12% of commercial sites return 403 or 429 to a plain HTTP client.
  These are logged, not diffed. A headless-browser fallback would recover them.
- **Home page only, no JavaScript execution.** Tags injected at runtime by tag managers
  are missed.
- **Obfuscation.** R8 and ProGuard rename library packages, which hides some SDKs.
  Native libraries and manifest components still leak through. Matching on string
  constants or class-shape fingerprints would close the gap.
- **Resolution** is exact-match on normalised identifiers, and it does not follow redirects or aliases (e.g. termux.com → termux.dev). There is no fuzzy name
  matching, and it uses a built-in subset of the Public Suffix List.
- **Scale.** A single process with `asyncio` concurrency. The natural next steps are a
  work queue, per-host rate limiting and robots.txt handling, and partitioning
  `change_events` by month.
