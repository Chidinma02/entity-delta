"""Change detection: compare newly observed state against stored state and log the delta.

`diff_states` is pure. `sync_state` applies a diff to `entity_state` and appends `change_events`
in one transaction. `fetch_changes` / `to_jsonl` produce the hourly update files.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from psycopg.types.json import Jsonb

Key = tuple[str, str]  # (entity_type, entity)


@dataclass(frozen=True)
class Diff:
    added: tuple[Key, ...]
    removed: tuple[Key, ...]
    unchanged: tuple[Key, ...]

    @property
    def empty(self) -> bool:
        return not self.added and not self.removed


def diff_states(old: Iterable[Key], new: Iterable[Key]) -> Diff:
    o, n = set(old), set(new)
    return Diff(
        added=tuple(sorted(n - o)),
        removed=tuple(sorted(o - n)),
        unchanged=tuple(sorted(o & n)),
    )


async def sync_state(
    conn,
    company_id: int,
    source: str,
    subject: str,
    observed: Mapping[Key, Mapping[str, Any]],
) -> Diff:
    """Reconcile `observed` ({(entity_type, entity): {"category":..., "evidence": [...]}}) with the DB.

    Only call this after a *successful* observation; a failed fetch must not look like
    "everything was removed".
    """
    async with conn.transaction():
        cur = await conn.execute(
            """
            SELECT entity_type, entity FROM entity_state
            WHERE company_id = %s AND source = %s AND subject = %s AND active
            """,
            (company_id, source, subject),
        )
        old = [(r["entity_type"], r["entity"]) for r in await cur.fetchall()]
        diff = diff_states(old, observed.keys())

        async with conn.cursor() as c:
            if diff.added:
                await c.executemany(
                    """
                    INSERT INTO entity_state
                        (company_id, source, subject, entity_type, entity, category, evidence)
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (company_id, source, subject, entity_type, entity) DO UPDATE
                    SET active = TRUE, removed_at = NULL, first_seen = now(), last_seen = now(),
                        category = EXCLUDED.category, evidence = EXCLUDED.evidence
                    """,
                    [
                        (
                            company_id,
                            source,
                            subject,
                            t,
                            e,
                            observed[(t, e)].get("category"),
                            Jsonb(observed[(t, e)].get("evidence", [])),
                        )
                        for t, e in diff.added
                    ],
                )
                await c.executemany(
                    _EVENT_SQL,
                    [
                        (
                            company_id,
                            source,
                            subject,
                            t,
                            e,
                            observed[(t, e)].get("category"),
                            "added",
                            Jsonb({"evidence": observed[(t, e)].get("evidence", [])}),
                        )
                        for t, e in diff.added
                    ],
                )
            if diff.removed:
                types, ents = [k[0] for k in diff.removed], [k[1] for k in diff.removed]
                await c.execute(
                    f"""
                    UPDATE entity_state SET active = FALSE, removed_at = now()
                    WHERE company_id = %s AND source = %s AND subject = %s AND {_IN_KEYS}
                    """,
                    (company_id, source, subject, types, ents),
                )
                cur2 = await c.execute(
                    f"""
                    SELECT entity_type, entity, category FROM entity_state
                    WHERE company_id = %s AND source = %s AND subject = %s AND {_IN_KEYS}
                    """,
                    (company_id, source, subject, types, ents),
                )
                cats = {(r["entity_type"], r["entity"]): r["category"] for r in await cur2.fetchall()}
                await c.executemany(
                    _EVENT_SQL,
                    [
                        (company_id, source, subject, t, e, cats.get((t, e)), "removed", Jsonb({}))
                        for t, e in diff.removed
                    ],
                )
            if diff.unchanged:
                await c.execute(
                    f"""
                    UPDATE entity_state SET last_seen = now()
                    WHERE company_id = %s AND source = %s AND subject = %s AND active AND {_IN_KEYS}
                    """,
                    (company_id, source, subject, [k[0] for k in diff.unchanged], [k[1] for k in diff.unchanged]),
                )
    return diff


_IN_KEYS = "(entity_type, entity) IN (SELECT * FROM unnest(%s::text[], %s::text[]))"
_EVENT_SQL = """
    INSERT INTO change_events
        (company_id, source, subject, entity_type, entity, category, change_type, detail)
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
"""


async def fetch_changes(
    conn,
    since: datetime,
    until: datetime | None = None,
    *,
    source: str | None = None,
    company_id: int | None = None,
    limit: int = 10_000,
) -> list[dict]:
    """Change events with since <= detected_at < until, oldest first (stable for update files)."""
    cur = await conn.execute(
        """
        SELECT e.id, e.company_id, c.canonical_name, c.primary_domain, e.source, e.subject,
               e.entity_type, e.entity, e.category, e.change_type, e.detail, e.detected_at
        FROM change_events e
        JOIN companies c ON c.id = e.company_id
        WHERE e.detected_at >= %(since)s
          AND (%(until)s::timestamptz IS NULL OR e.detected_at < %(until)s)
          AND (%(source)s::text IS NULL OR e.source = %(source)s)
          AND (%(company)s::bigint IS NULL OR e.company_id = %(company)s)
        ORDER BY e.id
        LIMIT %(limit)s
        """,
        {"since": since, "until": until, "source": source, "company": company_id, "limit": limit},
    )
    return await cur.fetchall()


def _json_default(o: Any) -> str:
    # ISO 8601 with a "T", matching the JSON API (str(datetime) would use a space).
    return o.isoformat() if isinstance(o, datetime) else str(o)


def to_jsonl(rows: Iterable[Mapping[str, Any]]) -> Iterable[str]:
    """One JSON object per line: the hourly update-file format."""
    for r in rows:
        yield json.dumps(r, default=_json_default, separators=(",", ":")) + "\n"
