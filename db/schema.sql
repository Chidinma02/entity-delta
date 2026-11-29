-- EntityDelta schema. Idempotent: safe to re-run.
-- One company id; every feed (web, mobile, ...) hangs off it.

CREATE TABLE IF NOT EXISTS companies (
    id             BIGSERIAL PRIMARY KEY,
    canonical_name TEXT        NOT NULL,
    primary_domain TEXT        UNIQUE,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Every way we can recognise a company: registrable domain, Android package, normalised name.
CREATE TABLE IF NOT EXISTS company_identifiers (
    id         BIGSERIAL PRIMARY KEY,
    company_id BIGINT      NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    kind       TEXT        NOT NULL CHECK (kind IN ('domain', 'android_package', 'name')),
    value      TEXT        NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (kind, value)
);
CREATE INDEX IF NOT EXISTS company_identifiers_company_idx ON company_identifiers (company_id);

-- Web feed: one row per crawl attempt.
CREATE TABLE IF NOT EXISTS web_scans (
    id          BIGSERIAL PRIMARY KEY,
    company_id  BIGINT      NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    domain      TEXT        NOT NULL,
    scanned_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    ok          BOOLEAN     NOT NULL,
    status_code INT,
    final_url   TEXT,
    title       TEXT,
    error       TEXT
);
CREATE INDEX IF NOT EXISTS web_scans_company_time_idx ON web_scans (company_id, scanned_at DESC);

-- Mobile feed: one row per Android app, updated to the latest scanned build.
CREATE TABLE IF NOT EXISTS mobile_apps (
    id            BIGSERIAL PRIMARY KEY,
    company_id    BIGINT      NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    package_name  TEXT        NOT NULL UNIQUE,
    app_name      TEXT,
    version_name  TEXT,
    version_code  BIGINT,
    min_sdk       INT,
    target_sdk    INT,
    apk_sha256    TEXT,
    native_libs   JSONB       NOT NULL DEFAULT '[]',
    last_scanned  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS mobile_apps_company_idx ON mobile_apps (company_id);

-- Current observed state for every source. A row is one fact about a subject
-- (a domain or an app package): "uses technology X", "embeds SDK Y", "requests permission Z".
CREATE TABLE IF NOT EXISTS entity_state (
    company_id  BIGINT      NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    source      TEXT        NOT NULL CHECK (source IN ('web', 'mobile')),
    subject     TEXT        NOT NULL,
    entity_type TEXT        NOT NULL,
    entity      TEXT        NOT NULL,
    category    TEXT,
    evidence    JSONB       NOT NULL DEFAULT '[]',
    active      BOOLEAN     NOT NULL DEFAULT TRUE,
    first_seen  TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen   TIMESTAMPTZ NOT NULL DEFAULT now(),
    removed_at  TIMESTAMPTZ,
    PRIMARY KEY (company_id, source, subject, entity_type, entity)
);
-- "Who uses X?" lookups, active facts only.
CREATE INDEX IF NOT EXISTS entity_state_entity_idx
    ON entity_state (entity_type, entity) WHERE active;

-- Append-only change log; the source of the hourly update files.
CREATE TABLE IF NOT EXISTS change_events (
    id          BIGSERIAL PRIMARY KEY,
    company_id  BIGINT      NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    source      TEXT        NOT NULL CHECK (source IN ('web', 'mobile')),
    subject     TEXT        NOT NULL,
    entity_type TEXT        NOT NULL,
    entity      TEXT        NOT NULL,
    category    TEXT,
    change_type TEXT        NOT NULL CHECK (change_type IN ('added', 'removed')),
    detail      JSONB       NOT NULL DEFAULT '{}',
    detected_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS change_events_time_idx    ON change_events (detected_at);
CREATE INDEX IF NOT EXISTS change_events_company_idx ON change_events (company_id, detected_at DESC);
