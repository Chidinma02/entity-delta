import asyncio
import itertools
import json
from datetime import UTC, datetime

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from db.connection import open_pool
from db.diff_engine import Diff, diff_states, sync_state, to_jsonl
from db.resolver import resolve_company


def test_diff_added_removed_unchanged():
    old = [("technology", "jQuery"), ("technology", "Nginx"), ("sdk", "Sentry")]
    new = [("technology", "jQuery"), ("technology", "React"), ("sdk", "Sentry")]
    d = diff_states(old, new)
    assert d.added == (("technology", "React"),)
    assert d.removed == (("technology", "Nginx"),)
    assert d.unchanged == (("sdk", "Sentry"), ("technology", "jQuery"))
    assert not d.empty


def test_diff_identical_is_empty():
    keys = [("sdk", "A"), ("sdk", "B")]
    assert diff_states(keys, list(reversed(keys))).empty


def test_diff_from_nothing_and_to_nothing():
    assert diff_states([], [("t", "x")]).added == (("t", "x"),)
    assert diff_states([("t", "x")], []).removed == (("t", "x"),)
    assert diff_states([], []) == Diff((), (), ())


def test_diff_type_is_part_of_key():
    d = diff_states([("technology", "Stripe")], [("sdk", "Stripe")])
    assert d.added == (("sdk", "Stripe"),) and d.removed == (("technology", "Stripe"),)


def test_to_jsonl_one_object_per_line():
    rows = [
        {"id": 1, "detected_at": datetime(2026, 1, 1, tzinfo=UTC), "entity": "x"},
        {"id": 2, "detected_at": datetime(2026, 1, 1, 1, tzinfo=UTC), "entity": "y"},
    ]
    lines = list(to_jsonl(rows))
    assert len(lines) == 2 and all(l.endswith("\n") for l in lines)
    assert json.loads(lines[0])["detected_at"] == "2026-01-01T00:00:00+00:00"  # ISO 8601, same as the API


# ---------------------------------------------------------------- property-based

# A small universe so successive observations overlap: facts get added, removed and re-added.
_KEYS = st.tuples(st.sampled_from(["technology", "sdk", "permission"]), st.sampled_from(list("ABCDEF")))
_OBSERVATION = st.frozensets(_KEYS, max_size=8)


@given(old=_OBSERVATION, new=_OBSERVATION)
def test_diff_states_partitions_old_and_new(old, new):
    d = diff_states(old, new)
    added, removed, unchanged = set(d.added), set(d.removed), set(d.unchanged)
    assert added | unchanged == new
    assert removed | unchanged == old
    assert not (added & removed) and not (added & unchanged) and not (removed & unchanged)
    assert d.empty == (old == new)


_subjects = itertools.count()


@settings(max_examples=40, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(history=st.lists(_OBSERVATION, min_size=1, max_size=8))
def test_sync_state_never_drifts_from_entity_state(db, history):
    """Replay a random sequence of observations through sync_state. After every step:
    the active rows in entity_state equal the observation, the returned diff equals
    diff_states(previous, current), and replaying change_events reconstructs the same set."""
    subject = f"prop-{next(_subjects)}.example"  # fresh subject per example, no truncation needed

    async def run():
        async with open_pool(db, max_size=2) as pool, pool.connection() as conn:
            company_id = await resolve_company(conn, domain=subject)
            previous: frozenset = frozenset()
            for observed in history:
                facts = {k: {"category": "c", "evidence": [f"e:{k[1]}"]} for k in observed}
                diff = await sync_state(conn, company_id, "web", subject, facts)
                assert diff == diff_states(previous, observed)

                cur = await conn.execute(
                    "SELECT entity_type, entity FROM entity_state WHERE subject = %s AND active", (subject,)
                )
                assert {(r["entity_type"], r["entity"]) for r in await cur.fetchall()} == observed

                cur = await conn.execute(
                    "SELECT entity_type, entity, change_type FROM change_events WHERE subject = %s ORDER BY id",
                    (subject,),
                )
                replayed: set = set()
                for r in await cur.fetchall():
                    key = (r["entity_type"], r["entity"])
                    if r["change_type"] == "added":
                        assert key not in replayed
                        replayed.add(key)
                    else:
                        assert key in replayed
                        replayed.discard(key)
                assert replayed == observed
                previous = observed

    asyncio.run(run())
