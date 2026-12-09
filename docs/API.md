# API reference

Start the server with `python cli.py serve` (inside `nix develop`). It listens on `http://127.0.0.1:8000`.

- `/` is the browser UI
- `/docs` is interactive Swagger, generated from the code
- `/openapi.json` is the raw spec

All responses are JSON except `/updates/hourly`, which is NDJSON. Times are ISO 8601. There's no auth.

## Concepts

**Company**: one ID for everything we know about an organisation. Identifiers (domains, Android packages) each belong to exactly one company.

**Fact**: `(source, subject, entity_type, entity)`.

| source | subject | entity_type | entity examples |
|---|---|---|---|
| `web` | a domain | `technology` | `Next.js`, `Cloudflare` |
| `mobile` | an Android package | `sdk`, `permission`, `version` | `OkHttp`, `android.permission.CAMERA`, `5.303.0 (53030000)` |

**Change**: a fact being `added` or `removed`. Changes are append-only and only come from successful scans.

## Endpoints

| Method and path | What it returns |
|---|---|
| `GET /companies?q=&limit=` | Every company: fact count, sources (`web`/`mobile`), last good crawl, and `crawl_error` (e.g. `HTTP 403`) if the latest crawl failed |
| `GET /companies/lookup?domain=` or `?package=` | Company plus all active facts |
| `GET /companies/{id}` | Same, by ID |
| `GET /companies/search?q=&limit=` | Domains and packages containing `q` (what the search box uses) |
| `GET /companies/{id}/changes?since=&limit=` | That company's changes, oldest first |
| `GET /changes?since=&until=&source=&limit=` | Changes in a time window, oldest first |
| `GET /changes/recent?limit=&after_id=&before_id=` | Newest changes first; `after_id` to poll for new ones, `before_id` to page back |
| `GET /updates/hourly?hour=&source=` | NDJSON update file for one UTC hour |
| `GET /entities/top?source=&entity_type=&limit=` | Most used technologies / SDKs |
| `GET /entities/{type}/{name}/companies` | Which companies use something |
| `GET /stats` | Counts for the dashboard |
| `GET /health` | `{"ok": true}` if the database answers |

### Look up a company

```bash
curl 'localhost:8000/companies/lookup?package=org.videolan.vlc'
```

```json
{
  "id": 73,
  "canonical_name": "videolan.org",
  "primary_domain": "videolan.org",
  "identifiers": [
    {"kind": "android_package", "value": "org.videolan.vlc"},
    {"kind": "domain", "value": "videolan.org"}
  ],
  "current": [
    {
      "source": "mobile", "subject": "org.videolan.vlc",
      "entity_type": "sdk", "entity": "OkHttp", "category": "Networking",
      "evidence": ["package:okhttp3"],
      "first_seen": "2026-12-03T14:45:54+01:00", "last_seen": "2026-12-03T14:45:54+01:00"
    }
  ]
}
```

`domain` accepts any URL or host (`https://www.videolan.org/vlc` works) and is normalised first. Errors: `422` if neither or a bad domain is given, `404` if nothing matches.

### Changes

```bash
curl 'localhost:8000/changes?since=2026-12-03T00:00:00Z&source=mobile&limit=100'
```

```json
[
  {
    "id": 879, "company_id": 74,
    "canonical_name": "mediawiki.org", "primary_domain": "mediawiki.org",
    "source": "mobile", "subject": "org.wikipedia",
    "entity_type": "version", "entity": "r/50619-r-2026-11-18 (50619)", "category": "version",
    "change_type": "added",
    "detail": {"evidence": ["sha256:ce0cd4a602bc6ae2"]},
    "detected_at": "2026-12-03T14:45:54+01:00"
  }
]
```

`since` is inclusive and `until` exclusive. Results are ordered by `id`, so to page, re-query with `since` set to the last `detected_at` and drop IDs you've already seen. For live polling, `/changes/recent?after_id=<last id>` is simpler. That's what the UI does every 5 seconds. To go back in time, pass `before_id=<oldest id you have>`; an empty list means you've reached the first change. That's the feed's "Load more" button.

### Hourly update files

```bash
curl -OJ 'localhost:8000/updates/hourly?hour=2026-12-03T14:00:00Z'
# saves entitydelta-20261203T14.jsonl
```

One change per line, same fields as `/changes`. Without `hour` you get the last complete hour. The CLI writes the same format: `python cli.py export-changes --hours 1 --out changes.jsonl`.

### Reverse lookup and top entities

```bash
curl 'localhost:8000/entities/sdk/OkHttp/companies?limit=2'
curl 'localhost:8000/entities/top?source=mobile&entity_type=sdk&limit=3'
```

```json
[
  {"entity_type": "sdk", "entity": "Kotlin Coroutines", "category": "Language Runtime", "companies": 29},
  {"entity_type": "sdk", "entity": "Room", "category": "Database", "companies": 22},
  {"entity_type": "sdk", "entity": "OkHttp", "category": "Networking", "companies": 21}
]
```

### Stats

```bash
curl localhost:8000/stats
```

```json
{"companies": 74, "active_facts": 879, "web_facts": 99, "mobile_facts": 780,
 "changes_total": 879, "changes_24h": 879, "last_change_id": 879,
 "last_change_at": "2026-12-03T14:45:54+01:00", "last_web_scan_at": "2026-12-03T14:45:48+01:00", "apps": 36}
```
